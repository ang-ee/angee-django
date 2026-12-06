"""The storage decision table, its enforcement points, and the verbs that write file audiences."""

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from rebac import (
    actor_context,
    system_context,
    to_subject_ref,
)
from rebac.actors import NoActorResolvedError
from rebac.display import is_display_row
from rebac.errors import PermissionDenied
from rebac.models import active_relationship_model
from tests.mtidemo.models import MtiChild, MtiChildProxy, MtiParent

from angee.base.exceptions import RecordAccessSubjectRefused
from angee.base.identity import public_subject_ref
from angee.base.testing.queries import statement_startswith
from angee.graphql.relations import actor_scoped_public_id, actor_scoped_to_one
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_platform_admin, create_user
from angee.knowledge.testing import vault_for
from angee.storage import exceptions, views
from angee.storage import schema as storage_schema
from angee.storage.testing import PNG_BYTES
from angee.storage.testing import drive as drive
from angee.storage.testing import proxy_upload as _proxy_upload
from angee.storage.uploads import DOWNLOAD_TOKEN_MAX_AGE, DOWNLOAD_TOKEN_SALT, DOWNLOAD_TOKEN_WINDOW

Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
FileAttachment = apps.get_model("storage", "FileAttachment")
Folder = apps.get_model("storage", "Folder")
MimeType = apps.get_model("storage", "MimeType")
Tag = apps.get_model("tags", "Tag")
TagAssignment = apps.get_model("tags", "TagAssignment")

def test_download_urls_are_window_aligned_and_expire_from_the_window_start(drive: Any, monkeypatch) -> None:
    row = _proxy_upload(drive, PNG_BYTES)
    start = 1_800_000_000 // DOWNLOAD_TOKEN_WINDOW * DOWNLOAD_TOKEN_WINDOW
    with actor_context(drive.alice):
        monkeypatch.setattr("time.time", lambda: start + 1)
        first = row.download_url()
        monkeypatch.setattr("time.time", lambda: start + DOWNLOAD_TOKEN_WINDOW - 1)
        assert row.download_url() == first
        token = parse_qs(urlsplit(first).query)["token"][0]
        assert File.objects.for_download_token(token).pk == row.pk
        monkeypatch.setattr("time.time", lambda: start + DOWNLOAD_TOKEN_WINDOW)
        assert row.download_url() != first
        monkeypatch.setattr("time.time", lambda: start + DOWNLOAD_TOKEN_MAX_AGE)
        assert File.objects.for_download_token(token).pk == row.pk
        monkeypatch.setattr("time.time", lambda: start + DOWNLOAD_TOKEN_MAX_AGE + 1)
        with pytest.raises(exceptions.UploadDenied, match="expired"):
            File.objects.for_download_token(token)


def test_download_url_changes_for_new_content_inside_one_window(drive: Any, monkeypatch) -> None:
    row = _proxy_upload(drive, PNG_BYTES)
    monkeypatch.setattr("time.time", lambda: 1_800_000_001)
    with actor_context(drive.alice):
        first = row.download_url()
        row.content_hash = "f" * 64
        assert row.download_url() != first


def test_record_files_query_requires_record_and_file_read_and_uploads_need_the_arm(
    drive: Any,
) -> None:
    reader, stranger = create_user("record-files-reader"), create_user("record-files-stranger")
    with system_context(reason="test.storage.record_files.seed"):
        file = File.objects.create(
            drive=drive, filename="attached.txt", content_hash="d" * 64, 
            upload_state="ready",
        )
        attachment = FileAttachment.objects.attach(file, drive)
        # Drives lend record files nothing and a published record file's owner reads it only
        # through its records, so the drive's writer reads this one as a named viewer.
        file.grant_record_access("viewer", drive.alice)
    with actor_context(drive.alice):
        drive.with_actor(drive.alice).grant_record_access("viewer", reader)
    schema = addon_schema(storage_schema.schemas, "public")
    query = """query ($model: String!, $id: ID!) {
      record_files(model_label: $model, record_id: $id) {
        can_upload attachments { __typename id file { id filename } }
      }
    }"""
    variables = {"model": "storage.Drive", "id": str(drive.sqid)}
    listed = [{
        "__typename": "FileAttachmentType", "id": str(attachment.sqid),
        "file": {"id": str(file.sqid), "filename": "attached.txt"},
    }]
    assert File.declares_target(type(drive))
    visible = result_data(execute_schema(schema, query, variables, user=reader))["record_files"]
    assert visible == {"can_upload": False, "attachments": listed}
    owner_view = result_data(execute_schema(schema, query, variables, user=drive.alice))["record_files"]
    assert owner_view == {"can_upload": True, "attachments": listed}
    assert result_data(execute_schema(schema, query, variables, user=stranger))["record_files"] == {
        "can_upload": False, "attachments": [],
    }


def test_file_attachments_redact_unreadable_records_and_recheck_revocation(drive: Any) -> None:
    reader, stranger = create_user("attachment-reader"), create_user("attachment-stranger")
    with system_context(reason="test.storage.reverse_attachments.seed"):
        file = File.objects.create(
            drive=drive, filename="attached.txt", content_hash="e" * 64,
            upload_state="ready",
        )
        edge = FileAttachment.objects.attach(file, drive)
        file.grant_record_access("viewer", reader)
    schema = addon_schema(storage_schema.schemas, "public")
    query = """query ($file: ID!) {
      file_attachments(file: $file) { id model_label record_id }
    }"""
    variables = {"file": str(file.sqid)}

    def read(user: Any) -> list[dict[str, Any]]:
        return result_data(execute_schema(schema, query, variables, user=user))["file_attachments"]

    assert read(stranger) == []
    assert read(reader) == [{"id": str(edge.sqid), "model_label": None, "record_id": None}]
    with actor_context(drive.alice):
        drive.with_actor(drive.alice).grant_record_access("viewer", reader)
    assert read(reader) == [{
        "id": str(edge.sqid), "model_label": "storage.Drive", "record_id": str(drive.sqid),
    }]
    with system_context(reason="test.storage.reverse_attachments.revoke"):
        file.revoke_record_access("viewer", reader)
        drive.revoke_record_access("viewer", reader)
    assert read(reader) == []


@pytest.mark.parametrize("parents_readable", [False, True])
def test_file_parent_ids_are_redacted_and_batched_at_six_and_twenty_four_rows(
    drive: Any, parents_readable: bool,
) -> None:
    reader = create_user("parent-projection-reader")
    with system_context(reason="test.storage.parents.seed"):
        folders = [Folder.objects.create(drive=drive, name=f"Folder {i}") for i in range(12)]
        rows = [File.objects.create(
            drive=drive, folder=folders[i // 2], filename=f"{i:02}.txt", content_hash=f"{i:064x}",
        ) for i in range(24)]
        for row in rows:
            row.grant_record_access("viewer", reader)
    if parents_readable:
        with actor_context(drive.alice):
            drive.with_actor(drive.alice).grant_record_access("viewer", reader)
    schema = addon_schema(storage_schema.schemas, "public")
    counts = []
    for limit in (6, 24):
        with CaptureQueriesContext(connection) as captured:
            data = result_data(execute_schema(schema, """
                query Files($limit: Int!) {
                  files(limit: $limit, order_by: [{filename: asc}]) { id drive folder }
                }
            """, {"limit": limit}, user=reader))["files"]
        assert data == [
            {"id": str(row.sqid), "drive": str(drive.sqid), "folder": str(folders[i // 2].sqid)}
            for i, row in enumerate(rows[:limit])
        ]
        counts.append(len(captured))
    assert counts[0] == counts[1], f"Parent projections added per-row queries: {counts}"


def test_folder_and_drive_projections_hide_unreadable_parents(drive: Any) -> None:
    reader = create_user("folder-only-reader")
    with system_context(reason="test.storage.folder.parents"):
        parent = Folder.objects.create(drive=drive, name="Private parent")
        child = Folder.objects.create(drive=drive, parent=parent, owner=reader, name="Visible child")
    schema = addon_schema(storage_schema.schemas, "public")
    query = "query Folder($id: String!) { folders_by_pk(id: $id) { id drive parent ancestors { id name } } }"
    expected = {"id": str(child.sqid), "drive": str(drive.sqid), "parent": str(parent.sqid), "ancestors": []}
    assert result_data(execute_schema(schema, query, {"id": str(child.sqid)}, user=reader))["folders_by_pk"] == expected
    with actor_context(drive.alice):
        drive.with_actor(drive.alice).grant_record_access("viewer", reader)
    expected.update(
        drive=str(drive.sqid), parent=str(parent.sqid),
        ancestors=[{"id": str(parent.sqid), "name": parent.name}],
    )
    assert result_data(execute_schema(schema, query, {"id": str(child.sqid)}, user=reader))["folders_by_pk"] == expected
    backend_query = "query Drive($id: String!) { drives_by_pk(id: $id) { backend } }"
    assert result_data(execute_schema(
        schema, backend_query, {"id": str(drive.sqid)}, user=reader,
    ))["drives_by_pk"] == {"backend": str(drive.backend.sqid)}
    admin = create_platform_admin("backend-reader")
    assert result_data(execute_schema(
        schema, backend_query, {"id": str(drive.sqid)}, user=admin,
    ))["drives_by_pk"] == {"backend": str(drive.backend.sqid)}


@pytest.mark.parametrize("factory", [actor_scoped_public_id, actor_scoped_to_one])
def test_guarded_relation_rechecks_sudo_cache_and_reuses_actor_scoped_cache(
    drive: Any, factory: Any, django_assert_num_queries: Any,
) -> None:
    reader = create_user("guarded-reader")
    with system_context(reason="test.storage.cached.parent"):
        row = File.objects.create(drive=drive, filename="cache.txt", content_hash="a" * 64)
        row = File.objects.select_related("drive").get(pk=row.pk)
    resolver = factory("drive").base_resolver.wrapped_func
    with actor_context(reader):
        projected = resolver(row)
        if factory is actor_scoped_public_id:
            assert projected == str(drive.sqid)
        else:
            assert projected.pk == drive.pk and is_display_row(projected)
            assert projected.name is None
    with actor_context(drive.alice):
        row.drive = Drive.objects.get(pk=drive.pk)
        with django_assert_num_queries(0):
            result = resolver(row)
        assert (str(result) if factory is actor_scoped_public_id else result.pk) == (
            str(drive.sqid) if factory is actor_scoped_public_id else drive.pk
        )
        row._state.fields_cache["drive"] = None
        with django_assert_num_queries(0):
            projected = resolver(row)
            assert (projected if factory is actor_scoped_public_id else projected.pk) == (
                str(drive.sqid) if factory is actor_scoped_public_id else drive.pk
            )
        empty = File(drive=drive, filename="no-folder.txt")
        with django_assert_num_queries(0):
            assert factory("folder").base_resolver.wrapped_func(empty) is None


async def _streamed_body(response: Any) -> bytes:
    """Collect a download's asynchronously streamed body."""

    return b"".join([block async for block in response.streaming_content])


@pytest.mark.django_db(transaction=True)
def test_download_bearer_rechecks_issuing_actor_before_conditional_response(drive: Any) -> None:
    row = _proxy_upload(drive, PNG_BYTES)
    reader = create_user("download-viewer")
    with actor_context(drive.alice):
        row.with_actor(drive.alice).grant_record_access("viewer", reader)
    with actor_context(reader):
        token = row.issue_download_token()
    claims = signing.loads(token, salt=DOWNLOAD_TOKEN_SALT)
    assert claims == {"file": str(row.sqid), "actor": str(public_subject_ref(to_subject_ref(reader)))}
    explicit = row.issue_download_token(actor=reader)
    assert signing.loads(explicit, salt=DOWNLOAD_TOKEN_SALT) == claims
    request = RequestFactory().get(f"/download?token={token}")
    response = views.download(request, row.filename)
    assert response.status_code == 200
    etag = response["ETag"]
    assert async_to_sync(_streamed_body)(response) == PNG_BYTES
    response.close()
    conditional = RequestFactory().get(f"/download?token={token}", HTTP_IF_NONE_MATCH=etag)
    assert views.download(conditional, row.filename).status_code == 304
    with actor_context(drive.alice):
        row.with_actor(drive.alice).revoke_record_access("viewer", reader)
        # Request/ambient authority must not replace the token's revoked subject.
        assert views.download(conditional, row.filename).status_code == 403
        assert views.download(request, row.filename).status_code == 403


@pytest.mark.parametrize("actor_claim", [None, "", "not-a-subject", "auth/user:not-a-public-id"])
def test_download_rejects_legacy_and_malformed_actor_claims(drive: Any, actor_claim: Any) -> None:
    row = _proxy_upload(drive, PNG_BYTES)
    claims = {"file": str(row.sqid)}
    if actor_claim is not None:
        claims["actor"] = actor_claim
    token = signing.dumps(claims, salt=DOWNLOAD_TOKEN_SALT)
    with pytest.raises(exceptions.UploadDenied):
        File.objects.for_download_token(token)
    with system_context(reason="test.storage.actorless.token"), pytest.raises(NoActorResolvedError):
        row.issue_download_token()


def test_attach_rejects_missing_authority_even_with_sudo_loaded_inputs(drive: Any) -> None:
    """Sudo-loaded inputs confer neither source read nor canonical destination write."""
    row = _proxy_upload(drive, PNG_BYTES)
    task_model = apps.get_model("projects", "Task")
    with system_context(reason="fixtures.load"):
        foreign = task_model.objects.create(title="Foreign", owner=drive.alice)
    for missing in ("file_read", "target_write", "undeclared_target", "untyped_target"):
        actor = create_user(f"attach-{missing}")
        with system_context(reason="fixtures.load"):
            target = task_model.objects.create(title=missing, owner=actor)
        if missing != "file_read":
            with actor_context(drive.alice):
                row.with_actor(drive.alice).grant_record_access("viewer", actor)
        expected: type[Exception] = PermissionDenied
        if missing == "target_write":
            target = foreign
        elif missing == "undeclared_target":
            target = vault_for(actor, name="Not attachable")
            expected = ValidationError
        elif missing == "untyped_target":
            target = MimeType._base_manager.first()
            expected = ValueError
        with actor_context(actor), pytest.raises(expected):
            FileAttachment.objects.attach(row.sudo(reason="tests.input"), target)
    with system_context(reason="fixtures.load"):
        assert FileAttachment.objects.count() == 0
        assert File.objects.count() == 1


def test_attach_lists_and_detaches_under_the_actor_with_one_scoped_statement(drive: Any) -> None:
    row = _proxy_upload(drive, PNG_BYTES)
    editor, reader = create_user("attach-editor"), create_user("attach-file-reader")
    with system_context(reason="fixtures.load"):
        target = apps.get_model("projects", "Task").objects.create(title="Declared", owner=editor)
    with actor_context(drive.alice):
        row.with_actor(drive.alice).grant_record_access("viewer", editor)
        row.grant_record_access("viewer", reader)
    with actor_context(editor):
        assert not row.with_actor(editor).has_access("write")
        attachment = FileAttachment.objects.attach(row, target, label="Declared")
        assert attachment.created_by_id == editor.pk
        assert attachment.file_id != row.pk
        assert FileAttachment.objects.attach(row, target).pk == attachment.pk
    with actor_context(reader):
        assert not FileAttachment.objects.for_record(target).exists()
    with actor_context(editor):
        target.with_actor(editor).grant_record_access("viewer", reader)
    with actor_context(reader):
        with CaptureQueriesContext(connection) as queries:
            listed = list(FileAttachment.objects.for_record(target).values_list("pk", flat=True))
        assert listed == [attachment.pk]
        table = connection.ops.quote_name(FileAttachment._meta.db_table)
        assert sum(statement_startswith(query["sql"], ("SELECT", "WITH")) and f"FROM {table}" in query["sql"]
                   for query in queries) == 1, [query["sql"] for query in queries]
        with pytest.raises(PermissionDenied):
            FileAttachment.objects.filter(pk=attachment.pk).delete()
    with actor_context(editor):
        assert FileAttachment.objects.filter(pk=attachment.pk).delete()[0] == 1
    with system_context(reason="fixtures.load"):
        assert not FileAttachment.objects.exists()


def test_attach_converges_on_canonical_parent_and_proxy_with_actor_scoped_result(drive: Any) -> None:
    row = _proxy_upload(drive, PNG_BYTES)
    admin = create_platform_admin("canonical-attachment-admin")
    with system_context(reason="test.storage.attach.canonical"):
        child = MtiChild.objects.create(title="Parent", detail="Child")
        parent = MtiParent.objects.get(pk=child.pk)
        proxy = MtiChildProxy.objects.get(pk=child.pk)
        first = FileAttachment.objects.attach(row, child)
    with actor_context(admin):
        second = FileAttachment.objects.attach(row, parent)
        third = FileAttachment.objects.attach(row, proxy)
        assert second.actor() == third.actor()
        assert second.actor() is not None
    assert first.pk == second.pk == third.pk
    assert first.content_type.model_class() is MtiParent


def test_holder_refusal_blocks_every_storage_share_path_without_a_tuple(
    drive: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _proxy_upload(drive, PNG_BYTES)
    refused = create_user("refused-holder")
    with system_context(reason="test.storage.refusal.baseline"):
        count = active_relationship_model().objects.count()

    def refuse(self: Any, relation: str, subject: Any) -> None:
        raise RecordAccessSubjectRefused()

    monkeypatch.setattr(File, "validate_record_access_subject", refuse)
    for share in (
        lambda: row.grant_record_access("viewer", refused),
        lambda: row.transfer_ownership(refused),
        lambda: File.objects.ingest_bytes(
            PNG_BYTES, filename="dedup.png", drive_id=str(drive.sqid), owner_id=refused.pk,
        ),
    ):
        with actor_context(drive.alice), pytest.raises(RecordAccessSubjectRefused):
            share()
    with system_context(reason="test.storage.refusal.inspect"):
        assert active_relationship_model().objects.count() == count
        row.refresh_from_db()
    assert row.owner_id == drive.alice.pk
    assert not row.with_actor(refused).has_access("read")




