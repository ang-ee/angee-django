"""Tests for the storage upload protocol and file lifecycle."""

from __future__ import annotations

import hashlib
import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import SuspiciousFileOperation, ValidationError
from django.core.signals import request_finished
from django.db import close_old_connections, connection, connections, models, transaction
from django.db.models.signals import post_save
from django.db.utils import OperationalError
from django.test import Client, RequestFactory
from django.utils import timezone
from rebac import (
    RelationshipTuple,
    SubjectRef,
    actor_context,
    generic_target,
    system_context,
    to_object_ref,
    write_relationships,
)
from rebac.actors import current_sudo_reason, to_subject_ref
from rebac.errors import PermissionDenied
from rebac.middleware import ActorMiddleware
from rebac.roles import grant
from tests.mtidemo.models import MtiChild, MtiParent
from tests.scopedemo.models import NativeAttachmentTarget

from angee.base.models.identity import public_id_of
from angee.base.models.trash import ARCHIVE_FLAG_FIELD, ArchiveMixin, ArchiveQuerySet
from angee.base.permissions import DirectRecordAccess
from angee.base.testing.tables import store_column
from angee.graphql import records
from angee.graphql.data.resource_fields import is_archive_field, is_trash_field
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.graphql.views import graphql_endpoint
from angee.iam.testing import create_platform_admin
from angee.storage import exceptions
from angee.storage import models as storage_models
from angee.storage.checks import check_derived_permissions
from angee.storage.models import FileManager, FileQuerySet, FolderQuerySet, UploadState
from angee.storage.signals import file_finalized
from angee.storage.testing import PNG_BYTES, PNG_SHA256, SVG_BYTES
from angee.storage.testing import drive as drive
from angee.storage.testing import image_drive as image_drive
from angee.storage.testing import proxy_upload as _proxy_upload
from angee.storage_integrate.backends import LocalFolderBackend

Backend = apps.get_model("storage", "Backend")
Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
FileAttachment = apps.get_model("storage", "FileAttachment")
Folder = apps.get_model("storage", "Folder")
Message = apps.get_model("messaging", "Message")
MimeType = apps.get_model("storage", "MimeType")
Part = apps.get_model("messaging", "Part")
Project = apps.get_model("projects", "Project")
Task = apps.get_model("projects", "Task")

EVERYONE_VIEWS = DirectRecordAccess(relation="viewer", subject=SubjectRef.of("auth/user", "*"))
storage_schema = importlib.import_module("angee.storage.schema")


def test_file_source_model_owns_the_upload_protocol() -> None:
    """The factory lives on the manager; byte intake and publish on the row."""

    from angee.storage.models import File as AbstractFile

    assert AbstractFile._meta.abstract is True
    assert AbstractFile.compose_concrete is True
    assert isinstance(File.objects, FileManager)
    assert hasattr(File.objects, "draft")
    assert all(hasattr(AbstractFile, verb) for verb in ("receive_bytes", "finalize", "issue_upload_token"))
    assert set(UploadState.values) == {"draft", "ready", "failed"}


def test_storage_autoconfig_has_no_runtime_setting_shim() -> None:
    """Production storage code reads declared Django settings directly."""

    autoconfig = importlib.import_module("angee.storage.autoconfig")

    assert not hasattr(autoconfig, "setting")


@pytest.mark.parametrize("content", [b"", b"verified bytes"])
def test_file_verified_read_accepts_content_at_the_limit(monkeypatch: pytest.MonkeyPatch, content: bytes) -> None:
    """Exact bounds, empty content and retained identities share one reader."""

    digest = hashlib.sha256(content).hexdigest()
    file = File(content_hash=digest, size_bytes=len(content), upload_state=UploadState.READY)
    stream = BytesIO(content)
    monkeypatch.setattr(File, "open_stream", lambda self: stream)

    assert file.read_verified(max_bytes=len(content), expected_digest=digest) == content
    assert stream.closed


@pytest.mark.parametrize(
    "content,size_delta",
    [(b"changed bytes!", 0), (b"short", 0), (b"unexpected longer bytes", 0), (b"verified bytes", -1)],
)
def test_file_verified_read_rejects_changed_content(
    monkeypatch: pytest.MonkeyPatch, content: bytes, size_delta: int,
) -> None:
    """Neither a changed digest nor a changed size can pass the storage boundary."""

    original = b"verified bytes"
    file = File(
        content_hash=hashlib.sha256(original).hexdigest(),
        size_bytes=len(original) + size_delta,
        upload_state=UploadState.READY,
    )
    stream = BytesIO(content)
    monkeypatch.setattr(File, "open_stream", lambda self: stream)

    with pytest.raises(ValidationError, match="stored bytes"):
        file.read_verified(max_bytes=100)
    assert stream.closed


@pytest.mark.parametrize(
    "state,size,digest", [(UploadState.DRAFT, 1, ""), (UploadState.READY, 11, ""), (UploadState.READY, 1, "changed")],
)
def test_file_verified_read_checks_metadata_before_io(
    monkeypatch: pytest.MonkeyPatch, state: UploadState, size: int, digest: str,
) -> None:
    """Unready, oversized and superseded references do not open backend bytes."""

    file = File(content_hash="current", size_bytes=size, upload_state=state)
    monkeypatch.setattr(File, "open_stream", lambda self: pytest.fail("Metadata failure must not open storage."))

    with pytest.raises(ValidationError):
        file.read_verified(max_bytes=10, expected_digest=digest)


def test_file_verified_read_bounds_short_reads_even_when_metadata_lies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A short-reading backend is stopped after one overflow byte and closed."""

    consumed = 0

    class ShortReader(BytesIO):
        def read(self, size: int = -1) -> bytes:
            nonlocal consumed
            assert size >= 0
            chunk = super().read(min(size, 2))
            consumed += len(chunk)
            return chunk

    stream = ShortReader(b"unbounded content")
    file = File(content_hash=hashlib.sha256(b"small").hexdigest(), size_bytes=5, upload_state=UploadState.READY)
    monkeypatch.setattr(File, "open_stream", lambda self: stream)

    with pytest.raises(ValidationError, match="byte limit"):
        file.read_verified(max_bytes=5)
    assert consumed == 6
    assert stream.closed


def test_backend_has_no_dormant_default_flag() -> None:
    """The configured default drive owns defaults; backend rows do not."""

    assert "is_default" not in {field.name for field in Backend._meta.fields}


def test_storage_masters_fold_their_archive_flag_onto_the_mixin() -> None:
    """Backend and Drive carry ``is_archived`` from ArchiveMixin, not hand-rolled.

    The column, its index, and the ``.archived()`` / ``.unarchived()`` read
    vocabulary all come from the shared owner — folding the two hand-rolled
    booleans onto one primitive.
    """

    # The mixin is the one owner of the archive column and its index.
    mixin_field = ArchiveMixin._meta.get_field(ARCHIVE_FLAG_FIELD)
    assert isinstance(mixin_field, models.BooleanField)
    assert mixin_field.db_index is True

    for model in (Backend, Drive):
        assert issubclass(model, ArchiveMixin)
        field = model._meta.get_field(ARCHIVE_FLAG_FIELD)
        assert isinstance(field, models.BooleanField)
        assert field.db_index is True

    assert issubclass(Drive.objects.all().__class__, ArchiveQuerySet)


def test_archive_queryset_scopes_partition_storage_rows(drive: Any) -> None:
    """``.archived()`` / ``.unarchived()`` split rows on the mixin flag."""

    with system_context(reason="test archive scopes"):
        archived = Drive._base_manager.create(
            backend=drive.backend,
            slug="retired",
            name="Retired",
            is_archived=True,
        )
        unarchived_ids = set(Drive.objects.all().unarchived().values_list("pk", flat=True))
        archived_ids = set(Drive.objects.all().archived().values_list("pk", flat=True))

    assert drive.pk in unarchived_ids and archived.pk not in unarchived_ids
    assert archived.pk in archived_ids and drive.pk not in archived_ids


def test_archive_and_trash_columns_are_classified_in_resource_metadata() -> None:
    """The final resources mark each mixin column by its one name.

    The archive flag and the trash flag are distinct contracts: each column is
    classified as its own facet and never as the other.
    """

    schema = addon_schema(storage_schema.schemas, "public")
    resources = {item.model_label: item for item in schema.angee_resources}
    drive_fields = {field.name: field for field in resources[Drive._meta.label].fields}
    file_fields = {field.name: field for field in resources[File._meta.label].fields}
    assert drive_fields["is_archived"].archivable is True
    assert drive_fields["is_archived"].trashable is False
    assert drive_fields["slug"].archivable is False
    assert file_fields["is_trashed"].trashable is True
    assert file_fields["is_trashed"].archivable is False

    assert is_archive_field(Drive._meta.get_field("is_archived")) is True
    assert is_archive_field(File._meta.get_field("is_trashed")) is False
    assert is_trash_field(File._meta.get_field("is_trashed"), model=File) is True
    assert is_trash_field(Drive._meta.get_field("is_archived"), model=Drive) is False


def test_detect_mime_falls_back_to_the_filename_when_libmagic_is_unsure() -> None:
    """libmagic wins on content it recognises; an opaque blob defers to the
    filename extension, so a format libmagic misses (e.g. HEIC) still gets a
    real type instead of the generic catch-all."""

    from angee.storage.uploads import detect_mime

    # Recognised content beats a misleading extension.
    assert detect_mime(PNG_BYTES, "trick.heic") == "image/png"
    # An opaque blob (libmagic → octet-stream) defers to the extension.
    assert detect_mime(b"\x00\x01\x02\x03", "IMG_9803.HEIC") == "image/heic"
    # Nothing to sniff and no name stays the catch-all.
    assert detect_mime(b"\x00\x01\x02\x03") == "application/octet-stream"


def test_fallback_attachment_name_derives_extension_from_mime() -> None:
    """An unnamed byte payload reads as its kind, not the opaque ``attachment.bin``.

    The rule is the single owner shared by the messaging ingest fallback and the
    storage ``attachment.bin`` backfill: ``attachment{ext}`` from the MIME, the
    ``.jpe`` oddity normalised, and ``.bin`` for the unknown or empty type.
    """

    from angee.storage.uploads import attachment_extension, fallback_attachment_name

    assert fallback_attachment_name("image/jpeg") == "attachment.jpg"
    assert fallback_attachment_name("image/png") == "attachment.png"
    assert fallback_attachment_name("application/pdf") == "attachment.pdf"
    # A MIME parameter is ignored; the primary type drives the extension.
    assert fallback_attachment_name("audio/ogg; codecs=opus") == "attachment.ogg"
    # Unknown, empty, and the generic catch-all all stay ``.bin``.
    assert fallback_attachment_name("application/octet-stream") == "attachment.bin"
    assert fallback_attachment_name("application/x-not-a-real-type") == "attachment.bin"
    assert fallback_attachment_name("") == "attachment.bin"
    # The oddity fixup is applied to the bare extension helper too.
    assert attachment_extension("image/jpeg") == ".jpg"
    assert attachment_extension("") == ".bin"


@pytest.mark.parametrize("cached_drive", [False, True])
@pytest.mark.parametrize("system", [False, True])
def test_file_storage_fetches_uncached_drive_and_backend_in_one_query(
    drive: Any, django_assert_num_queries: Any, cached_drive: bool, system: bool
) -> None:
    """Fetch missing relations once and keep cached access free of audit writes."""

    if cached_drive:
        Drive._meta.get_field("backend").delete_cached_value(drive)
    row = File(drive=drive) if cached_drive else File(drive_id=drive.pk)
    with system_context(reason="test storage resolution") if system else actor_context(drive.alice):
        # Native contexts audit each entry, including nested system contexts.
        with django_assert_num_queries(2):
            backend = row.storage
            assert row.drive.backend.pk == drive.backend_id
        with django_assert_num_queries(0):
            assert row.storage is backend
            assert backend is row.drive.storage
        assert current_sudo_reason() == ("test storage resolution" if system else None)


@pytest.mark.parametrize("system", [False, True])
def test_drive_storage_fetches_only_an_uncached_backend(
    drive: Any, django_assert_num_queries: Any, system: bool
) -> None:
    """Reuse cached backend rows and restore the caller's system context."""

    Drive._meta.get_field("backend").delete_cached_value(drive)
    with system_context(reason="test storage resolution") if system else actor_context(drive.alice):
        with django_assert_num_queries(2):
            backend = drive.storage
        with django_assert_num_queries(0):
            assert backend is drive.storage
        assert current_sudo_reason() == ("test storage resolution" if system else None)


def test_file_attachment_locks_a_native_rebac_target(db: None) -> None:
    """The generic target lock does not require an Angee queryset or model base."""

    del db
    with system_context(reason="test native attachment target"):
        target = NativeAttachmentTarget.objects.create()
        with transaction.atomic():
            FileAttachment.objects._lock_target(generic_target(target))


def test_file_attachment_scopes_chain_on_a_narrowed_selection(drive: Any) -> None:
    """Record and same-content scopes are queryset predicates, so a filtered selection keeps them."""

    with system_context(reason="test storage attachment scopes"):
        record = MtiChild.objects.create(title="Holder", detail="record")
        other = MtiChild.objects.create(title="Other", detail="record")
        live, _created = File.objects.ingest_bytes(b"live", filename="live.txt", drive_id=str(drive.sqid))
        gone, _created = File.objects.ingest_bytes(b"gone", filename="gone.txt", drive_id=str(drive.sqid))
        edges = {file.pk: FileAttachment.objects.attach(file, record, label=file.filename) for file in (live, gone)}
        same = FileAttachment.objects.attach(live, other)
        gone.delete()

        assert list(FileAttachment.objects.for_record(record)) == [edges[live.pk]]
        assert not FileAttachment.objects.filter(label="gone.txt").for_record(record).exists()
        assert set(FileAttachment.objects.with_same_content(live, record)) == {edges[live.pk], same}
        assert set(FileAttachment.objects.filter(pk=same.pk).with_same_content(live, record)) == {same}
        draft = File(content_hash="", upload_state=UploadState.DRAFT)
        assert not FileAttachment.objects.with_same_content(draft, record).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="PostgreSQL canonical attachment-target serialization contract",
)
def test_file_attachment_attach_serializes_on_canonical_target(
    tmp_path: Path, drive: Any,
) -> None:
    """A reviewed target lock fences concurrent changes to its complete File set."""

    del tmp_path
    file = _proxy_upload(drive, PNG_BYTES)
    reviewer = create_platform_admin("storage-attachment-reviewer")
    with system_context(reason="file attachment serialization setup"):
        child = MtiChild.objects.create(title="Acme", detail="org")
    assert file.with_actor(reviewer).has_access("read")
    assert child.with_actor(reviewer).has_access("write")

    def attach_while_locked() -> str:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout TO '250ms'")
            try:
                with actor_context(reviewer):
                    FileAttachment.objects.attach(file, child)
            except OperationalError as error:
                return str(error)
            raise AssertionError("The attachment write bypassed the canonical target lock.")
        finally:
            connections.close_all()

    with transaction.atomic(), actor_context(reviewer):
        MtiParent._base_manager.select_for_update().get(pk=child.pk)
        with ThreadPoolExecutor(max_workers=1) as pool:
            blocked = pool.submit(attach_while_locked).result(timeout=5)
        assert "lock timeout" in blocked.lower()
        assert not FileAttachment._base_manager.filter(object_id=child.pk).exists()

    with actor_context(reviewer):
        attachment = FileAttachment.objects.attach(file, child)
    assert attachment.object_id == child.pk


def test_proxy_upload_flow_verifies_bytes_and_dedups(tmp_path: Path, drive: Any) -> None:
    """Begin, push, and finalize converge on a READY row; identical bytes dedup."""

    row = _proxy_upload(drive, PNG_BYTES)

    assert row.upload_state == UploadState.READY
    assert row.content_hash == PNG_SHA256
    assert row.size_bytes == len(PNG_BYTES)
    assert row.mime_type is not None and row.mime_type.mime_type == "image/png"
    assert row.created_by_id == drive.alice.pk
    stored = tmp_path / row.storage_path
    assert stored.read_bytes() == PNG_BYTES
    assert row.url.startswith("/media/")

    with actor_context(drive.alice):
        dedup = File.objects.draft(
            filename="copy.png",
            size_bytes=len(PNG_BYTES),
            drive_id=str(drive.sqid),
            content_hash=PNG_SHA256,
        )
    assert dedup.pk == row.pk
    assert dedup.upload_state == UploadState.READY


def test_ready_file_identity_is_immutable_on_instance_and_queryset_writes(drive: Any) -> None:
    file = _proxy_upload(drive, PNG_BYTES)
    with system_context(reason="tests.storage.ready_identity"):
        file.filename = "new display name.png"
        file.save(update_fields=("filename",))
        file.content_hash = "0" * 64
        with pytest.raises(ValidationError, match="Ready file content identity is immutable"):
            file.save(update_fields=("content_hash",))
        with pytest.raises(ValidationError, match="Ready file content identity is immutable"):
            File._base_manager.filter(pk=file.pk).update(storage_path="other bytes")
    file.refresh_from_db()
    assert file.filename == "new display name.png"
    assert file.content_hash == PNG_SHA256


@pytest.mark.django_db(transaction=True)
def test_finalize_publishes_once_when_stale_instance_loses_ready_race(drive: Any) -> None:
    """Only the caller that conditionally flips DRAFT→READY emits file_finalized."""

    seen: list[int] = []

    def capture(sender: Any, instance: Any, **kwargs: Any) -> None:
        del sender, kwargs
        seen.append(instance.pk)

    file_finalized.connect(capture, sender=File, dispatch_uid="test.storage.finalize_once")
    try:
        with actor_context(drive.alice):
            row = File.objects.draft(
                filename="race.png",
                mime_type="image/png",
                size_bytes=len(PNG_BYTES),
                drive_id=str(drive.sqid),
            )
            token = row.issue_upload_token()
            File.objects.for_upload_token(token).receive_bytes(BytesIO(PNG_BYTES))
            stale = File.objects.all().from_public_id(str(row.sqid))
            fresh = File.objects.all().from_public_id(str(row.sqid))

            fresh.finalize(expected_hash=PNG_SHA256, expected_size=len(PNG_BYTES))
            stale.finalize(expected_hash=PNG_SHA256, expected_size=len(PNG_BYTES))
    finally:
        file_finalized.disconnect(sender=File, dispatch_uid="test.storage.finalize_once")

    assert seen == [row.pk]


def test_finalize_emits_post_save_for_change_feed(drive: Any) -> None:
    """The DRAFT->READY conditional update still reaches post_save publishers."""

    seen: list[frozenset[str]] = []
    with actor_context(drive.alice):
        row = File.objects.draft(
            filename="change-feed.png",
            mime_type="image/png",
            size_bytes=len(PNG_BYTES),
            drive_id=str(drive.sqid),
        )
        token = row.issue_upload_token()
        File.objects.for_upload_token(token).receive_bytes(BytesIO(PNG_BYTES))
        fresh = File.objects.all().from_public_id(str(row.sqid))

    def capture(sender: Any, instance: Any, created: bool, update_fields: Any, **kwargs: Any) -> None:
        del sender, kwargs
        if instance.pk == row.pk and not created:
            seen.append(frozenset(update_fields or ()))

    post_save.connect(capture, sender=File, dispatch_uid="test.storage.finalize_post_save")
    try:
        with actor_context(drive.alice):
            fresh.finalize(expected_hash=PNG_SHA256, expected_size=len(PNG_BYTES))
    finally:
        post_save.disconnect(sender=File, dispatch_uid="test.storage.finalize_post_save")

    assert frozenset({"content_hash", "size_bytes", "mime_type", "upload_state", "updated_at"}) in seen


def test_proxy_upload_token_is_one_shot(drive: Any) -> None:
    """A consumed upload token cannot push bytes twice."""

    with actor_context(drive.alice):
        row = File.objects.draft(filename="once.bin", drive_id=str(drive.sqid))
        token = row.issue_upload_token()
        File.objects.for_upload_token(token).receive_bytes(BytesIO(b"first"))
        with pytest.raises(exceptions.UploadDenied):
            File.objects.for_upload_token(token).receive_bytes(BytesIO(b"second"))


def test_finalize_rejects_mismatched_bytes(tmp_path: Path, drive: Any) -> None:
    """A hash mismatch fails the row and removes the backend object."""

    with actor_context(drive.alice):
        row = File.objects.draft(filename="bad.bin", drive_id=str(drive.sqid))
        token = row.issue_upload_token()
        File.objects.for_upload_token(token).receive_bytes(BytesIO(PNG_BYTES))
        with pytest.raises(exceptions.UploadConflict):
            File.objects.all().from_public_id(str(row.sqid)).finalize(
                expected_hash="0" * 64,
                expected_size=len(PNG_BYTES),
            )
    row.refresh_from_db()
    assert row.upload_state == UploadState.FAILED
    assert row.upload_envelope["failure_reason"] == "hash_mismatch"
    assert not (tmp_path / row.storage_path).exists()


def test_proxy_upload_enforces_the_byte_cap(tmp_path: Path, drive: Any, settings: Any) -> None:
    """A body above ANGEE_STORAGE_PROXY_UPLOAD_MAX_BYTES is rejected and cleaned up."""

    settings.ANGEE_STORAGE_PROXY_UPLOAD_MAX_BYTES = 8
    with actor_context(drive.alice):
        row = File.objects.draft(filename="big.bin", drive_id=str(drive.sqid))
        token = row.issue_upload_token()
        with pytest.raises(exceptions.UploadTooLarge):
            File.objects.for_upload_token(token).receive_bytes(BytesIO(b"way more than eight bytes"))
    row.refresh_from_db()
    assert row.upload_state == UploadState.FAILED
    assert not (tmp_path / row.storage_path).exists()


def test_other_users_cannot_target_the_drive(drive: Any) -> None:
    """An unrelated user cannot draft files into someone else's drive."""

    stranger = get_user_model().objects.create_user(username="storage-bob", email="bob@example.com")
    with actor_context(stranger), pytest.raises(exceptions.UploadError):
        File.objects.draft(filename="nope.bin", drive_id=str(drive.sqid))


def test_upload_rejects_folders_from_other_drives(tmp_path: Path, drive: Any) -> None:
    """draft refuses a folder that does not belong to the target drive."""

    with system_context(reason="test storage setup"):
        other = Drive._base_manager.create(
            backend=drive.backend,
            slug="other",
            name="Other",
            prefix="other",
            created_by=drive.alice,
        )
        folder = Folder._base_manager.create(drive=other, name="Inbox", created_by=drive.alice)
    with actor_context(drive.alice), pytest.raises(exceptions.UploadConflict):
        File.objects.draft(
            filename="misplaced.bin",
            drive_id=str(drive.sqid),
            folder_id=str(folder.sqid),
        )


def test_upload_naming_only_a_folder_targets_its_drive(tmp_path: Path, drive: Any) -> None:
    """draft resolves the drive from a named folder the actor can read."""

    with system_context(reason="test storage setup"):
        other = Drive._base_manager.create(
            backend=drive.backend,
            slug="other",
            name="Other",
            prefix="other",
            created_by=drive.alice,
        )
        folder = Folder._base_manager.create(drive=other, name="Inbox", created_by=drive.alice)
    with actor_context(drive.alice):
        row = File.objects.draft(filename="routed.bin", folder_id=str(folder.sqid))
    assert (row.drive_id, row.folder_id) == (other.pk, folder.pk)

    stranger = get_user_model().objects.create_user(username="storage-bob", email="bob@example.com")
    with actor_context(stranger), pytest.raises(exceptions.UploadTargetNotFound):
        File.objects.draft(filename="nope.bin", folder_id=str(folder.sqid))


@pytest.mark.django_db(transaction=True)
def test_soft_delete_trash_restore_and_purge(tmp_path: Path, drive: Any) -> None:
    """delete() trashes, restore() reverses, purge() removes row and bytes."""

    row = _proxy_upload(drive, PNG_BYTES)
    with actor_context(drive.alice):
        row.delete()
    row.refresh_from_db()
    assert row.is_trashed and row.trashed_at is not None
    assert row.trashed_by == drive.alice
    assert (tmp_path / row.storage_path).exists()
    with actor_context(drive.alice):
        assert File.objects.trashed().filter(pk=row.pk).exists()
        row.restore()
    row.refresh_from_db()
    assert not row.is_trashed and row.trashed_by is None

    storage_path = row.storage_path
    with system_context(reason="test storage purge"):
        row.purge()
    assert not File._base_manager.filter(content_hash=PNG_SHA256).exists()
    assert not (tmp_path / storage_path).exists()


def test_a_fragment_grant_cannot_reach_a_trashed_file(drive: Any) -> None:
    """Fragments widen the granted arms; ``read``, ``write`` and ``share`` keep a trashed file for its deleters."""

    editor = get_user_model().objects.create_user(username="storage-task-editor")
    with system_context(reason="test storage fragment grant"):
        project = Project.objects.create(title="Files", owner=drive.alice)
        task = Task.objects.create(title="Spec", project=project, owner=drive.alice)
        row = File.objects.create(
            drive=drive, filename="spec.txt", content_hash="a" * 64, storage_path="spec.txt",
            visibility=storage_models.FileVisibility.RECORD, upload_state=UploadState.READY,
        )
        FileAttachment.objects.attach(row, task)
        # Historical facts remain a policy oracle; new writes refuse this owner.
        store_column(File, row.pk, "owner", drive.alice.pk)
        write_relationships([
            RelationshipTuple(resource=to_object_ref(project), relation="editor", subject=to_subject_ref(editor)),
        ])

    def reach(user: Any) -> tuple[bool, ...]:
        bound = row.with_actor(user)
        listed = File.objects.with_actor(user).filter(pk=row.pk).exists()
        return (*(bound.has_access(action) for action in ("read", "write", "share")), listed)

    assert reach(editor) == reach(drive.alice) == (True, True, True, True)
    store_column(File, row.pk, "is_trashed", True)
    assert reach(editor) == (False, False, False, False)
    assert reach(drive.alice) == (True, True, True, True)
    assert check_derived_permissions() == []


def test_a_trashed_record_file_stays_with_its_owner_only_while_the_owner_writes_its_record(drive: Any) -> None:
    """A trashed record file's owner keeps it through the record's write, not its read."""

    owner = get_user_model().objects.create_user(username="storage-record-owner")
    with system_context(reason="test storage trashed record file"):
        project = Project.objects.create(title="Files", owner=drive.alice)
        task = Task.objects.create(title="Spec", project=project, owner=drive.alice)
        row = File.objects.create(
            drive=drive, filename="spec.txt", content_hash="b" * 64, storage_path="spec.txt",
            visibility=storage_models.FileVisibility.RECORD, upload_state=UploadState.READY,
        )
        FileAttachment.objects.attach(row, task)
        store_column(File, row.pk, "owner", owner.pk)
        write_relationships([
            RelationshipTuple(resource=to_object_ref(task), relation="reader", subject=to_subject_ref(owner)),
        ])

    def reach() -> tuple[bool, ...]:
        bound = row.with_actor(owner)
        listed = File.objects.with_actor(owner).filter(pk=row.pk).exists()
        return (*(bound.has_access(action) for action in ("read", "write", "share", "delete", "transfer")), listed)

    assert reach() == (True, False, False, False, False, True), "a task reader reads its record file"
    store_column(File, row.pk, "is_trashed", True)
    assert reach() == (False,) * 6, "reading the task does not keep a trashed record file"
    with system_context(reason="test storage the owner writes the task"):
        write_relationships([
            RelationshipTuple(resource=to_object_ref(task), relation="editor", subject=to_subject_ref(owner)),
        ])
    assert reach() == (True,) * 6, "writing the task keeps it, to list, restore and manage"


def test_an_admin_keeps_a_record_file_it_owns_without_writing_its_records(drive: Any) -> None:
    """A platform admin who owns a published record file no record lets it write still manages it as admin."""

    admin = get_user_model().objects.create_user(username="storage-record-admin", audience="member")
    grant(actor=admin, role="angee/role:admin")
    with system_context(reason="test storage admin-owned record file"):
        row = File.objects.create(
            drive=drive, filename="orphan.txt", content_hash="c" * 64, storage_path="orphan.txt",
            visibility=storage_models.FileVisibility.RECORD, upload_state=UploadState.READY,
        )
    store_column(File, row.pk, "owner", admin.pk)
    bound = row.with_actor(admin)
    assert not FileAttachment._base_manager.filter(file=row).exists()
    assert [bound.has_access(action) for action in ("delete", "transfer", "write__owner")] == [True] * 3
    assert [bound.has_access(action) for action in ("read", "write", "share")] == [True] * 3
    assert File.objects.with_actor(admin).filter(pk=row.pk).exists()


def test_a_record_upload_follows_its_task_while_an_inherited_file_stays_its_owners(drive: Any) -> None:
    """The uploader owns a record upload but reaches it only through the task, and loses it with the task."""

    uploader = get_user_model().objects.create_user(username="storage-record-uploader")
    with system_context(reason="test storage record upload"):
        project = Project.objects.create(title="Hiring", owner=drive.alice)
        task = Task.objects.create(title="Candidate", project=project, owner=drive.alice, assignee=uploader)
        personal, _created = File.objects.ingest_bytes(
            b"personal notes", filename="notes.txt", owner_id=uploader.pk, drive_id=str(drive.sqid),
        )
    with actor_context(drive.alice):
        drive.with_actor(drive.alice).grant_record_access("editor", uploader)
    with actor_context(uploader):
        draft = File.objects.draft(
            filename="cv.png", mime_type="image/png", size_bytes=len(PNG_BYTES), drive_id=str(drive.sqid),
            visibility=storage_models.FileVisibility.RECORD, record=task,
        )
        File.objects.for_upload_token(draft.issue_upload_token()).receive_bytes(BytesIO(PNG_BYTES))
        cv = File.objects.all().from_public_id(str(draft.sqid)).finalize(
            expected_hash=PNG_SHA256, expected_size=len(PNG_BYTES),
        )
    assert (cv.upload_state, cv.owner_id, personal.owner_id) == (UploadState.READY, None, uploader.pk)

    # Retain the previous release's owned-row authorization witness.
    store_column(File, cv.pk, "owner", uploader.pk)

    def reach(row: Any) -> tuple[bool, ...]:
        bound = row.with_actor(uploader)
        listed = File.objects.with_actor(uploader).filter(pk=row.pk).exists()
        return (*(bound.has_access(action) for action in ("read", "write", "share", "delete", "transfer")), listed)

    assert reach(cv) == (True,) * 6, "the assignee manages its upload through the task"
    token = cv.issue_download_token(actor=uploader)
    with actor_context(drive.alice):
        drive.with_actor(drive.alice).revoke_record_access("editor", uploader)
    with system_context(reason="test storage record upload leaves the task"):
        Task._base_manager.filter(pk=task.pk).update(assignee=None)
    assert reach(cv) == (False,) * 6, "losing the task loses its record file, whoever owns it"
    with pytest.raises(exceptions.UploadDenied):
        File.objects.for_download_token(token)
    assert reach(personal) == (True,) * 6, "an inherited file stays its owner's"


@pytest.mark.parametrize("schema_name", ["public", "console"])
def test_storage_delete_surface_excludes_files(schema_name: str) -> None:
    """Files use the shared trash verbs; folders retain both delete roots."""

    schema = addon_schema(storage_schema.schemas, schema_name)
    resources = {item.model_label: item for item in schema.angee_resources}
    fields = schema._schema.mutation_type.fields

    assert "files_delete" not in fields
    assert "delete_files_by_pk" not in fields
    file = resources["storage.File"]
    assert file.roots.delete_name is None
    assert file.roots.delete_preview_name is None
    assert file.type_names.delete_payload is None
    assert "delete" not in file.capabilities
    assert "deletePreview" not in file.capabilities

    assert "folders_delete" in fields
    assert "delete_folders_by_pk" in fields
    folder = resources["storage.Folder"]
    assert folder.roots.delete_name == "delete_folders_by_pk"
    assert folder.roots.delete_preview_name == "folders_delete"
    assert folder.type_names.delete_payload == "DeletePreview"
    assert "delete" in folder.capabilities
    assert "deletePreview" in folder.capabilities


def test_storage_console_schema_exposes_file_and_folder_changes() -> None:
    """Both live storage resources publish their declared change fields."""

    sdl = addon_schema(storage_schema.schemas, "console").as_str()

    assert "fileChanged" in sdl
    assert "folderChanged" in sdl


@pytest.mark.parametrize("confirm", [False, True])
def test_folder_delete_preview_requires_delete_permission(drive: Any, confirm: bool) -> None:
    """A storage reader cannot preview or confirm another owner's folder deletion."""

    reader = get_user_model().objects.create_user(username="storage-delete-reader")
    with actor_context(drive.alice):
        target = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Retained folder")
    with system_context(reason="test.storage.delete_permission"):
        write_relationships([
            RelationshipTuple(resource=to_object_ref(drive), relation="viewer", subject=to_subject_ref(reader)),
        ])
    with actor_context(reader):
        readable = Folder.objects.get(pk=target.pk)
        assert readable.has_access("read")
        assert not readable.has_access("delete")
    result = execute_schema(
        addon_schema(storage_schema.schemas, "public"),
        """mutation Delete($id: ID!, $confirm: Boolean!) {
          folders_delete(id: $id, confirm: $confirm) { total_deleted_count blocked { label count } }
        }""",
        {"id": str(target.sqid), "confirm": confirm},
        user=reader,
    )
    assert result.errors is not None
    assert result.errors[0].extensions == {"code": "PERMISSION_DENIED"}
    assert result.data is None
    assert Folder.objects.as_user(drive.alice).filter(pk=target.pk).exists()


@pytest.mark.parametrize("confirm", [False, True])
def test_folder_delete_preview_preserves_confirmation(drive: Any, confirm: bool) -> None:
    """An owner previews a folder's deletion and removes it only when confirmed."""

    with actor_context(drive.alice):
        folder = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Removable folder")
    outcome = result_data(execute_schema(
        addon_schema(storage_schema.schemas, "public"),
        """mutation Delete($id: ID!, $confirm: Boolean!) {
          folders_delete(id: $id, confirm: $confirm) { has_blockers total_deleted_count }
        }""",
        {"id": str(folder.sqid), "confirm": confirm},
        user=drive.alice,
    ))["folders_delete"]
    assert outcome == {"has_blockers": False, "total_deleted_count": 1}
    assert Folder.objects.as_user(drive.alice).filter(pk=folder.pk).exists() is not confirm


@pytest.mark.parametrize("verb", ["trash_record", "restore_record"])
def test_file_trash_verbs_require_delete_permission(drive: Any, verb: str) -> None:
    """A file reader cannot trash or restore it through the shared verbs."""

    reader = get_user_model().objects.create_user(username="storage-trash-reader")
    row = _proxy_upload(drive, PNG_BYTES)
    with system_context(reason="test.storage.trash_permission"):
        write_relationships([
            RelationshipTuple(resource=to_object_ref(drive), relation="viewer", subject=to_subject_ref(reader)),
        ])
    with actor_context(reader):
        readable = File.objects.get(pk=row.pk)
        assert readable.has_access("read")
        assert not readable.has_access("delete")
    trashed = verb == "restore_record"
    if trashed:
        with actor_context(drive.alice):
            row.trash()
    outcome = result_data(execute_schema(
        addon_schema(storage_schema.schemas, "public", records.schemas),
        f"""mutation ChangeTrash($id: ID!) {{
          {verb}(target_type: "storage/file", target_id: $id, confirm: true) {{ ok }}
        }}""",
        {"id": str(row.sqid)},
        user=reader,
    ))[verb]
    assert outcome == {"ok": False}
    row.refresh_from_db()
    assert row.is_trashed is trashed
    assert (Path(drive.backend.storage.location) / row.storage_path).read_bytes() == PNG_BYTES


def test_storage_graphql_custom_mutations_accept_public_ids(drive: Any) -> None:
    """Custom storage mutations resolve raw sqids at the GraphQL boundary."""

    schema = addon_schema(storage_schema.schemas, "public", records.schemas)
    with actor_context(drive.alice):
        row = File.objects.draft(
            filename="graphql.png",
            mime_type="image/png",
            size_bytes=len(PNG_BYTES),
            drive_id=str(drive.sqid),
        )
        token = row.issue_upload_token()
        File.objects.for_upload_token(token).receive_bytes(BytesIO(PNG_BYTES))

    finalized = result_data(
        execute_schema(
            schema,
            """
            mutation Finalize($input: FileUploadFinalizeInput!) {
              file_upload_finalize(input: $input) {
                error
                error_code
                file { id upload_state }
              }
            }
            """,
            {
                "input": {
                    "file": str(row.sqid),
                    "content_hash": PNG_SHA256,
                    "size_bytes": len(PNG_BYTES),
                }
            },
            user=drive.alice,
        )
    )["file_upload_finalize"]
    assert finalized == {
        "error": None,
        "error_code": None,
        "file": {"id": str(row.sqid), "upload_state": "READY"},
    }

    row.refresh_from_db()
    storage_path = row.storage_path
    trashed = result_data(
        execute_schema(
            schema,
            """
            mutation Trash($id: ID!) {
              trash_record(target_type: "storage/file", target_id: $id, confirm: true) { ok message }
            }
            """,
            {"id": str(row.sqid)},
            user=drive.alice,
        )
    )["trash_record"]
    assert trashed == {"ok": True, "message": "Moved to the trash."}
    row.refresh_from_db()
    assert row.is_trashed
    assert (Path(drive.backend.storage.location) / storage_path).read_bytes() == PNG_BYTES

    restored = result_data(
        execute_schema(
            schema,
            """
            mutation Restore($id: ID!) {
              restore_record(target_type: "storage/file", target_id: $id, confirm: true) { ok message }
            }
            """,
            {"id": str(row.sqid)},
            user=drive.alice,
        )
    )["restore_record"]
    assert restored == {"ok": True, "message": "Restored from the trash."}
    row.refresh_from_db()
    assert not row.is_trashed
    assert (Path(drive.backend.storage.location) / storage_path).read_bytes() == PNG_BYTES


@pytest.mark.django_db(transaction=True)
def test_storage_graphql_purge_accepts_public_id(tmp_path: Path, drive: Any) -> None:
    """The admin purge mutation resolves its raw sqid through the shared owner."""

    admin = get_user_model().objects.create_user(
        username="storage-graphql-admin",
        email="storage-admin@example.com",
        password="admin",
    )
    grant(actor=admin, role="storage/role:storage_admin")
    row = _proxy_upload(drive, PNG_BYTES)
    storage_path = row.storage_path
    result = result_data(
        execute_schema(
            addon_schema(storage_schema.schemas, "console"),
            """
            mutation Purge($id: ID!) {
              purge_file(id: $id)
            }
            """,
            {"id": str(row.sqid)},
            user=admin,
        )
    )["purge_file"]

    assert result is True
    assert not File._base_manager.filter(pk=row.pk).exists()
    assert not (tmp_path / storage_path).exists()


def test_create_drive_gates_on_the_rebac_create_rule(drive: Any) -> None:
    """The ``storage/drive`` ``create`` rule authorizes admins and denies others.

    The de-elevated drive Hasura insert carries no GraphQL gate and no elevated write:
    the id-less insert is authorized by
    ``create = admin->member + manager->effective_member`` (mirroring
    ``storage/backend``) against the request actor. Tested at the model owner so the
    create rule is isolated from FK-read redaction: both arms are const-backed and
    resolve without a per-object tuple, so a platform admin creates while an
    unprivileged actor — a member of neither ``angee/role:admin`` nor
    ``storage/role:storage_admin`` — is denied with ``PermissionDenied`` and an
    anonymous request resolves no actor. (The storage_admin reach of the ``manager``
    arm is decided in ``test_the_policy_decides_every_storage_permission``.)
    """

    admin = create_platform_admin(
        username="storage-create-admin",
        email="create-admin@example.com",
        password="admin",
    )
    stranger = get_user_model().objects.create_user(username="storage-create-bob", email="create-bob@example.com")

    with actor_context(admin):
        created = Drive._default_manager.create(backend=drive.backend, slug="admin-drive", name="Admin Drive")
    assert created.pk is not None and str(created.created_by_id) == str(admin.pk)

    with actor_context(stranger), pytest.raises(PermissionDenied):
        Drive._default_manager.create(backend=drive.backend, slug="bob-drive", name="Bob Drive")
    with actor_context(AnonymousUser()), pytest.raises(PermissionDenied):
        Drive._default_manager.create(backend=drive.backend, slug="anon-drive", name="Anon Drive")
    with system_context(reason="test drive create denial"):
        assert not Drive._base_manager.filter(slug__in=["bob-drive", "anon-drive"]).exists()


def test_create_drive_graphql_surface_is_de_elevated(drive: Any) -> None:
    """The de-elevated console Hasura insert creates for a platform admin.

    Proves removing the drive GraphQL ``permission_classes``/``write_context``
    pair is safe: the admin's create flows through the stock strawberry-django
    create (FK resolved by sqid) and the REBAC create signal authorizes the insert,
    with no GraphQL gate and no elevated write.
    """

    admin = create_platform_admin(
        username="storage-graphql-create-admin",
        email="gql-create-admin@example.com",
        password="admin",
    )

    created = result_data(
        execute_schema(
            addon_schema(storage_schema.schemas, "console"),
            """
            mutation CreateDrive($input: drives_insert_input!) {
              insert_drives_one(object: $input) { id slug name }
            }
            """,
            {"input": {"backend": str(drive.backend.sqid), "slug": "gql-drive", "name": "GQL Drive"}},
            user=admin,
        )
    )["insert_drives_one"]
    assert created["slug"] == "gql-drive"
    with system_context(reason="test drive create graphql"):
        assert Drive._base_manager.filter(slug="gql-drive").exists()


def test_folder_tree_invariants(drive: Any) -> None:
    """Root names are unique per drive and a folder cannot contain itself."""

    from django.core.exceptions import ValidationError
    from django.db import IntegrityError

    with system_context(reason="test storage folders"):
        root = Folder._base_manager.create(drive=drive, name="Docs", created_by=drive.alice)
        child = Folder._base_manager.create(drive=drive, parent=root, name="Inner", created_by=drive.alice)
        with pytest.raises(IntegrityError):
            Folder._base_manager.create(drive=drive, name="Docs", created_by=drive.alice)

    with system_context(reason="test storage folders"):
        root.refresh_from_db()
        root.parent = child
        with pytest.raises(ValidationError):
            root.full_clean()
        with pytest.raises(ValidationError):
            root.save(update_fields=["parent"])
        root.refresh_from_db()
        assert root.parent_id is None


def test_dedup_restores_a_trashed_hit(drive: Any) -> None:
    """draft with a known hash revives the trashed row instead of dooming it."""

    row = _proxy_upload(drive, PNG_BYTES)
    with actor_context(drive.alice):
        row.delete()
        dedup = File.objects.draft(
            filename="again.png",
            size_bytes=len(PNG_BYTES),
            drive_id=str(drive.sqid),
            content_hash=PNG_SHA256,
        )
    assert dedup.pk == row.pk
    dedup.refresh_from_db()
    assert not dedup.is_trashed


def test_ingest_dedup_grants_read_reach_to_second_owner(drive: Any) -> None:
    """A dedup hit reports no creation and grants the requested owner reach to the existing READY row."""

    bob = get_user_model().objects.create_user(username="storage-dedup-bob", email="dedup-bob@example.com")
    with system_context(reason="test storage dedup ingest"):
        first, created = File.objects.ingest_bytes(
            PNG_BYTES,
            filename="first.png",
            owner_id=drive.alice.pk,
            drive_id=str(drive.sqid),
        )
        second, created_again = File.objects.ingest_bytes(
            PNG_BYTES,
            filename="second.png",
            owner_id=bob.pk,
            drive_id=str(drive.sqid),
        )

    assert (created, created_again) == (True, False)
    assert second.pk == first.pk
    with actor_context(bob):
        assert File.objects.filter(pk=first.pk).exists()


def test_ingest_dedup_under_another_actor_grants_read_reach_without_share(drive: Any) -> None:
    """A workflow principal that dedups onto another owner's row needs no `share` on that row."""

    bob = get_user_model().objects.create_user(username="storage-dedup-actor-bob", email="dedup-actor-bob@example.com")
    with system_context(reason="test storage dedup ingest"):
        first, _created = File.objects.ingest_bytes(
            PNG_BYTES, filename="first.png", owner_id=drive.alice.pk, drive_id=str(drive.sqid),
        )
    with actor_context(bob):
        assert not File.objects.filter(pk=first.pk).exists()
        assert not first.with_actor(bob).has_access("share")
        second, created = File.objects.ingest_bytes(
            PNG_BYTES, filename="second.png", owner_id=bob.pk, drive_id=str(drive.sqid),
        )
        assert (second.pk, created) == (first.pk, False)
        assert File.objects.filter(pk=first.pk).exists()
        assert not second.with_actor(bob).has_access("share")


def test_file_purge_if_unretained_removes_only_an_unshared_unchanged_unattached_row(drive: Any) -> None:
    """A creation flag never authorizes the purge alone: an edit, a dedup share or an attachment keeps the row."""

    bob = get_user_model().objects.create_user(username="storage-retained-bob")
    with system_context(reason="test storage unretained purge"):
        ingest = {"drive_id": str(drive.sqid), "owner_id": drive.alice.pk}
        lone, lone_created = File.objects.ingest_bytes(b"lone", filename="lone.txt", **ingest)
        edited, _created = File.objects.ingest_bytes(b"edited", filename="edited.txt", **ingest)
        shared, shared_created = File.objects.ingest_bytes(b"shared", filename="shared.txt", **ingest)
        attached, _created = File.objects.ingest_bytes(b"attached", filename="attached.txt", **ingest)
        current = File.objects.get(pk=edited.pk)
        current.title = "Kept by another caller"
        current.save(update_fields=["title", "updated_at"])
        File.objects.ingest_bytes(b"shared", filename="again.txt", drive_id=str(drive.sqid), owner_id=bob.pk)
        FileAttachment.objects.attach(attached, MtiChild.objects.create(title="Holder", detail="record"))

        assert lone_created and shared_created
        assert lone.purge_if_unretained()
        assert [row.purge_if_unretained() for row in (edited, shared, attached)] == [False, False, False]
        remaining = set(File._base_manager.filter(drive=drive).values_list("pk", flat=True))
    assert remaining == {edited.pk, shared.pk, attached.pk}


def test_file_purge_if_unretained_requires_delete_outside_a_system_scope(drive: Any) -> None:
    """An actor without delete on the file cannot discard it, and the row stays."""

    outsider = get_user_model().objects.create_user(username="storage-purge-outsider")
    with system_context(reason="test storage unretained purge setup"):
        row, _created = File.objects.ingest_bytes(b"kept", filename="kept.txt", drive_id=str(drive.sqid))
    with actor_context(outsider), pytest.raises(PermissionDenied):
        File._base_manager.get(pk=row.pk).purge_if_unretained()
    assert File._base_manager.filter(pk=row.pk).exists()


def test_ingest_image_takes_raster_bytes_and_refuses_script_or_oversized_content(
    image_drive: Any, settings: Any
) -> None:
    """An image a server renders inline is typed and named by its bytes, and lands ownerless on its own drive."""

    with system_context(reason="test storage ingest image"):
        image = File.objects.ingest_image(PNG_BYTES)
        assert (image.upload_state, image.mime_type.mime_type) == (UploadState.READY, "image/png")
        assert (image.drive_id, image.owner_id, image.filename) == (image_drive.pk, None, "image.png")
        assert File.objects.images().filter(pk=image.pk).exists()
        for refused in (SVG_BYTES, b"%PDF-1.4 not a picture"):
            with pytest.raises(exceptions.UploadTypeRefused):
                File.objects.ingest_image(refused)
        settings.ANGEE_STORAGE_IMAGE_MAX_BYTES = len(PNG_BYTES) - 1
        with pytest.raises(exceptions.UploadTooLarge):
            File.objects.ingest_image(PNG_BYTES)


def test_the_image_drive_is_provisioned_on_the_default_backend_at_first_use(drive: Any, settings: Any) -> None:
    """Images land wherever the deployment keeps its files, apart from them; without a default drive, nowhere."""

    with system_context(reason="test storage image drive provisioning"):
        image = File.objects.ingest_image(PNG_BYTES)
        images = Drive.objects.image_drive()
        assert (images.slug, images.backend_id, images.owner_id) == (
            settings.ANGEE_STORAGE_IMAGE_DRIVE,
            drive.backend_id,
            None,
        )
        assert image.drive_id == images.pk != drive.pk
        assert Drive.objects.image_drive().pk == images.pk
        assert images.direct_record_access() == (EVERYONE_VIEWS,)
        # A drive provisioned before it carried its grant gains it at its next use.
        images.revoke_record_access(EVERYONE_VIEWS.relation, EVERYONE_VIEWS.subject)
        assert Drive.objects.image_drive().direct_record_access() == (EVERYONE_VIEWS,)
        settings.ANGEE_STORAGE_DEFAULT_DRIVE = "missing"
        settings.ANGEE_STORAGE_IMAGE_DRIVE = "unprovisioned-images"
        assert Drive.objects.image_drive() is None
        with pytest.raises(exceptions.UploadTargetNotFound):
            File.objects.ingest_image(PNG_BYTES)


def test_an_image_an_acting_user_ingests_stays_ownerless_and_the_next_one_lands(image_drive: Any) -> None:
    """The drive owns its images: an acting user never owns one, so it never disqualifies the drive."""

    assert image_drive.owns_items
    with actor_context(image_drive.alice), system_context(reason="test storage ingest image as a user"):
        first = File.objects.ingest_image(PNG_BYTES)
        second = File.objects.ingest_image(PNG_BYTES + b"\x00")
    assert first.pk != second.pk
    assert (first.owner_id, second.owner_id) == (None, None)
    assert first.drive_id == second.drive_id == image_drive.pk
    with system_context(reason="test storage image drive reuse"):
        assert Drive.objects.image_drive().pk == image_drive.pk


def test_an_image_drive_provisioned_before_it_owned_its_items_gains_that_at_its_next_use(image_drive: Any) -> None:
    """An earlier image drive keeps serving, and later images are ownerless."""

    with system_context(reason="test storage image drive upgrade"):
        Drive._base_manager.filter(pk=image_drive.pk).update(owns_items=False)
        assert Drive.objects.image_drive().owns_items
    with actor_context(image_drive.alice), system_context(reason="test storage ingest image as a user"):
        assert File.objects.ingest_image(PNG_BYTES).owner_id is None


@pytest.mark.parametrize("squatter", ["granted", "writable_by_everyone", "owned_file"])
def test_a_drive_that_only_shares_the_image_drives_name_is_refused(drive: Any, squatter: str) -> None:
    """An operator's drive with the slug must not take avatars onto its files or its grantees' reach."""

    with system_context(reason="test storage image drive squatter"):
        squat = Drive.objects.create_on_default_backend(slug="images", name="Team images")
        if squatter == "granted":
            squat.system_grant_record_access("viewer", drive.alice)
        elif squatter == "writable_by_everyone":
            squat.system_grant_record_access("editor", EVERYONE_VIEWS.subject)
        else:
            File.objects.ingest_bytes(PNG_BYTES, filename="team.png", owner_id=drive.alice.pk, drive_slug="images")
        assert Drive.objects.image_drive() is None
        with pytest.raises(exceptions.UploadTargetNotFound):
            File.objects.ingest_image(PNG_BYTES + b"\x00")


def test_every_signed_in_user_reads_an_image_and_nothing_else_the_drive_opens(image_drive: Any) -> None:
    """The image drive's grant lets a user read an image, never write it; anonymous and private files stay shut."""

    with system_context(reason="test storage image reach"):
        image = File.objects.ingest_image(PNG_BYTES)
        private, _created = File.objects.ingest_bytes(PNG_BYTES, filename="me.png", owner_id=image_drive.alice.pk)
    stranger = get_user_model().objects.create_user(username="storage-bob", email="bob@example.com")
    with actor_context(stranger):
        assert list(File.objects.filter(pk__in=[image.pk, private.pk]).values_list("pk", flat=True)) == [image.pk]
        with pytest.raises(PermissionDenied):
            image.require_access("write")
    with actor_context(AnonymousUser()):
        assert not File.objects.filter(pk=image.pk).exists()


def test_drive_and_file_listings_leave_out_the_image_drive(image_drive: Any) -> None:
    """A user reads an image by its id, yet no listing or picker offers the drive's images as a gallery."""

    with system_context(reason="test storage image listings"):
        image = File.objects.ingest_image(PNG_BYTES)
        private, _created = File.objects.ingest_bytes(PNG_BYTES, filename="me.png", owner_id=image_drive.alice.pk)
    schema = addon_schema(storage_schema.schemas, "public")
    listed = result_data(execute_schema(schema, "{ drives { slug } files { id } }", user=image_drive.alice))
    assert [row["slug"] for row in listed["drives"]] == [image_drive.assets.slug]
    assert [row["id"] for row in listed["files"]] == [public_id_of(private)]
    with actor_context(image_drive.alice):
        assert File.objects.filter(pk=image.pk).exists()
        assert list(Drive.objects.filter(pk__in=[image_drive.pk, image_drive.assets.pk]).browsable()) == [
            image_drive.assets
        ]


def test_an_image_never_deduplicates_onto_a_users_file_with_the_same_bytes(image_drive: Any) -> None:
    """Deduplication stays within the image drive, so an avatar never shares a row with a private upload."""

    with system_context(reason="test storage image isolation"):
        private, _created = File.objects.ingest_bytes(PNG_BYTES, filename="me.png", owner_id=image_drive.alice.pk)
        image = File.objects.ingest_image(PNG_BYTES)
        again = File.objects.ingest_image(PNG_BYTES)
    assert image.pk != private.pk
    assert again.pk == image.pk
    assert (private.drive_id, private.owner_id) == (image_drive.assets.pk, image_drive.alice.pk)


def test_read_image_passes_on_only_an_image_the_image_rule_admits(image_drive: Any, settings: Any) -> None:
    """A file stored before the rule may be a script or oversized; reading it as an image refuses it."""

    with system_context(reason="test storage read image"):
        image = File.objects.ingest_image(PNG_BYTES)
        script, _created = File.objects.ingest_bytes(SVG_BYTES, filename="old.svg", owner_id=image_drive.alice.pk)
        assert image.read_image(expected_digest=image.content_hash) == PNG_BYTES
        with pytest.raises(exceptions.UploadTypeRefused):
            script.read_image()
        settings.ANGEE_STORAGE_IMAGE_MAX_BYTES = len(PNG_BYTES) - 1
        with pytest.raises(exceptions.UploadTooLarge):
            image.read_image()


def test_create_folder_factory_gates_on_drive_write(drive: Any) -> None:
    """The factory creates for a drive writer and denies an unrelated user."""

    with actor_context(drive.alice):
        folder = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Reports")
    assert folder.pk is not None and folder.drive_id == drive.pk and not folder.is_virtual
    assert not folder.is_sudo()
    assert folder.actor() == to_subject_ref(drive.alice)

    # An unrelated user can't create in a drive they have no write access to
    # (the drive isn't even readable to them, so it resolves as not-found).
    stranger = get_user_model().objects.create_user(username="storage-dora", email="dora@example.com")
    with actor_context(stranger), pytest.raises(exceptions.UploadError):
        Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Sneaky")


def test_file_placement_requires_a_real_folder_of_the_files_drive(drive: Any) -> None:
    """One placement rule refuses a row's folder and answers a draft's folder with its upload error."""

    with system_context(reason="test storage placement"):
        other = Drive._base_manager.create(
            backend=drive.backend,
            slug="other",
            name="Other",
            prefix="other",
            created_by=drive.alice,
        )
        foreign = Folder.objects.create(drive=other, name="Elsewhere")
        smart = Folder._base_manager.get(owner=drive.alice, is_virtual=True)
        row = File(drive=drive, folder=foreign, filename="placed.png")
        with pytest.raises(ValidationError) as wrong_drive:
            row.clean()
        assert list(wrong_drive.value.message_dict) == ["folder"]
        row.folder = smart
        with pytest.raises(ValidationError, match="real folder"):
            row.clean()
    with actor_context(drive.alice):
        with pytest.raises(exceptions.UploadConflict, match="does not belong"):
            File.objects.draft(filename="x.png", drive_id=str(drive.sqid), folder_id=str(foreign.sqid))
        with pytest.raises(exceptions.UploadTargetNotFound, match="folder not found"):
            File.objects.draft(filename="x.png", drive_id=str(drive.sqid), folder_id=str(smart.sqid))


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_checked_storage_factories_preserve_field_validation(drive: Any, kind: str) -> None:
    before = File._base_manager.count(), Folder._base_manager.count()
    with actor_context(drive.alice), pytest.raises(exceptions.UploadError, match=f"invalid {kind} request") as refused:
        if kind == "file":
            File.objects.draft(filename="x" * 513, drive_id=str(drive.sqid))
        else:
            Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="x" * 513)
    assert isinstance(refused.value.__cause__, ValidationError)
    assert (File._base_manager.count(), Folder._base_manager.count()) == before


def test_file_factory_preserves_foreign_key_validation(drive: Any) -> None:
    missing_owner_id = drive.alice.pk + 1_000_000
    assert not get_user_model()._base_manager.filter(pk=missing_owner_id).exists()
    with actor_context(drive.alice), pytest.raises(exceptions.UploadError, match="invalid file request") as refused:
        File.objects.draft(filename="owner.txt", drive_id=str(drive.sqid), owner_id=missing_owner_id)
    assert isinstance(refused.value.__cause__, ValidationError)
    assert "owner" in refused.value.__cause__.message_dict
    assert not File._base_manager.exists()


def test_file_factory_validates_hidden_constraint_rows_before_insert(drive: Any) -> None:
    """An admitted factory checks integrity against rows outside its caller's read scope."""

    digest = "c" * 64
    hidden_owner = get_user_model().objects.create_user(username="storage-hidden-reservation-owner")
    with system_context(reason="test.storage.hidden_reservation"):
        hidden = File.objects.create(
            drive=drive,
            filename="hidden.txt",
            content_hash=digest,
            storage_path="hidden/reservation",
            visibility=storage_models.FileVisibility.RECORD,
        )
        store_column(File, hidden.pk, "owner", hidden_owner.pk)
    assert not hidden.with_actor(drive.alice).has_access("read")
    with actor_context(drive.alice), patch("angee.storage.models.secrets.token_hex", return_value=digest):
        with pytest.raises(exceptions.UploadError, match="invalid file request") as raised:
            File.objects.draft(filename="new.txt", drive_id=str(drive.sqid))
    assert isinstance(raised.value.__cause__, ValidationError)
    assert not hidden.has_access("read")
    with system_context(reason="test.storage.hidden_reservation.inspect"):
        assert list(File.objects.values_list("pk", flat=True)) == [hidden.pk]
        hidden.refresh_from_db()
    assert hidden.filename == "hidden.txt" and hidden.content_hash == digest


def test_file_draft_rebinds_returned_row_to_actor(drive: Any) -> None:
    """The draft factory returns an actor-bound row after the sudo insert."""

    with actor_context(drive.alice):
        row = File.objects.draft(filename="draft.txt", drive_id=str(drive.sqid))

    assert row.pk is not None
    assert not row.is_sudo()
    assert row.actor() == to_subject_ref(drive.alice)
    assert row.created_by_id == drive.alice.pk


def test_bulk_delete_is_refused(drive: Any) -> None:
    """A queryset delete cannot bypass soft-trash and orphan backend bytes."""

    _proxy_upload(drive, PNG_BYTES)
    with actor_context(drive.alice), pytest.raises(NotImplementedError):
        File.objects.all().delete()


def test_proxy_upload_view_streams_for_actor_and_rejects_reuse_and_anon(drive: Any) -> None:
    """The proxy view maps the actor + token to a stream, then refuses reuse/anon.

    Exercises the view's own job — token extraction, the streamed PUT body, and
    the ``UploadError`` → JSON-status mapping. Resolving the request actor from
    a session/credential is the actor middleware's concern, covered elsewhere;
    here the actor is pinned directly.
    """

    from angee.storage import views

    with actor_context(drive.alice):
        row = File.objects.draft(filename="v.png", mime_type="image/png", drive_id=str(drive.sqid))
        token = row.issue_upload_token()

    def put() -> Any:
        return RequestFactory().put(
            f"/storage/upload?token={token}",
            data=PNG_BYTES,
            content_type="application/octet-stream",
        )

    anon = views.upload(put())
    assert anon.status_code == 403  # no actor → receive_bytes denies

    with actor_context(drive.alice):
        ok = views.upload(put())
        assert ok.status_code == 200 and json.loads(ok.content)["id"] == str(row.sqid)
        reused = views.upload(put())
        assert reused.status_code == 403  # one-shot token already spent


@pytest.mark.django_db(transaction=True)
def test_proxy_download_sets_content_cache_headers_and_honors_etag(
    drive: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Content-addressed downloads advertise and honor validators."""

    from angee.storage import views
    from angee.storage.uploads import DOWNLOAD_TOKEN_HEADER, DOWNLOAD_TOKEN_MAX_AGE

    row = _proxy_upload(drive, PNG_BYTES)
    with actor_context(drive.alice):
        token = row.issue_download_token()
    request = RequestFactory().get(f"/storage/download/{row.filename}?token={token}")

    ok = views.download(request, row.filename)
    assert ok.status_code == 200
    etag = ok["ETag"]
    assert etag == f'"{PNG_SHA256}"'
    assert f"max-age={DOWNLOAD_TOKEN_MAX_AGE}" in ok["Cache-Control"]
    assert "private" in ok["Cache-Control"]
    assert "immutable" in ok["Cache-Control"]
    assert _header_values(ok["Vary"]) == {DOWNLOAD_TOKEN_HEADER.lower(), "authorization"}
    ok.close()

    header_token = views.download(
        RequestFactory().get(
            f"/storage/download/{row.filename}",
            HTTP_X_ANGEE_DOWNLOAD_TOKEN=token,
        ),
        row.filename,
    )
    assert header_token.status_code == 200
    assert _header_values(header_token["Vary"]) == {DOWNLOAD_TOKEN_HEADER.lower(), "authorization"}
    header_token.close()

    cached = RequestFactory().get(
        f"/storage/download/{row.filename}?token={token}",
        HTTP_IF_NONE_MATCH=etag,
    )
    monkeypatch.setattr(File, "open_stream", lambda self: pytest.fail("304 must not reopen stored bytes"))
    not_modified = views.download(cached, row.filename)
    assert not_modified.status_code == 304
    assert not_modified["ETag"] == etag
    assert "immutable" in not_modified["Cache-Control"]
    assert _header_values(not_modified["Vary"]) == {DOWNLOAD_TOKEN_HEADER.lower(), "authorization"}

    failed_precondition = views.download(
        RequestFactory().get(
            f"/storage/download/{row.filename}?token={token}",
            HTTP_IF_MATCH='"not-the-content-hash"',
        ),
        row.filename,
    )
    assert failed_precondition.status_code == 412
    assert "immutable" not in failed_precondition.get("Cache-Control", "")


def test_a_download_streams_its_first_block_before_reading_the_rest(
    drive: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The proxy download yields block by block, sized from the row, without reading the whole file first."""

    from angee.storage import views

    payload = PNG_BYTES + bytes(views.DOWNLOAD_BLOCK_BYTES * 3)
    row = _proxy_upload(drive, payload)
    reads: list[int] = []
    opened = File.open_stream

    class CountedStream:
        """Record each block size read from the stored stream."""

        def __init__(self, stream: Any) -> None:
            self.stream = stream

        def read(self, size: int = -1) -> bytes:
            reads.append(size)
            return self.stream.read(size)

        def close(self) -> None:
            self.stream.close()

    monkeypatch.setattr(File, "open_stream", lambda self: CountedStream(opened(self)))
    with actor_context(drive.alice):
        token = row.issue_download_token()
    response = views.download(RequestFactory().get(f"/storage/download/{row.filename}?token={token}"), row.filename)
    assert response["Content-Length"] == str(len(payload))
    assert response["Content-Disposition"].startswith("inline")

    async def first_block_then_rest() -> tuple[bytes, list[int], bytes]:
        blocks = aiter(response.streaming_content)
        first = await anext(blocks)
        reads_at_first = list(reads)
        rest = b"".join([block async for block in blocks])
        return first, reads_at_first, rest

    first, reads_at_first, rest = async_to_sync(first_block_then_rest)()
    assert reads_at_first == [views.DOWNLOAD_BLOCK_BYTES]
    assert len(first) == views.DOWNLOAD_BLOCK_BYTES
    assert first + rest == payload


def test_closing_a_download_closes_its_stream_unread(drive: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Django closes the download body with the response, so an abandoned download releases its stream."""

    from angee.storage import views

    row = _proxy_upload(drive, PNG_BYTES)
    closed: list[bool] = []
    opened = File.open_stream

    class TrackedStream:
        """Record that the stored stream was closed."""

        def __init__(self, stream: Any) -> None:
            self.stream = stream

        def read(self, size: int = -1) -> bytes:
            return self.stream.read(size)

        def close(self) -> None:
            closed.append(True)
            self.stream.close()

    monkeypatch.setattr(File, "open_stream", lambda self: TrackedStream(opened(self)))
    with actor_context(drive.alice):
        token = row.issue_download_token()
    response = views.download(RequestFactory().get(f"/storage/download/{row.filename}?token={token}"), row.filename)
    # A request's end closes old database connections; this test's transaction must outlive it.
    request_finished.disconnect(close_old_connections)
    try:
        response.close()
    finally:
        request_finished.connect(close_old_connections)
    assert closed == [True]


def test_a_cached_backend_knows_its_row_by_identity_only(drive: Any) -> None:
    """``Backend.storage`` hands its instance the row's identity, never row state that could go stale."""

    with system_context(reason="test storage backend row identity"):
        backend = Backend._base_manager.get(pk=drive.backend_id)
        storage = backend.storage
    assert storage.backend_row == backend
    assert {"slug", "backend_config"} <= storage.backend_row.get_deferred_fields()


SANDBOXED = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
VIEWER = "default-src 'none'; media-src 'self'; style-src 'unsafe-inline'"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("payload", "mime", "disposition", "policy"),
    [
        (PNG_BYTES, "image/png", "inline", SANDBOXED),
        (b"%PDF-1.4\n1 0 obj << >> endobj\ntrailer << >>\n%%EOF\n", "application/pdf", "inline", VIEWER),
        (b"plain text body\n", "text/plain", "inline", VIEWER),
        (SVG_BYTES, "image/svg+xml", "attachment", SANDBOXED),
        (b"<!doctype html><html><body>page</body></html>", "text/html", "attachment", SANDBOXED),
    ],
)
def test_a_download_renders_images_and_viewer_types_in_place_and_nothing_script_capable(
    drive: Any, settings: Any, payload: bytes, mime: str, disposition: str, policy: str
) -> None:
    """Through the composed middleware every download is nosniff under a policy that runs nothing.

    A raster image renders in place sandboxed, a viewer type (PDF, text) in place
    under the viewer policy, and anything else downloads sandboxed; a revalidation
    keeps the policy.
    """

    settings.ROOT_URLCONF = "angee.storage.urls"
    with system_context(reason="test storage download types"):
        MimeType._base_manager.get_or_create(mime_type=mime, defaults={"category": "other", "label": mime})
    row = _proxy_upload(drive, payload)
    assert row.mime_type.mime_type == mime
    with actor_context(drive.alice):
        url = row.download_url()
    response = Client().get(url)
    assert response.status_code == 200
    assert response["Content-Disposition"].split(";", 1)[0] == disposition
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Content-Security-Policy"] == policy
    response.close()
    revalidated = Client().get(url, HTTP_IF_NONE_MATCH=response["ETag"])
    assert revalidated.status_code == 304
    assert revalidated["Content-Security-Policy"] == policy


def _header_values(value: str) -> set[str]:
    return {part.strip().lower() for part in value.split(",")}


def test_users_get_a_trash_smart_folder(db: None) -> None:
    """Creating a user creates exactly one owned Trash smart folder."""

    del db
    user = get_user_model().objects.create_user(username="storage-carol", email="carol@example.com")
    folders = Folder._base_manager.filter(owner=user, is_virtual=True)
    assert [folder.smart_kind for folder in folders] == [Folder.SmartKind.TRASH]
    assert folders.get().drive_id is None


@pytest.mark.parametrize("schema_name", ["public", "console"])
def test_folder_kind_projects_native_null_and_enum(drive: Any, schema_name: str) -> None:
    """Real folders persist absence as NULL and smart folders expose their enum."""

    with system_context(reason="test.storage.folder.kind"):
        real = Folder.objects.create(drive=drive, name="Reports", created_by=drive.alice)
        trash = Folder.objects.get(owner=drive.alice, smart_kind=Folder.SmartKind.TRASH)
        assert Folder.objects.filter(pk=real.pk, smart_kind__isnull=True).exists()

    schema = addon_schema(storage_schema.schemas, schema_name)
    query = "query FolderKind($id: String!) { folders_by_pk(id: $id) { smart_kind } }"
    for folder, kind in ((real, None), (trash, "TRASH")):
        assert result_data(execute_schema(schema, query, {"id": str(folder.sqid)}, user=drive.alice)) == {
            "folders_by_pk": {"smart_kind": kind},
        }


def test_backend_storage_cache_tracks_resolved_env_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db: None,
) -> None:
    """Environment-backed backend config changes produce a new storage instance."""

    del db
    Backend._storage_cache.clear()
    monkeypatch.setenv("ANGEE_TEST_STORAGE_ROOT", str(tmp_path / "one"))
    with system_context(reason="test storage setup"):
        backend = Backend._base_manager.create(
            slug="env-local",
            label="Env Local",
            backend_class="local",
            backend_config={"root": {"env": "ANGEE_TEST_STORAGE_ROOT"}, "base_url": "/media/"},
        )

    first = backend.storage
    monkeypatch.setenv("ANGEE_TEST_STORAGE_ROOT", str(tmp_path / "two"))
    second = backend.storage

    assert first is not second
    assert Path(first.location) == tmp_path / "one"
    assert Path(second.location) == tmp_path / "two"


def test_backend_storage_cache_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db: None,
) -> None:
    """The process cache evicts old resolved backend instances."""

    del db

    bound = storage_models._STORAGE_CACHE_MAX_SIZE
    Backend._storage_cache.clear()
    with system_context(reason="test storage setup"):
        backends = Backend._base_manager.bulk_create(
            Backend(
                slug=f"bounded-{index}",
                label=f"Bounded {index}",
                backend_class="local",
                backend_config={"root": str(tmp_path / str(index)), "base_url": "/media/"},
            )
            for index in range(bound + 1)
        )

    for backend in backends:
        backend.storage

    assert len(Backend._storage_cache) == bound


def test_ingest_stream_dedup_does_not_consume_the_reader(drive: Any) -> None:
    """A READY content hit returns before touching the caller's stream."""

    digest = hashlib.sha256(b"same bytes").hexdigest()
    with system_context(reason="test storage stream ingest"):
        first, created = File.objects.ingest_stream(
            BytesIO(b"same bytes"),
            filename="first.bin",
            content_hash=digest,
            size_bytes=len(b"same bytes"),
            owner_id=drive.alice.pk,
            drive_id=str(drive.sqid),
        )

        class UnreadableStream(BytesIO):
            def read(self, size: int = -1) -> bytes:
                del size
                raise AssertionError("dedup must not consume the reader")

        duplicate, duplicate_created = File.objects.ingest_stream(
            UnreadableStream(b"same bytes"),
            filename="duplicate.bin",
            content_hash=digest,
            size_bytes=len(b"same bytes"),
            owner_id=drive.alice.pk,
            drive_id=str(drive.sqid),
        )

    assert duplicate.pk == first.pk
    assert (created, duplicate_created) == (True, False)
    assert File._base_manager.filter(drive=drive).count() == 1


def test_ingest_stream_rejects_a_hash_mismatch_and_discards_bytes(
    tmp_path: Path,
    drive: Any,
) -> None:
    """The normal finalize contract fails a falsely pre-hashed stream."""

    with pytest.raises(exceptions.UploadConflict), system_context(reason="test bad stream ingest"):
        File.objects.ingest_stream(
            BytesIO(b"actual bytes"),
            filename="mismatch.bin",
            content_hash=hashlib.sha256(b"declared bytes").hexdigest(),
            size_bytes=len(b"actual bytes"),
            owner_id=drive.alice.pk,
            drive_id=str(drive.sqid),
        )

    failed = File._base_manager.get(drive=drive)
    assert failed.upload_state == UploadState.FAILED
    assert failed.upload_envelope["failure_reason"] == "hash_mismatch"
    assert not (tmp_path / failed.storage_path).exists()


def test_ingest_stream_reads_in_chunks_instead_of_materializing(drive: Any) -> None:
    """Django storage pulls bounded chunks from the supplied binary stream."""

    payload = b"streaming payload" * 10_000
    read_sizes: list[int] = []

    class ChunkOnlyStream(BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert size >= 0, "the ingest owner must never request the whole stream"
            read_sizes.append(size)
            return super().read(size)

    with system_context(reason="test streaming ingest"):
        row, _created = File.objects.ingest_stream(
            ChunkOnlyStream(payload),
            filename="stream.bin",
            content_hash=hashlib.sha256(payload).hexdigest(),
            size_bytes=len(payload),
            owner_id=drive.alice.pk,
            drive_id=str(drive.sqid),
        )

    assert row.upload_state == UploadState.READY
    assert len(read_sizes) >= 3
    assert set(read_sizes) == {64 * 1024}


def test_file_metadata_merge_keeps_the_keys_a_stale_writer_never_read(drive: Any) -> None:
    """Each merge reads the stored metadata under the row lock, so an older instance drops no other owner's keys."""

    file = _proxy_upload(drive, PNG_BYTES)
    with system_context(reason="test storage metadata merge"):
        stale = File.objects.get(pk=file.pk)
        file.merge_metadata({"first": {"a": 1}})
        stale.merge_metadata({"second": {"b": 2}})
        file.merge_metadata({"first": {"c": 3}})
        stored = File._base_manager.get(pk=file.pk).metadata
    assert stored == {"first": {"a": 1, "c": 3}, "second": {"b": 2}}
    assert file.metadata == stored


def test_file_metadata_merge_requires_write_on_the_file(drive: Any) -> None:
    """Outside a system scope the merge is the actor's own file write."""

    file = _proxy_upload(drive, PNG_BYTES)
    outsider = get_user_model().objects.create_user(username="storage-metadata-outsider")
    with actor_context(outsider), pytest.raises(PermissionDenied):
        File._base_manager.get(pk=file.pk).merge_metadata({"outsider": True})
    with actor_context(drive.alice):
        File._base_manager.get(pk=file.pk).merge_metadata({"owner": True})
    assert File._base_manager.get(pk=file.pk).metadata == {"owner": True}


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL file metadata row-lock contract")
def test_concurrent_file_metadata_merges_keep_both_writers_keys(drive: Any) -> None:
    """Two writers that read the same row both land: the row lock orders their merges."""

    file = _proxy_upload(drive, PNG_BYTES)
    barrier = Barrier(2, timeout=5)

    def merge(key: str) -> None:
        close_old_connections()
        try:
            with system_context(reason="test storage concurrent metadata merge"):
                row = File.objects.get(pk=file.pk)
                barrier.wait()
                row.merge_metadata({key: {"seen": True}})
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(merge, ("first", "second")))
    assert File._base_manager.get(pk=file.pk).metadata == {"first": {"seen": True}, "second": {"seen": True}}


@pytest.mark.django_db(transaction=True)
def test_index_external_creates_updates_and_emits_file_finalized(drive: Any) -> None:
    """External path upserts keep identity and publish create/content changes."""

    seen: list[int] = []

    def capture(sender: Any, instance: Any, **kwargs: Any) -> None:
        del sender, kwargs
        seen.append(instance.pk)

    first_hash = hashlib.sha256(b"first").hexdigest()
    second_hash = hashlib.sha256(b"second version").hexdigest()
    file_finalized.connect(capture, sender=File, dispatch_uid="test.storage.index_external")
    try:
        created = File.objects.index_external(
            drive=drive,
            storage_path="docs/report.txt",
            filename="report.txt",
            content_hash=first_hash,
            size_bytes=len(b"first"),
            metadata={"source": "test", "origin": {"path": "docs/report.txt", "rev": 1}},
            owner_id=drive.alice.pk,
        )
        updated = File.objects.index_external(
            drive=drive,
            storage_path="docs/report.txt",
            filename="renamed.txt",
            content_hash=second_hash,
            size_bytes=len(b"second version"),
            metadata={"origin": {"rev": 2}},
            owner_id=drive.alice.pk,
        )
    finally:
        file_finalized.disconnect(sender=File, dispatch_uid="test.storage.index_external")

    assert updated.pk == created.pk
    assert (updated.filename, updated.content_hash, updated.size_bytes) == (
        "renamed.txt",
        second_hash,
        len(b"second version"),
    )
    # The opaque metadata arg merges recursively for ANY nested key: a later
    # patch under "origin" updates "rev" while preserving the untouched "path"
    # and the sibling top-level "source" — storage names no owner's vocabulary.
    assert updated.metadata == {
        "source": "test",
        "origin": {"path": "docs/report.txt", "rev": 2},
    }
    assert updated.owner_id == drive.alice.pk
    assert updated.created_by_id is None
    assert seen == [created.pk, created.pk]


def test_index_external_restores_and_repoints_a_trashed_content_hit(drive: Any) -> None:
    """A moved path reuses a trashed row carrying the same external bytes."""

    digest = hashlib.sha256(b"moved").hexdigest()
    original = File.objects.index_external(
        drive=drive,
        storage_path="old/name.txt",
        filename="name.txt",
        content_hash=digest,
        size_bytes=len(b"moved"),
        owner_id=drive.alice.pk,
    )
    with actor_context(drive.alice):
        original.delete()

    restored = File.objects.index_external(
        drive=drive,
        storage_path="new/name.txt",
        filename="name.txt",
        content_hash=digest,
        size_bytes=len(b"moved"),
        owner_id=drive.alice.pk,
    )

    assert restored.pk == original.pk
    assert restored.storage_path == "new/name.txt"
    assert not restored.is_trashed
    assert restored.trashed_at is None and restored.trashed_by_id is None


def test_index_external_rejects_a_live_duplicate_at_another_path(drive: Any) -> None:
    """Content uniqueness remains authoritative when both paths are live."""

    digest = hashlib.sha256(b"duplicate").hexdigest()
    File.objects.index_external(
        drive=drive,
        storage_path="one.txt",
        filename="one.txt",
        content_hash=digest,
        size_bytes=len(b"duplicate"),
    )

    with pytest.raises(exceptions.ExternalDuplicate, match="identical external bytes"):
        File.objects.index_external(
            drive=drive,
            storage_path="two.txt",
            filename="two.txt",
            content_hash=digest,
            size_bytes=len(b"duplicate"),
        )

    assert File._base_manager.filter(drive=drive).count() == 1


def test_trash_missing_external_only_trashes_absent_live_paths(drive: Any) -> None:
    """The streamed reconciliation leaves present and already-trashed rows alone."""

    rows = {}
    for path, content in (("keep.txt", b"keep"), ("gone.txt", b"gone"), ("old.txt", b"old")):
        rows[path] = File.objects.index_external(
            drive=drive,
            storage_path=path,
            filename=path,
            content_hash=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            owner_id=drive.alice.pk,
        )
    with actor_context(drive.alice):
        rows["old.txt"].delete()

    assert File.objects.trash_missing_external(drive, {"keep.txt"}) == 1
    for row in rows.values():
        row.refresh_from_db()
    assert not rows["keep.txt"].is_trashed
    assert rows["gone.txt"].is_trashed
    assert rows["old.txt"].is_trashed


def _expired_trash(drive: Any, *contents: bytes) -> list[Any]:
    """Ingest, trash and backdate rows so the trash TTL has lapsed for each."""

    rows = []
    with system_context(reason="test storage expired trash"):
        for index, content in enumerate(contents):
            row, _created = File.objects.ingest_bytes(content, filename=f"{index}.txt", drive_id=str(drive.sqid))
            row.delete()
            rows.append(row)
        File._base_manager.filter(pk__in=[row.pk for row in rows]).update(
            trashed_at=timezone.now() - timedelta(days=365),
        )
    return rows


def test_file_purge_reports_a_failing_row_and_purges_the_rest(drive: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """One row's failure goes to ``on_error``; the selection's other rows are still purged."""

    rows = _expired_trash(drive, b"first", b"broken", b"last")
    purge = File.purge

    def refuse_one(self: Any) -> None:
        if self.pk == rows[1].pk:
            raise RuntimeError("backend refused")
        purge(self)

    monkeypatch.setattr(File, "purge", refuse_one)
    failures: list[tuple[Any, str]] = []
    with system_context(reason="test storage selected purge"):
        purged = File.objects.expired_trash(timezone.now()).purge(
            chunk_size=1,
            on_error=lambda pk, error: failures.append((pk, str(error))),
        )
    assert purged == 2
    assert failures == [(rows[1].pk, "backend refused")]
    assert list(File._base_manager.filter(drive=drive).values_list("pk", flat=True)) == [rows[1].pk]


def test_file_purge_rereads_each_row_under_its_lock(drive: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A row restored after the selection was listed no longer matches it and survives."""

    (row,) = _expired_trash(drive, b"restored")
    queryset = FileQuerySet  # the storage owner's File queryset
    lock = queryset.lock_if_supported

    def restore_then_lock(self: Any, **kwargs: Any) -> Any:
        File._base_manager.get(pk=row.pk).restore()
        return lock(self, **kwargs)

    with system_context(reason="test storage selected purge recheck"):
        selection = File.objects.expired_trash(timezone.now())
        monkeypatch.setattr(queryset, "lock_if_supported", restore_then_lock)
        assert selection.purge() == 0
    assert not File._base_manager.get(pk=row.pk).is_trashed


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL selected file purge row-lock contract")
def test_file_purge_against_a_concurrent_restore_skips_the_row(drive: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another connection restores the listed row before the purge locks it; the purge leaves it."""

    (row,) = _expired_trash(drive, b"contested")
    queryset = FileQuerySet  # the storage owner's File queryset
    lock = queryset.lock_if_supported

    def restore() -> None:
        close_old_connections()
        try:
            with system_context(reason="test storage concurrent restore"):
                File._base_manager.get(pk=row.pk).restore()
        finally:
            connections.close_all()

    def restore_elsewhere_then_lock(self: Any, **kwargs: Any) -> Any:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(restore).result(timeout=10)
        return lock(self, **kwargs)

    with system_context(reason="test storage concurrent selected purge"):
        selection = File.objects.expired_trash(timezone.now())
        monkeypatch.setattr(queryset, "lock_if_supported", restore_elsewhere_then_lock)
        assert selection.purge() == 0
    monkeypatch.undo()
    assert not File._base_manager.get(pk=row.pk).is_trashed


def test_folder_prune_names_a_narrowed_selection_by_its_full_path(drive: Any) -> None:
    """Native ancestry names the selected folders; only the selection is ever deleted, deepest first."""

    with system_context(reason="test storage scoped folder prune"):
        parent = Folder.objects.ensure_path(drive, ("parent",))
        child = Folder.objects.ensure_path(drive, ("parent", "child"))
        assert Folder.objects.filter(pk=parent.pk).prune_missing(drive, ()) == 0
        assert Folder.objects.filter(pk=child.pk).prune_missing(drive, (("parent", "child"),)) == 0
        assert Folder.objects.filter(pk=child.pk).prune_missing(drive, ()) == 1
        assert Folder.objects.filter(pk=parent.pk).exists()
        assert Folder.objects.prune_missing(drive, ()) == 1
        assert not Folder.objects.filter(drive=drive, is_virtual=False).exists()


def test_folder_prune_keeps_the_parent_of_a_trashed_file(drive: Any) -> None:
    """A trashed file still names its folder, so pruning never detaches it."""

    with system_context(reason="test storage retained folder"):
        folder = Folder.objects.ensure_path(drive, ("retained",))
        file, _created = File.objects.ingest_bytes(
            b"retained file",
            filename="retained.txt",
            drive_id=str(drive.sqid),
            folder_id=str(folder.sqid),
        )
        file.delete()
        assert Folder.objects.prune_missing(drive, ()) == 0
        file.refresh_from_db()
    assert file.is_trashed and file.folder_id == folder.pk


def test_folder_prune_rechecks_an_empty_candidate_under_its_lock(drive: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file placed after the inventory keeps its folder: the locked recheck decides, not the snapshot."""

    queryset = FolderQuerySet  # the storage owner's Folder queryset
    lock = queryset.lock_if_supported

    def file_arrives_then_lock(self: Any, **kwargs: Any) -> Any:
        File.objects.ingest_bytes(b"late", filename="late.txt", drive_id=str(drive.sqid), folder_id=str(folder.sqid))
        return lock(self, **kwargs)

    with system_context(reason="test storage folder prune recheck"):
        folder = Folder.objects.ensure_path(drive, ("late",))
        monkeypatch.setattr(queryset, "lock_if_supported", file_arrives_then_lock)
        assert Folder.objects.prune_missing(drive, ()) == 0
        monkeypatch.undo()
        assert File.objects.get(filename="late.txt").folder_id == folder.pk


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL folder prune row-lock contract")
def test_folder_prune_against_a_concurrent_file_create_keeps_the_folder(
    drive: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another connection commits a file into the empty candidate before the prune locks it; the folder stays."""

    queryset = FolderQuerySet  # the storage owner's Folder queryset
    lock = queryset.lock_if_supported

    def place(folder_id: str) -> None:
        close_old_connections()
        try:
            with system_context(reason="test storage concurrent file create"):
                File.objects.ingest_bytes(
                    b"concurrent",
                    filename="concurrent.txt",
                    drive_id=str(drive.sqid),
                    folder_id=folder_id,
                )
        finally:
            connections.close_all()

    def commit_elsewhere_then_lock(self: Any, **kwargs: Any) -> Any:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(place, str(folder.sqid)).result(timeout=10)
        return lock(self, **kwargs)

    with system_context(reason="test storage concurrent folder prune"):
        folder = Folder.objects.ensure_path(drive, ("contested",))
    monkeypatch.setattr(queryset, "lock_if_supported", commit_elsewhere_then_lock)
    with system_context(reason="test storage concurrent folder prune"):
        assert Folder.objects.prune_missing(drive, ()) == 0
    monkeypatch.undo()
    with system_context(reason="test storage concurrent folder prune inspect"):
        assert File.objects.get(filename="concurrent.txt").folder_id == folder.pk


def test_ensure_path_is_idempotent_and_reuses_the_prefix_cache(drive: Any) -> None:
    """One caller-owned cache shares ancestors across neighboring paths."""

    cache: dict[tuple[str, ...], Any | None] = {(): None}
    first = Folder.objects.ensure_path(drive, ("projects", "angee"), cache=cache)
    sibling = Folder.objects.ensure_path(drive, ("projects", "docs"), cache=cache)
    repeated = Folder.objects.ensure_path(drive, ("projects", "angee"), cache=cache)

    assert repeated.pk == first.pk
    assert sibling.parent_id == first.parent_id
    assert cache[("projects",)].pk == first.parent_id
    assert cache[("projects", "angee")].pk == first.pk
    assert cache[("projects", "docs")].pk == sibling.pk
    assert Folder._base_manager.filter(drive=drive).count() == 3


def test_read_only_drive_refuses_file_drafts_and_folder_creation(
    tmp_path: Path,
    drive: Any,
) -> None:
    """Both storage creation owners consult the backend writable contract."""

    external_root = tmp_path / "external"
    external_root.mkdir()
    with system_context(reason="test read-only drive"):
        backend = Backend._base_manager.create(
            slug="read-only",
            label="Read only",
            backend_class="local_folder",
            backend_config={"root": str(external_root)},
            created_by=drive.alice,
        )
        read_only_drive = Drive._base_manager.create(
            backend=backend,
            slug="external",
            name="External",
            created_by=drive.alice,
        )

    with actor_context(drive.alice):
        with pytest.raises(exceptions.UploadConflict, match="drive is read-only"):
            File.objects.draft(filename="blocked.txt", drive_id=str(read_only_drive.sqid))
        with pytest.raises(exceptions.UploadConflict, match="drive is read-only"):
            Folder.objects.create_in_drive(drive_id=str(read_only_drive.sqid), name="Blocked")


def test_local_folder_backend_never_deletes_and_has_no_public_url(tmp_path: Path) -> None:
    """External storage keeps bytes for direct delete, discard, and URL calls."""

    root = tmp_path / "external"
    root.mkdir()
    target = root / "kept.txt"
    target.write_text("keep me")
    backend = LocalFolderBackend(backend_config={"root": str(root)})

    backend.discard("kept.txt", context="test")
    assert target.read_text() == "keep me"
    with pytest.raises(OSError, match="read-only"):
        backend.delete("kept.txt")
    assert target.read_text() == "keep me"
    with pytest.raises(ValueError, match="not URL-accessible"):
        backend.url("kept.txt")


def test_local_folder_backend_rejects_traversal_keys(tmp_path: Path) -> None:
    """Django's filesystem owner refuses keys that escape the configured root."""

    root = tmp_path / "external"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("secret")
    backend = LocalFolderBackend(backend_config={"root": str(root)})

    with pytest.raises(SuspiciousFileOperation):
        backend.open("../outside.txt", "rb")


@pytest.mark.django_db(transaction=True)
def test_finalize_publishes_once_after_commit_and_refreshes_stale_rows(drive: Any) -> None:
    """A stale finalize observes READY, and one callback sees the committed row."""

    with actor_context(drive.alice):
        draft = File.objects.draft(filename="publish.png", drive_id=str(drive.sqid))
        token = draft.issue_upload_token()
        File.objects.for_upload_token(token).receive_bytes(BytesIO(PNG_BYTES))
    row = File._base_manager.get(pk=draft.pk)
    stale = File._base_manager.get(pk=draft.pk)
    committed: list[str] = []

    def capture(sender: Any, instance: Any, **kwargs: Any) -> None:
        del kwargs
        stored = sender._base_manager.get(pk=instance.pk)
        committed.append(stored.upload_state)

    file_finalized.connect(capture, sender=File)
    try:
        with system_context(reason="storage publish"):
            with transaction.atomic():
                row.finalize(expected_hash=PNG_SHA256)
                stale.finalize(expected_hash=PNG_SHA256)
                assert committed == []
            assert committed == [UploadState.READY]
    finally:
        file_finalized.disconnect(capture, sender=File)
    assert stale.upload_state == UploadState.READY


def test_ingest_dedup_restores_and_merges_metadata(drive: Any) -> None:
    """A READY dedup hit restores its row and preserves the supplied metadata."""

    row = _proxy_upload(drive, PNG_BYTES)
    with system_context(reason="storage dedup setup"):
        row.delete()
    with system_context(reason="storage dedup"):
        result, created = File.objects.ingest_stream(
            BytesIO(PNG_BYTES),
            filename="same.png",
            content_hash=PNG_SHA256,
            size_bytes=len(PNG_BYTES),
            drive_id=str(drive.sqid),
            owner_id=drive.alice.pk,
            metadata={"source": {"indexed": True}},
        )
    stored = File._base_manager.get(pk=row.pk)
    assert (result.pk, created) == (row.pk, False)
    assert stored.is_trashed is False
    assert stored.metadata == {"source": {"indexed": True}}


def test_upload_consumes_nonce_and_persists_failure(drive: Any, settings: Any) -> None:
    """An oversized admitted upload spends its token and records its failure."""

    with actor_context(drive.alice):
        row = File.objects.draft(filename="too-large.png", drive_id=str(drive.sqid))
    settings.ANGEE_STORAGE_PROXY_UPLOAD_MAX_BYTES = 1
    with actor_context(drive.alice):
        token = row.issue_upload_token()
        admitted = File.objects.for_upload_token(token)
        with pytest.raises(exceptions.UploadTooLarge):
            admitted.receive_bytes(BytesIO(PNG_BYTES))
    stored = File._base_manager.get(pk=row.pk)
    assert stored.upload_envelope["used"] is True
    assert stored.upload_envelope["failure_reason"] == "too_large"
    assert stored.upload_state == UploadState.FAILED


def test_folder_tree_validation_saves_valid_parent(drive: Any) -> None:
    """Save validates the parent chain before persisting the new tree edge."""

    with system_context(reason="storage tree setup"):
        parent = Folder._base_manager.create(drive=drive, name="Parent")
        child = Folder._base_manager.create(drive=drive, name="Child")
    child.parent_id = parent.pk
    with system_context(reason="storage tree"):
        child.save()
    assert Folder._base_manager.get(pk=child.pk).parent_id == parent.pk


def test_attachment_locks_canonical_target_and_file_before_creation(
    drive: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attachment locks the canonical target, then the file, before its insert."""

    row = _proxy_upload(drive, PNG_BYTES)
    with system_context(reason="storage attachment setup"):
        target = MtiChild.objects.create(title="Attached", detail="target")
    canonical = generic_target(target)
    locks: list[type[models.Model]] = []
    select_for_update = models.QuerySet.select_for_update

    def capture_lock(queryset: Any, **kwargs: Any) -> Any:
        locks.append(queryset.model)
        return select_for_update(queryset, **kwargs)

    with monkeypatch.context() as patch, system_context(reason="storage attachment"):
        patch.setattr(models.QuerySet, "select_for_update", capture_lock)
        attachment = FileAttachment.objects.attach(row, target)
    assert locks == [MtiParent, File]
    stored = FileAttachment._base_manager.get(pk=attachment.pk)
    assert stored.file_id == row.pk
    assert stored.object_id == target.pk
    assert stored.content_type_id == canonical.content_type.pk


def test_storage_preview_does_not_mint_download_urls(
    drive: Any, monkeypatch: pytest.MonkeyPatch, settings: Any,
) -> None:
    """A real preview query reaches the nullable file field without minting a bearer."""

    settings.ROOT_URLCONF = "angee.storage.urls"
    row = _proxy_upload(drive, PNG_BYTES)
    admin = create_platform_admin("storage-preview-admin")
    name = f"storage-preview-{uuid4().hex}"  # an endpoint schema only this test dispatches to
    discovered = GraphQLSchemas([SchemaAddon({name: storage_schema.schemas["public"]})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: discovered))
    payload = {
        "query": "query PreviewFile($id: String!) { files_by_pk(id: $id) { id url } }",
        "variables": {"id": str(row.sqid)},
    }
    request = RequestFactory().post(
        "/graphql/public/", data=payload, content_type="application/json",
        HTTP_X_ANGEE_VIEW_AS=public_id_of(drive.alice),
    )
    request.user = admin
    with patch.object(File, "issue_download_token", autospec=True, side_effect=AssertionError("minted")) as mint:
        response = ActorMiddleware(lambda active: graphql_endpoint(active, name))(request)
        assert response.status_code == 200
        assert json.loads(response.content) == {"data": {"files_by_pk": {"id": str(row.sqid), "url": None}}}
        mint.assert_not_called()
    assert request.user is admin
    assert not hasattr(request, "view_as")

    # The same field on an ordinary request still reaches the real token owner.
    request = RequestFactory().post("/graphql/public/", data=payload, content_type="application/json")
    request.user = drive.alice
    with patch.object(File, "issue_download_token", autospec=True, side_effect=File.issue_download_token) as mint:
        response = ActorMiddleware(lambda active: graphql_endpoint(active, name))(request)
        assert response.status_code == 200
        data = json.loads(response.content)
        assert "errors" not in data
        assert data["data"]["files_by_pk"]["url"].startswith("/storage/download/")
        mint.assert_called_once()


def test_purge_preserves_bytes_when_an_enclosing_transaction_rolls_back(tmp_path: Path, drive: Any) -> None:
    row = _proxy_upload(drive, PNG_BYTES)
    pk, key = row.pk, row.storage_path
    with pytest.raises(RuntimeError), transaction.atomic(), system_context(reason="test.storage.purge.rollback"):
        row.purge()
        assert (tmp_path / key).exists()
        raise RuntimeError("rollback enclosing work")
    assert File._base_manager.filter(pk=pk).exists()
    assert (tmp_path / key).exists()


def test_backend_cache_includes_selected_implementation(tmp_path: Path, drive: Any) -> None:
    backend = drive.backend
    first = backend.storage
    with system_context(reason="test.storage.change_implementation"):
        Backend.objects.filter(pk=backend.pk).update(backend_class="local_folder")
        backend.refresh_from_db()
    assert isinstance(backend.storage, LocalFolderBackend)
    assert backend.storage is not first


def test_drive_local_file_path_uses_readable_live_file_and_native_location(drive, tmp_path):
    with system_context(reason="test local file location fixtures"):
        file, _created = File.objects.ingest_bytes(
            b"Manifest placeholder",
            filename="Manifest.db",
            owner_id=drive.alice.pk,
            drive_id=drive.sqid,
        )
    with actor_context(drive.alice):
        assert drive.with_actor(drive.alice).local_file_path("Manifest.db") == file.local_path()
        file.trash(reason="local file lookup excludes trash")
        assert drive.local_file_path("Manifest.db") is None
    stranger = get_user_model().objects.create_user(username="local-path-stranger")
    with actor_context(stranger), pytest.raises(PermissionDenied):
        drive.with_actor(stranger).local_file_path("Manifest.db")


@pytest.mark.django_db(transaction=True)
def test_file_purge_if_unretained_keeps_a_committed_message_part(drive: Any) -> None:
    with system_context(reason="test.storage.retained_message_file"):
        file, created = File.objects.ingest_bytes(
            b"retained by message", filename="retained.txt", drive_id=str(drive.sqid),
        )
        message = Message.objects.create(message_type="email", direction="inbound")
        part = Part.objects.create(message=message, file=file, type="text/plain")
    assert created and not connection.in_atomic_block
    with system_context(reason="test.storage.cleanup_message_file"):
        assert not file.purge_if_unretained()
    part.refresh_from_db()
    assert part.file_id == file.pk
    assert File._base_manager.filter(pk=file.pk).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["record", "message"])
@pytest.mark.parametrize("path", ["save", "save_base", "async", "bulk_update", "conflict_update", "update"])
def test_scoped_files_cannot_acquire_an_owner_on_any_write_path(drive, kind, path):
    """Even an audited writer cannot give scoped content a personal grant root."""
    with system_context(reason="test.storage.scoped_file"):
        row = File(drive=drive, filename="scoped.txt", content_hash="d" * 64, storage_path="scoped")
        if kind == "record":
            row.visibility = storage_models.FileVisibility.RECORD
        row.save(ownerless=True)
        if kind == "message":
            message = Message.objects.create(message_type="email", direction="inbound")
            Part.objects.create(message=message, file=row, type="text/plain")
        row.owner_id = drive.alice.pk
        with pytest.raises(ValidationError):
            if path == "save":
                row.save(update_fields=["owner"])
            elif path == "save_base":
                row.save_base(update_fields=["owner"])
            elif path == "async":
                async_to_sync(row.asave)(update_fields=["owner"])
            elif path == "bulk_update":
                File.objects.bulk_update([row], ["owner"])
            elif path == "conflict_update":
                File.objects.bulk_create([row], update_conflicts=True, update_fields=["owner"], unique_fields=["pk"])
            else:
                File.objects.filter(pk=row.pk).update(owner_id=drive.alice.pk)
    row.refresh_from_db()
    assert row.owner_id is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["save", "save_base", "async", "bulk_create", "conflict_update"])
def test_owned_record_file_inserts_are_refused(drive, path):
    row = File(drive=drive, owner=drive.alice, visibility=storage_models.FileVisibility.RECORD,
               filename="forged.txt", content_hash="e" * 64, storage_path="forged")
    with system_context(reason="test.storage.scoped_file"), pytest.raises(ValidationError):
        if path == "save":
            row.save()
        elif path == "save_base":
            row.save_base()
        elif path == "async":
            async_to_sync(row.asave)()
        else:
            File.objects.bulk_create([row], **(
                {"update_conflicts": True, "update_fields": ["owner"], "unique_fields": ["drive", "content_hash"]}
                if path == "conflict_update" else {}
            ))
    assert not File._base_manager.filter(content_hash="e" * 64).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["save", "save_base", "async", "bulk_create"])
def test_a_message_part_cannot_retain_a_personally_owned_file(drive, path):
    with system_context(reason="test.storage.message_file"):
        file = File.objects.create(drive=drive, owner=drive.alice, filename="personal", content_hash="f" * 64)
        message = Message.objects.create(message_type="email", direction="inbound")
        part = Part(message=message, file=file, type="text/plain")
        with pytest.raises(ValidationError):
            if path == "save":
                part.save()
            elif path == "save_base":
                part.save_base()
            elif path == "async":
                async_to_sync(part.asave)()
            else:
                Part.objects.bulk_create([part])
        assert not Part.objects.filter(message=message).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["save", "save_base", "async", "bulk_update", "conflict_update", "update"])
def test_a_message_part_cannot_be_repointed_to_a_personal_file(drive, path):
    with system_context(reason="test.storage.message_file"):
        file = File.objects.create(drive=drive, owner=drive.alice, filename="personal", content_hash="f" * 64)
        message = Message.objects.create(message_type="email", direction="inbound")
        part = Part.objects.create(message=message, type="text/plain")
        part.file = file
        with pytest.raises(ValidationError):
            if path == "save":
                part.save(update_fields=["file"])
            elif path == "save_base":
                part.save_base(update_fields=["file"])
            elif path == "async":
                async_to_sync(part.asave)(update_fields=["file"])
            elif path == "bulk_update":
                Part.objects.bulk_update([part], ["file"])
            elif path == "conflict_update":
                Part.objects.bulk_create([part], update_conflicts=True, update_fields=["file"], unique_fields=["pk"])
            else:
                Part.objects.filter(pk=part.pk).update(file=file)
        part.refresh_from_db()
        assert part.file_id is None
