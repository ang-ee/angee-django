"""Disclosure, canonical parents and independent occurrences over shared bytes."""

import hashlib
from io import BytesIO
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from rebac import PermissionDenied, actor_context, generic_target, system_context

from angee.iam.testing import stable_user_factory as stable_user_factory
from angee.storage.exceptions import UploadRecordDenied
from angee.storage.testing import PNG_BYTES
from angee.storage.testing import drive as drive

Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Folder = apps.get_model("storage", "Folder")
Task = apps.get_model("projects", "Task")


def test_image_drive_visibility_is_signed_in_without_a_wildcard(drive: Any, stable_user_factory: Any) -> None:
    member = stable_user_factory("member")
    guest = stable_user_factory("guest", audience="guest")
    image_drive = Drive.objects.image_drive()
    assert image_drive.visibility == "signed_in"
    with system_context(reason="fixtures.load"):
        assert list(image_drive.system_direct_record_access()) == []
    assert image_drive.with_actor(member).has_access("read")
    assert image_drive.with_actor(guest).has_access("read")
    assert not image_drive.with_actor(AnonymousUser()).has_access("read")
    with system_context(reason="tests.image.workspace"):
        Drive.objects.filter(pk=image_drive.pk).update(visibility="workspace")
    assert Drive.objects.with_actor(member).filter(pk=image_drive.pk).exists()
    assert not Drive.objects.with_actor(guest).filter(pk=image_drive.pk).exists()


@pytest.mark.parametrize("path", ["save", "update", "bulk_update"])
def test_drive_writer_cannot_disclose_a_drive(drive: Any, stable_user_factory: Any, path: str) -> None:
    writer = stable_user_factory("writer")
    with system_context(reason="fixtures.load"):
        drive.system_grant_record_access("editor", writer)
    with actor_context(writer), pytest.raises(PermissionDenied):
        row = Drive.objects.get(pk=drive.pk)
        row.visibility = "workspace"
        if path == "save":
            row.save(update_fields=["visibility"])
        elif path == "update":
            Drive.objects.filter(pk=drive.pk).update(visibility="workspace")
        else:
            Drive.objects.bulk_update([row], ["visibility"])
    assert Drive.system_queryset().get(pk=drive.pk).visibility == "private"
    with actor_context(drive.alice):
        drive.with_actor(drive.alice).visibility = "workspace"
        drive.save(update_fields=["visibility"])
    assert Drive.system_queryset().get(pk=drive.pk).visibility == "workspace"


def test_place_parent_and_record_occurrences_share_only_bytes(drive: Any) -> None:
    with system_context(reason="tests.files.records"):
        first = Task.objects.create(title="First record", owner=drive.alice)
        second = Task.objects.create(title="Second record", owner=drive.alice)
    source, _created = File.objects.ingest_bytes(
        PNG_BYTES,
        filename="proof.png",
        owner_id=drive.alice.pk,
        drive_id=str(drive.sqid),
    )
    assert source.parent == drive
    assert source.owner_id == drive.alice.pk
    with actor_context(drive.alice):
        a = source.with_actor(drive.alice).occurrence(first)
        b = source.with_actor(drive.alice).occurrence(second)
    assert len({source.pk, a.pk, b.pk}) == 3
    assert source.blob_id == a.blob_id == b.blob_id
    assert a.owner_id is b.owner_id is None
    assert (a.parent_content_type_id, a.parent_object_id) == (
        generic_target(first).content_type.pk,
        first.pk,
    )
    with system_context(reason="tests.files.replay"):
        assert source.occurrence(first).pk == a.pk
        assert a.open_stream().read() == b.open_stream().read() == PNG_BYTES


@pytest.mark.parametrize("path", ["save", "save_base", "update", "bulk_create"])
def test_record_owner_and_parent_are_persistence_invariants(drive: Any, path: str) -> None:
    with system_context(reason="tests.files.invariants"):
        record = Task.objects.create(title="Private record", owner=drive.alice)
        values = generic_target(record).lookups(File, "parent")
        row = File(drive=drive, filename="record.txt", content_hash="a" * 64, **values)
        if path == "bulk_create":
            row.owner = drive.alice
            with pytest.raises(ValidationError, match="ownerless|binding"):
                File.objects.bulk_create([row])
            return
        row.save()
        with pytest.raises(ValidationError, match="ownerless|binding"):
            if path == "update":
                File._base_manager.filter(pk=row.pk).update(owner=drive.alice)
            else:
                row.owner = drive.alice
                getattr(row, path)(update_fields=["owner"])
        row.owner = None
        with pytest.raises(ValidationError, match="binding"):
            File._base_manager.filter(pk=row.pk).update(**generic_target(drive).lookups(File, "parent"))


def test_folder_parent_is_canonical_and_keeps_personal_owner(drive: Any) -> None:
    with actor_context(drive.alice):
        folder = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Proofs")
        file = File.objects.draft(filename="proof.txt", folder_id=str(folder.sqid))
    assert file.parent == folder
    assert file.owner_id == drive.alice.pk


@pytest.mark.parametrize("path", ["save", "bulk_create"])
def test_disclosed_drive_insert_requires_candidate_manage(drive: Any, stable_user_factory: Any, path: str) -> None:
    writer, owner = stable_user_factory("writer"), stable_user_factory("other-owner")
    candidate = Drive(
        backend=drive.backend,
        slug=f"disclosed-{path}",
        name="Disclosed",
        prefix=f"disclosed/{path}",
        owner=owner,
        visibility="signed_in",
    )
    with actor_context(writer), pytest.raises(PermissionDenied, match="disclosure"):
        if path == "save":
            candidate.save()
        else:
            Drive.objects.bulk_create([candidate])
    with actor_context(owner):
        candidate.save()
    assert candidate.visibility == "signed_in"


@pytest.mark.django_db(transaction=True)
def test_purge_retains_the_blob_until_its_last_occurrence(drive: Any) -> None:
    with system_context(reason="tests.files.purge"):
        record = Task.objects.create(title="Record", owner=drive.alice)
        original, _created = File.objects.ingest_bytes(PNG_BYTES, filename="proof.png", drive_id=str(drive.sqid))
        copy = original.occurrence(record)
        blob_id, path = copy.blob_id, copy.storage_path
        original.purge()
        assert File.blob.field.related_model.objects.filter(pk=blob_id).exists()
        assert copy.read_verified(max_bytes=len(PNG_BYTES), expected_digest=copy.content_hash) == PNG_BYTES
        copy.purge()
        assert not File.blob.field.related_model.objects.filter(pk=blob_id).exists()
        assert not drive.storage.exists(path)


def test_external_refresh_and_rename_keep_occurrences_on_one_blob(drive: Any) -> None:
    values = {"drive": drive, "filename": "original.txt", "storage_path": "source.txt"}
    original = File.objects.index_external(**values, content_hash=hashlib.sha256(b"first").hexdigest(), size_bytes=5)
    with system_context(reason="tests.files.external"):
        record = Task.objects.create(title="Record", owner=drive.alice)
        copy = original.occurrence(record)
    updated = File.objects.index_external(
        **values,
        existing_pk=original.pk,
        content_hash=hashlib.sha256(b"second").hexdigest(),
        size_bytes=6,
    )
    with system_context(reason="tests.files.external.inspect"):
        copy.refresh_from_db()
    assert (copy.blob_id, copy.content_hash, copy.size_bytes) == (updated.blob_id, updated.content_hash, 6)
    renamed = File.objects.index_external(
        **{**values, "storage_path": "renamed.txt"},
        existing_pk=original.pk,
        content_hash=updated.content_hash,
        size_bytes=6,
    )
    with system_context(reason="tests.files.external.inspect"):
        copy.refresh_from_db()
    assert copy.blob_id == renamed.blob_id
    assert copy.storage_path == renamed.storage_path == "renamed.txt"


def test_place_move_authorizes_disclosure_and_rebinds_parent(drive: Any, stable_user_factory: Any) -> None:
    writer = stable_user_factory("writer")
    with system_context(reason="fixtures.load"):
        drive.system_grant_record_access("editor", writer)
    with actor_context(drive.alice):
        folder = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Destination")
        row = File.objects.draft(filename="move.txt", drive_id=str(drive.sqid))
    with actor_context(writer), pytest.raises(PermissionDenied):
        row.with_actor(writer).move(folder)
    row.with_actor(drive.alice).move(folder)
    assert row.parent == folder
    with system_context(reason="tests.files.move.verify"):
        row.refresh_from_db()
    assert row.parent == folder and row.folder_id == folder.pk


def test_message_attachment_uses_its_parent_occurrence(drive: Any) -> None:
    Part = apps.get_model("messaging", "Part")
    with system_context(reason="fixtures.load"):
        first, second = (Task.objects.create(title=name, owner=drive.alice) for name in ("First", "Second"))
        original, _created = File.objects.ingest_bytes(PNG_BYTES, filename="proof.png", drive_id=str(drive.sqid))
        messages = [
            record.message_system_post(body="File reference", message_type=None, subtype_key="note")
            for record in (first, second)
        ]
        parts = [Part.objects.attach_file(message, original) for message in messages]
        assert parts[0].file_id != parts[1].file_id
        assert parts[0].file.blob_id == parts[1].file.blob_id == original.blob_id
        assert parts[0].file.parent == first and parts[1].file.parent == second
        assert all(part.file.owner_id is None for part in parts)
        assert Part.objects.attach_file(messages[0], original).pk == parts[0].pk


@pytest.mark.parametrize("path", ["save", "save_base", "update", "bulk_update", "bulk_create"])
def test_message_parts_cannot_reuse_another_records_occurrence(drive: Any, path: str) -> None:
    Part = apps.get_model("messaging", "Part")
    with system_context(reason="fixtures.load"):
        first = Task.objects.create(title="First root", owner=drive.alice)
        second = Task.objects.create(title="Second root", owner=drive.alice)
        source, _created = File.objects.ingest_bytes(PNG_BYTES, filename="proof.png", drive_id=str(drive.sqid))
        foreign = source.occurrence(first)
        message = second.message_system_post(body="File reference", message_type=None, subtype_key="note")
        part = Part.objects.attach_file(message, source)
        with pytest.raises(ValidationError, match="message's parent"):
            if path == "bulk_create":
                Part.objects.bulk_create([Part(message=message, file=foreign, type="image/png")])
            elif path == "update":
                Part.objects.filter(pk=part.pk).update(file=foreign)
            else:
                part.file = foreign
                if path == "bulk_update":
                    Part.objects.bulk_update([part], ["file"])
                else:
                    getattr(part, path)(update_fields=["file"])


def test_parent_reads_equal_full_policy_and_keep_reader_authority(drive, stable_user_factory):
    from rebac import backend, to_subject_ref

    outsider = stable_user_factory("parent-nobody", audience="guest")
    viewer = stable_user_factory("file-viewer", audience="guest")
    with system_context(reason="fixtures.load"):
        record = Task.objects.create(title="Record parent", owner=drive.alice)
    place, _ = File.objects.ingest_bytes(
        PNG_BYTES, filename="place.png", owner_id=drive.alice.pk, drive_id=str(drive.sqid)
    )
    with actor_context(drive.alice):
        occurrence, _ = File.objects.ingest_bytes(
            PNG_BYTES, filename="record.png", record=record, drive_id=str(drive.sqid)
        )
    with system_context(reason="fixtures.load"):
        occurrence.system_grant_record_access("viewer", viewer)
    assert occurrence.parent == record and occurrence.owner_id is None
    assert occurrence.blob_id == place.blob_id
    for actor in (drive.alice, viewer, outsider):
        expected = set(
            File._base_manager.filter(
                backend().queryset_filter(
                    model=File,
                    subject=to_subject_ref(actor),
                    action="read",
                    using="default",
                )
            ).values_list("pk", flat=True)
        )
        rows = File.objects.through_parent(actor=actor)
        assert set(rows.values_list("pk", flat=True)) == expected
        assert {row.pk for row in rows} == expected
        for row in rows:
            assert row.actor() == to_subject_ref(actor)
            assert not row.is_sudo()
            assert row.has_access("read")
    read = File.objects.through_parent(actor=viewer).get(pk=occurrence.pk)
    with pytest.raises(PermissionDenied):
        read.require_access("write")
    with pytest.raises(PermissionDenied, match="Parent read admission"):
        File.objects.through_parent(actor=viewer).update(filename="stolen")
    assert list(File.objects.for_parent(record, actor=drive.alice)) == [occurrence]
    with actor_context(drive.alice):
        assert set(File.objects.with_same_content(File.objects.filter(pk=place.pk)).values_list("pk", flat=True)) == {
            place.pk,
            occurrence.pk,
        }


def test_record_ingestion_and_draft_check_parent_and_match_content_across_drives(drive, stable_user_factory):
    outsider = stable_user_factory("other-parent", audience="member")
    with system_context(reason="fixtures.load"):
        record = Task.objects.create(title="Owned evidence", owner=drive.alice)
        other_record = Task.objects.create(title="Other owned evidence", owner=drive.alice)
        foreign = Task.objects.create(title="Foreign evidence", owner=outsider)
        other_drive = Drive.objects.create(
            backend=drive.backend,
            slug="other",
            name="Other",
            prefix="other",
            owner=drive.alice,
        )
    with actor_context(drive.alice):
        first, _ = File.objects.ingest_bytes(
            PNG_BYTES,
            filename="first.png",
            record=record,
            drive_id=str(drive.sqid),
        )
        second, _ = File.objects.ingest_stream(
            BytesIO(PNG_BYTES),
            filename="second.png",
            record=other_record,
            drive_id=str(other_drive.sqid),
            content_hash=hashlib.sha256(PNG_BYTES).hexdigest(),
            size_bytes=len(PNG_BYTES),
        )
        draft = File.objects.draft(filename="draft.png", record=record, drive_id=str(drive.sqid))
        assert first.parent == draft.parent == record
        assert second.parent == other_record
        assert first.blob_id != second.blob_id  # A blob's physical identity belongs to its drive.
        assert set(File.objects.with_same_content(File.objects.filter(pk=first.pk)).values_list("pk", flat=True)) == {
            first.pk,
            second.pk,
        }
        with pytest.raises(PermissionDenied):
            File.objects.ingest_bytes(PNG_BYTES, filename="denied.png", record=foreign, drive_id=str(drive.sqid))
        with pytest.raises(UploadRecordDenied):
            File.objects.draft(filename="denied.png", record=foreign, drive_id=str(drive.sqid))


def test_record_reingest_of_identical_bytes_returns_the_records_row(drive):
    """An ownerless ingest that meets its own bytes on the same record resolves to that row."""

    with system_context(reason="fixtures.load"):
        record = Task.objects.create(title="Repeated evidence", owner=drive.alice)
    with actor_context(drive.alice):
        first, created = File.objects.ingest_bytes(
            PNG_BYTES, filename="first.png", record=record, drive_id=str(drive.sqid),
        )
        again, created_again = File.objects.ingest_bytes(
            PNG_BYTES, filename="again.png", record=record, drive_id=str(drive.sqid),
        )
    assert created and not created_again
    assert again.pk == first.pk and again.owner_id is None and again.parent == record
