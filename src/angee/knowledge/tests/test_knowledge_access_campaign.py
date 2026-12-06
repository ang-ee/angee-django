"""Knowledge reads fail closed and authored actions retain replay semantics."""

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import (
    PermissionDenied,
    actor_context,
    system_context,
)
from rebac.testing import assert_decisions

from angee.base.testing.permissions import grant_test_relation as _grant
from angee.base.testing.permissions import seat_cells
from angee.base.testing.queries import statement_body
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.schema import schemas
from angee.knowledge.testing import vault_for
from angee.provenance.context import changeset, changeset_model

Link = apps.get_model("knowledge", "Link")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
RecordBinding = apps.get_model("knowledge", "RecordBinding")
Vault = apps.get_model("knowledge", "Vault")
VaultContribution = apps.get_model("knowledge", "VaultContribution")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
Project = apps.get_model("projects", "Project")
Task = apps.get_model("projects", "Task")
Tag = apps.get_model("tags", "Tag")
TagAssignment = apps.get_model("tags", "TagAssignment")
ChatterDoc = apps.get_model("chatterdemo", "ChatterDoc")

CLONE = """
mutation Clone($template: ID!, $name: String!, $owned: Boolean!, $key: String) {
  create_vault_from(template: $template, name: $name, owned: $owned, idempotency_key: $key) {
    ok id message validation_errors
  }
}
"""


def test_the_policy_decides_every_knowledge_permission(db):
    seats = {name: create_user(f"knowledge-policy-{name}") for name in (
        "owner", "manager", "editor", "commenter", "viewer", "page-viewer", "outsider",
    )}
    seats["anonymous"] = AnonymousUser()
    vault = vault_for(seats["owner"])
    with actor_context(seats["owner"]):
        page = Page.objects.create_in(vault, title="Folder", kind=Page.PageKind.FOLDER)
        child = Page.objects.create_in(vault, title="Child", parent=page)
    for relation in ("manager", "editor", "commenter", "viewer"):
        _grant(vault, relation, seats[relation])
    _grant(page, "viewer", seats["page-viewer"])
    cells = []
    for row in (vault, page, child):
        readers = "owner manager editor commenter viewer" + (" page-viewer" if row != vault else "")
        cells.extend(seat_cells(seats.__getitem__,
            (row, "read", readers, "outsider anonymous"),
            (row, "comment", "owner manager editor commenter", "viewer page-viewer outsider anonymous"),
            (row, "write", "owner manager editor", "commenter viewer page-viewer outsider anonymous"),
            (row, "manage", "owner manager", "editor commenter viewer page-viewer outsider anonymous"),
            (row, "delete", "owner manager", "editor commenter viewer page-viewer outsider anonymous"),
        ))
    cells.extend(seat_cells(seats.__getitem__,
        (vault, "create", "outsider", "anonymous"),
        (page, "create", "owner manager editor", "commenter viewer outsider anonymous"),
        (vault, "share", "owner manager", "editor commenter viewer outsider anonymous"),
    ))
    assert_decisions(checks=cells)
    assert set(Page.objects.with_actor(seats["page-viewer"]).values_list("pk", flat=True)) == {page.pk, child.pk}
    assert not Vault.objects.with_actor(seats["page-viewer"]).exists()


def test_record_note_is_atomic_and_replays_the_original_binding(db, monkeypatch):
    owner = create_user("record-note-owner")
    vault = vault_for(owner, name="Notes")
    target = vault_for(owner, name="Target")
    manager = RecordBinding.objects
    with actor_context(owner):
        def fail_binding(*args, **kwargs):
            raise RuntimeError("Binding unavailable")

        monkeypatch.setattr(manager, "upsert", fail_binding)
        with pytest.raises(RuntimeError, match="Binding unavailable"):
            manager.create_note(target=target, vault=vault, body="A note\nDetails", idempotency_key="post-note")
        assert not Page.objects.filter(vault=vault).exists()
        assert not changeset_model().objects.filter(key="post-note").exists()
        monkeypatch.delattr(manager, "upsert")
        binding = manager.create_note(target=target, vault=vault, body="A note\nDetails", idempotency_key="post-note")
        replay = manager.create_note(target=target, vault=vault, body="A note\nDetails", idempotency_key="post-note")
        assert replay.pk == binding.pk
        assert Page.objects.filter(vault=vault).count() == 1
        assert MarkdownPage.objects.get(pk=binding.page_id).body == "A note\nDetails"


@pytest.mark.parametrize("missing_end", ["vault"])
def test_record_note_denial_leaves_no_page_or_receipt(db, missing_end):
    owner, writer = create_user("note-owner"), create_user("note-writer")
    vault = vault_for(owner, name="Notes")
    target = vault_for(owner, name="Target")
    _grant(target if missing_end == "vault" else vault, "editor", writer)
    with actor_context(writer), pytest.raises(PermissionDenied):
        RecordBinding.objects.create_note(target=target, vault=vault, body="Denied", idempotency_key="denied-note")
    with system_context(reason="test.note.rollback"):
        assert not Page.objects.filter(vault=vault).exists()
        assert not changeset_model().objects.filter(key="denied-note").exists()


def test_record_pages_projection_respects_role_and_knowledge_write(db):
    owner, reader = create_user("page-owner"), create_user("page-reader")
    vault = vault_for(owner, name="Pages")
    record = vault_for(owner, name="Record")
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Guide")
        MarkdownPage.objects.write_body(page, "A private note")
        binding = RecordBinding.objects.upsert(page=page, target=record, role="reference")
        RecordBinding.objects.upsert(page=page, target=record, role="related")
    _grant(record, "viewer", reader)
    _grant(vault, "viewer", reader)
    # Bindings take authority from their knowledge root; the target is a reference.
    schema = addon_schema(schemas, "console")
    query = """query ($id: ID!, $role: String) {
      record_knowledge_bindings(model_label: "knowledge.Vault", record_id: $id, role: $role) {
        id page page_title page_can_write role
        page_detail { id title created_at created_by_label markdown { body } }
      }
      record_knowledge_can_bind(model_label: "knowledge.Vault", record_id: $id)
    }"""
    variables = {"id": str(record.sqid), "role": "reference"}
    visible = result_data(execute_schema(schema, query, variables, user=reader))
    assert visible["record_knowledge_can_bind"] is False
    assert len(visible["record_knowledge_bindings"]) == 1
    binding_view = visible["record_knowledge_bindings"][0]
    assert {key: binding_view[key] for key in ("id", "page", "page_title", "page_can_write", "role")} == {
        "id": str(binding.sqid), "page": str(page.sqid), "page_title": "Guide",
        "page_can_write": False, "role": "reference",
    }
    detail = binding_view["page_detail"]
    assert detail["id"] == str(page.sqid)
    assert detail["title"] == "Guide"
    assert detail["created_at"]
    assert detail["created_by_label"]
    assert detail["markdown"] == {"body": "A private note"}
    owner_view = result_data(execute_schema(schema, query, variables, user=owner))
    assert owner_view["record_knowledge_can_bind"] is True
    assert owner_view["record_knowledge_bindings"][0]["page_can_write"] is True




def test_binding_writes_require_the_knowledge_owner_and_are_role_keyed(db):
    author, writer = create_user("binding-owner"), create_user("binding-writer")
    record_writer, reader = create_user("binding-record-writer"), create_user("binding-reader")
    knowledge = vault_for(author, name="Knowledge")
    record = vault_for(author, name="Record")
    with actor_context(author):
        page = Page.objects.create_in(knowledge, title="Guide")
    _grant(knowledge, "editor", writer)
    _grant(record, "editor", record_writer)
    for actor in (record_writer,):
        with actor_context(actor), pytest.raises(PermissionDenied):
            RecordBinding.objects.upsert(page=page, target=record)
    _grant(record, "editor", writer)
    with actor_context(writer):
        first = RecordBinding.objects.upsert(page=page, target=record)
        assert first.created_by_id == writer.pk
        assert RecordBinding.objects.upsert(page=page, target=record).pk == first.pk
        other_role = RecordBinding.objects.upsert(page=page, target=record, role="reference")
        assert other_role.pk != first.pk
    _grant(knowledge, "viewer", reader)
    _grant(record, "viewer", reader)
    with actor_context(reader):
        with CaptureQueriesContext(connection) as queries:
            listed = set(RecordBinding.objects.for_record(record).values_list("pk", flat=True))
        assert listed == {first.pk, other_role.pk}
        table = connection.ops.quote_name(RecordBinding._meta.db_table)
        assert sum(f"FROM {table}" in statement_body(query["sql"]) for query in queries) == 1
        with pytest.raises(PermissionDenied):
            RecordBinding.objects.unbind(page=page, target=record)
    with actor_context(writer):
        assert RecordBinding.objects.unbind(page=page, target=record) == 1
    with system_context(reason="test.binding.remaining"):
        assert list(RecordBinding.objects.values_list("pk", flat=True)) == [other_role.pk]


def test_binding_selections_chain_on_a_selected_population_and_keep_its_actor(db):
    author, stranger = create_user("binding-chain-author"), create_user("binding-chain-stranger")
    knowledge = vault_for(author, name="Chain knowledge")
    record = vault_for(author, name="Chain record")
    with actor_context(author):
        page = Page.objects.create_in(knowledge, title="Chained")
        RecordBinding.objects.upsert(page=page, target=record)
        reference = RecordBinding.objects.upsert(page=page, target=record, role="reference")
        vault_reference = RecordBinding.objects.upsert(vault=knowledge, target=record, role="reference")

    selected = RecordBinding.objects.with_actor(author).filter(role="reference")
    assert set(selected.for_record(record).values_list("pk", flat=True)) == {reference.pk, vault_reference.pk}
    assert list(selected.pages_for_record(record).values_list("pk", flat=True)) == [reference.pk]
    assert list(selected.for_knowledge(page).values_list("pk", flat=True)) == [reference.pk]
    assert not RecordBinding.objects.with_actor(stranger).filter(role="reference").for_record(record).exists()


def test_binding_accepts_typed_targets_and_refuses_untyped_targets(db):
    author = create_user("binding-target-owner")
    knowledge = vault_for(author, name="Knowledge")
    with actor_context(author):
        page = Page.objects.create_in(knowledge, title="Writable but not bindable")
        assert page.has_access("write") and RecordBinding.declares_target(Page)
        RecordBinding.objects.upsert(vault=knowledge, target=page)
        with pytest.raises(ValidationError):
            RecordBinding.objects.upsert(vault=knowledge, target=ContentType.objects.get_for_model(Vault))
    with system_context(reason="test.binding.refused"):
        assert RecordBinding.objects.count() == 1
    # Both canonical typed targets can carry a reference.
    query = """query ($model: String!, $id: ID!) { record_knowledge_can_bind(model_label: $model, record_id: $id) }"""
    schema = addon_schema(schemas, "console")
    for model, record, expected in (("knowledge.Page", page, True), ("knowledge.Vault", knowledge, True)):
        result = result_data(execute_schema(schema, query, {"model": model, "id": str(record.sqid)}, user=author))
        assert result["record_knowledge_can_bind"] is expected, model


def test_deleting_target_removes_bindings_without_deleting_knowledge(db):
    author = create_user("binding-owner")
    knowledge = vault_for(author, name="Knowledge")
    record = vault_for(author, name="Target")
    with actor_context(author):
        page = Page.objects.create_in(knowledge, title="Retained guide")
        RecordBinding.objects.upsert(page=page, target=record)
        RecordBinding.objects.upsert(vault=knowledge, target=record)
        record.delete()
    with system_context(reason="test.binding.cascade"):
        assert not RecordBinding.objects.exists()
        assert Page.objects.filter(pk=page.pk).exists()
        assert Vault.objects.filter(pk=knowledge.pk).exists()


def test_page_can_write_tracks_vault_permission_for_non_author_viewer(clone_template):
    fixture = clone_template
    schema = addon_schema(schemas, "public")
    query = "query ($id: String!) { pages_by_pk(id: $id) { id permissions } }"
    variables = {"id": str(fixture.note.sqid)}
    detail = result_data(execute_schema(schema, query, variables, user=fixture.actor))["pages_by_pk"]
    assert detail == {"id": str(fixture.note.sqid), "permissions": []}
    _grant(fixture.source, "editor", fixture.actor)
    detail = result_data(execute_schema(schema, query, variables, user=fixture.actor))["pages_by_pk"]
    assert detail["permissions"] == ["write"]
    stranger = create_user("page-stranger")
    assert result_data(execute_schema(schema, query, variables, user=stranger))["pages_by_pk"] is None


def test_graphql_clone_replays_after_template_access_is_lost(clone_template):
    """The wire returns the original result once the template is gone; ownership and unsharing are proved
    on the clone verb."""

    fixture = clone_template
    schema = addon_schema(schemas, "public")
    variables = {"template": str(fixture.source.sqid), "name": "API clone", "owned": True, "key": "api"}
    first = result_data(execute_schema(schema, CLONE, variables, user=fixture.actor))["create_vault_from"]
    assert first["ok"] is True
    with actor_context(fixture.author):
        fixture.source.delete()
    replay = result_data(execute_schema(schema, CLONE, variables, user=fixture.actor))["create_vault_from"]
    assert replay == first
    with system_context(reason="test.api.replay_count"):
        assert changeset_model()._base_manager.filter(
            scope=f"knowledge.vault.clone:{fixture.actor.pk}", key="api",
        ).count() == 1


def test_graphql_changed_clone_request_has_idempotency_conflict_code(clone_template):
    fixture = clone_template
    schema = addon_schema(schemas, "public")
    variables = {"template": str(fixture.source.sqid), "name": "API clone", "owned": False, "key": "api"}
    assert result_data(execute_schema(schema, CLONE, variables, user=fixture.actor))["create_vault_from"]["ok"]
    conflict = execute_schema(schema, CLONE, {**variables, "name": "Changed"}, user=fixture.actor)
    assert conflict.errors is not None
    assert conflict.errors[0].extensions["code"] == "CREATION_KEY_CONFLICT"


@pytest.mark.parametrize("caller", ["anonymous", "unreadable", "malformed"])
def test_graphql_clone_rejects_unauthorized_or_malformed_requests_without_creating_rows(clone_template, caller):
    fixture = clone_template
    schema = addon_schema(schemas, "public")
    actor = None if caller == "anonymous" else create_user("stranger") if caller == "unreadable" else fixture.actor
    template = "not-a-vault-id" if caller == "malformed" else str(fixture.source.sqid)
    result = execute_schema(
        schema, CLONE, {"template": template, "name": "Denied", "owned": True, "key": "denied"}, user=actor,
    )
    if caller == "anonymous":
        assert result.errors is not None
        assert "Authentication required" in result.errors[0].message
    else:
        outcome = result_data(result)["create_vault_from"]
        assert outcome["ok"] is False
        # The shared action guard projects missing/unreadable objects as a
        # message-only domain failure; it need not invent field validation.
        assert outcome["id"] is None
        assert outcome["message"]
    with system_context(reason="test.api.denied_count"):
        assert not changeset_model()._base_manager.filter(
            scope=f"knowledge.vault.clone:{fixture.actor.pk}", key="denied",
        ).exists()


@pytest.mark.parametrize("bound_manager", [False, True])
def test_record_note_and_binding_keep_locks_replay_and_rollback(
    db, monkeypatch, bound_manager,
):
    """Admission locks, replay, and failed writes use the model's database."""

    owner = create_user("record-note-lock-owner")
    vault = vault_for(owner, name="Notes")
    target = vault_for(owner, name="Target")
    manager = RecordBinding.objects.db_manager("default") if bound_manager else RecordBinding.objects
    with actor_context(owner), changeset(fresh=True):
        with CaptureQueriesContext(connection) as queries:
            binding = manager.create_note(
                target=target, vault=vault, body="Note", idempotency_key="note",
            )
        assert binding._state.db == "default"
        replay = manager.create_note(
            target=target, vault=vault, body="Note", idempotency_key="note",
        )
        assert replay.pk == binding.pk
        page = Page.objects.get(pk=binding.page_id)
        assert manager.upsert(target=target, page=page).pk == binding.pk
        if connection.vendor == "postgresql":
            locks = [row["sql"] for row in queries if "FOR NO KEY UPDATE" in row["sql"]]
            assert any(Vault._meta.db_table in sql for sql in locks)
            assert any(Page._meta.db_table in sql for sql in locks)

        def fail_binding(*args, **kwargs):
            raise RuntimeError("Binding unavailable")

        monkeypatch.setattr(manager, "upsert", fail_binding)
        with pytest.raises(RuntimeError, match="Binding unavailable"):
            manager.create_note(
                target=target, vault=vault, body="Must roll back", idempotency_key="rollback",
            )
        monkeypatch.delattr(manager, "upsert")
        assert Page.objects.filter(vault=vault).count() == 1
        assert not changeset_model().objects.filter(key="rollback").exists()
