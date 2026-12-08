"""Trash hides page listings; only deleters browse and restore removed pages."""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from django.apps import apps
from rebac import PermissionDenied, actor_context, system_context, to_object_ref, to_subject_ref
from rebac.backends import backend

from angee.base.testing.permissions import grant_test_relation
from angee.graphql import records
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.projects.testing.fixtures import activity_catalog as activity_catalog
from angee.storage.testing import PNG_BYTES, proxy_upload
from angee.storage.testing import drive as drive

knowledge_schema = importlib.import_module("angee.knowledge.schema")

pytestmark = pytest.mark.django_db

TRASH = """
mutation Trash($id: ID!, $reason: String!, $confirm: Boolean!) {
  trash_record(target_type: "knowledge/page", target_id: $id, reason: $reason, confirm: $confirm) {
    ok message validation_errors
  }
}
"""
RESTORE = """
mutation Restore($id: ID!) {
  restore_record(target_type: "knowledge/page", target_id: $id, confirm: true) { ok message }
}
"""

Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")


@pytest.fixture
def vault() -> Any:
    """A vault its owner manages, read by a viewer and written by an editor."""

    owner, reader, editor = (create_user(f"trash-{role}") for role in ("owner", "reader", "editor"))
    vault = vault_for(owner)
    with system_context(reason="test.knowledge.trash.roles"):
        vault.with_actor(owner).grant_record_access("viewer", reader)
        vault.with_actor(owner).grant_record_access("editor", editor)
    with actor_context(owner):
        vault.grant_record_access("viewer", reader)
        vault.grant_record_access("editor", editor)
        folder = Page.objects.create_in(vault, title="Projects", kind=Page.PageKind.FOLDER)
        Page.objects.create_in(vault, title="Plan", parent=folder, body="octopus roadmap")
        Page.objects.create_in(vault, title="Notes", body="octopus sightings")
    vault.owner_user, vault.reader, vault.editor, vault.folder = owner, reader, editor, folder
    return vault


def test_manager_trashes_a_folder_and_active_lists_omit_its_whole_subtree(vault: Any) -> None:
    """Trash removes ordinary readers' access; managers can inspect and restore it."""

    assert _visible(vault.reader) == ["Notes", "Plan", "Projects"]
    outcome = _run(TRASH, {"id": vault.folder.sqid, "reason": "  Superseded  ", "confirm": True}, vault.owner_user)
    assert outcome == {"ok": True, "message": "Moved to the trash.", "validation_errors": None}

    for user in (vault.reader, vault.editor):
        with actor_context(user):
            assert not vault.folder.with_actor(user).check_access("read").allowed
            assert not Page.objects.including_trashed().filter(pk=vault.folder.pk).exists()
            assert not Page.objects.filter(pk=vault.folder.pk).exists()
        assert _visible(user) == ["Notes"]
        data = _query(
            """
            query Reads($vault: ID!, $id: String!) {
              pages_aggregate(where: {is_trashed: {_eq: false}}) { aggregate { count } }
              search_pages(vault: $vault, query: "octopus") { title }
              pages_by_pk(id: $id) { title }
            }
            """,
            {"vault": vault.sqid, "id": vault.folder.sqid},
            user,
        )
        assert data == {
            "pages_aggregate": {"aggregate": {"count": 1}},
            "search_pages": [{"title": "Notes"}],
            "pages_by_pk": None,
        }

    removed = _query(
        """
        query Removed {
          pages(where: {is_trashed: {_eq: true}}) {
            title is_trashed trash_reason trashed_by_label trashed_at permissions
          }
        }
        """,
        {},
        vault.owner_user,
    )["pages"]
    assert sorted((row["title"], row["is_trashed"], row["trash_reason"]) for row in removed) == [
        ("Plan", True, "Superseded"),
        ("Projects", True, "Superseded"),
    ]
    assert len({row["trashed_at"] for row in removed}) == 1
    assert all(row["trashed_by_label"] and "delete" in row["permissions"] for row in removed)
    roots = "query { pages(where: {is_trashed: {_eq: true}, removed_root: {_eq: true}}) { title } }"
    assert _query(roots, {}, vault.owner_user)["pages"] == [{"title": "Projects"}]
    assert _query(roots, {}, vault.reader)["pages"] == []
    search = _query(
        'query Search($vault: ID!) { search_pages(vault: $vault, query: "octopus") { title } }',
        {"vault": vault.sqid},
        vault.owner_user,
    )
    assert search == {"search_pages": [{"title": "Notes"}]}

    assert _run(RESTORE, {"id": vault.folder.sqid}, vault.owner_user)["ok"] is True
    assert _visible(vault.reader) == ["Notes", "Plan", "Projects"]
    restored = Page.objects.as_user(vault.owner_user).get(pk=vault.folder.pk)
    assert (restored.is_trashed, restored.trashed_by_id, restored.trash_reason) == (False, None, "")


def test_only_page_deleters_get_the_trash_verbs(vault: Any) -> None:
    """An editor without delete authority cannot trash, even the page they wrote."""

    with actor_context(vault.editor):
        own = Page.objects.create_in(vault, title="Draft", body="mine")
    readable = _query("query { pages { title permissions } }", {}, vault.editor)["pages"]
    assert all("delete" not in row["permissions"] for row in readable)

    refused = _run(TRASH, {"id": own.sqid, "reason": "", "confirm": True}, vault.editor)
    assert refused["ok"] is False
    unconfirmed = _run(TRASH, {"id": own.sqid, "reason": "", "confirm": False}, vault.owner_user)
    assert unconfirmed["ok"] is False and "confirm" in unconfirmed["validation_errors"]
    oversized = _run(TRASH, {"id": own.sqid, "reason": "x" * 1001, "confirm": True}, vault.owner_user)
    assert oversized["ok"] is False and "reason" in oversized["validation_errors"]
    assert "Draft" in _visible(vault.editor)

    assert _run(TRASH, {"id": own.sqid, "reason": "", "confirm": True}, vault.owner_user)["ok"] is True
    assert _run(RESTORE, {"id": own.sqid}, vault.editor)["ok"] is False
    assert _run(TRASH, {"id": own.sqid, "reason": "", "confirm": True}, vault.owner_user)["ok"] is False


def test_trash_row_flag_tracks_live_state_in_model_and_queryset_reads(vault: Any) -> None:
    """The constant guard conceals trash from readers and editors, retaining managers."""

    for trashed in (False, True, False):
        if trashed:
            vault.folder.with_actor(vault.owner_user).trash(reason="Superseded")
        elif vault.folder.is_trashed:
            vault.folder.with_actor(vault.owner_user).restore()
        for user in (vault.owner_user, vault.reader, vault.editor):
            allowed = not trashed or user == vault.owner_user
            assert vault.folder.with_actor(user).has_access("read") is allowed
            assert Page.objects.including_trashed().with_actor(user).filter(pk=vault.folder.pk).exists() is allowed


def test_editor_can_trash_a_live_page_but_cannot_restore_it(vault: Any) -> None:
    """The model verbs require write, which only managers retain on a trashed page."""

    page = vault.folder.with_actor(vault.editor)
    assert page.has_access("write")
    page.trash(reason="Superseded")

    stored = Page.objects.including_trashed().as_user(vault.owner_user).get(pk=page.pk)
    assert stored.is_trashed and stored.trashed_by_id == vault.editor.pk
    assert not page.has_access("write")
    with pytest.raises(PermissionDenied):
        page.restore()

    stored.refresh_from_db()
    assert stored.is_trashed
    stored.restore()
    assert Page.objects.as_user(vault.editor).filter(pk=page.pk).exists()


@pytest.mark.parametrize("grant_on", ["vault", "ancestor", "page"])
@pytest.mark.parametrize("resource", ["page", "thread", "file", "activity"])
def test_trash_and_restore_gate_page_and_parent_permissions(
    drive: Any,
    activity_catalog: None,
    subtests: pytest.Subtests,
    grant_on: str,
    resource: str,
) -> None:
    """Trash gates native and application access; restore recovers each seat's rights."""

    seats = {role: create_user(f"page-trash-{role}") for role in ("commenter", "editor", "manager")}
    vault = vault_for(drive.alice)
    with actor_context(drive.alice):
        ancestor = Page.objects.create_in(vault, title="Folder", kind=Page.PageKind.FOLDER)
        page = Page.objects.create_in(vault, title="Page", parent=ancestor, body="Original")
        target = {"vault": vault, "ancestor": ancestor, "page": page}[grant_on]
        for role, actor in seats.items():
            grant_test_relation(target, role, actor)
        if resource == "thread":
            row = apps.get_model("messaging", "ThreadAttachment").objects.ensure_for_record(page).thread
        elif resource == "file":
            row = proxy_upload(drive, PNG_BYTES).occurrence(page)
        elif resource == "activity":
            row = apps.get_model("projects", "Activity").objects.schedule(page, title="Review", assignee=drive.alice)
        else:
            row = page

    for state in ("live", "trashed", "restored"):
        if state == "trashed":
            page.with_actor(seats["manager"]).trash(reason="Superseded")
        elif state == "restored":
            page.with_actor(seats["manager"]).restore()
        for role, actor in seats.items():
            for permission in ("read", "comment", "write"):
                allowed = role == "manager" or (state != "trashed" and (permission != "write" or role == "editor"))
                with subtests.test(state=state, role=role, permission=permission):
                    native = backend().check_access(
                        subject=to_subject_ref(actor),
                        resource=to_object_ref(row),
                        action=permission,
                    )
                    assert native.allowed is allowed
                    assert row.with_actor(actor).has_access(permission) is allowed
                    if allowed:
                        row.require_access(permission, actor)
                    else:
                        with pytest.raises(PermissionDenied):
                            row.require_access(permission, actor)
                    rows = Page.objects.including_trashed() if resource == "page" else type(row).objects.all()
                    assert rows.with_actor(actor).with_action(permission).filter(pk=row.pk).exists() is allowed


def test_restore_never_regrants_access_revoked_meanwhile(vault: Any) -> None:
    """Restoring brings a page back under today's permissions only."""

    assert _run(TRASH, {"id": vault.folder.sqid, "reason": "", "confirm": True}, vault.owner_user)["ok"] is True
    with actor_context(vault.owner_user):
        vault.revoke_record_access("viewer", vault.reader)
    assert _run(RESTORE, {"id": vault.folder.sqid}, vault.owner_user)["ok"] is True
    assert _visible(vault.reader) == []
    assert _visible(vault.editor) == ["Notes", "Plan", "Projects"]


def test_trashed_title_is_free_until_restore(vault: Any) -> None:
    """A trashed page reserves no title; restoring refuses one taken meanwhile."""

    assert _run(TRASH, {"id": vault.folder.sqid, "reason": "", "confirm": True}, vault.owner_user)["ok"] is True
    with actor_context(vault.editor):
        Page.objects.create_in(vault, title="Projects", kind=Page.PageKind.FOLDER)
    refused = _run(RESTORE, {"id": vault.folder.sqid}, vault.owner_user)
    assert refused["ok"] is False
    assert Page.objects.including_trashed().as_user(vault.owner_user).get(pk=vault.folder.pk).is_trashed


def test_folder_restore_brings_back_only_pages_trashed_with_it(vault: Any) -> None:
    """A page trashed on its own stays trashed; a child waits for its folder."""

    plan = Page.objects.as_user(vault.owner_user).get(title="Plan")
    with actor_context(vault.owner_user):
        Page.objects.create_in(vault, title="Archive", parent=plan, kind=Page.PageKind.FOLDER)
    assert _run(TRASH, {"id": plan.sqid, "reason": "first", "confirm": True}, vault.owner_user)["ok"] is True
    assert _run(TRASH, {"id": vault.folder.sqid, "reason": "later", "confirm": True}, vault.owner_user)["ok"] is True
    archive = Page.objects.including_trashed().as_user(vault.owner_user).get(title="Archive")
    assert (archive.is_trashed, archive.trash_reason) == (True, "first")
    assert _run(RESTORE, {"id": archive.sqid}, vault.owner_user)["ok"] is False

    assert _run(RESTORE, {"id": vault.folder.sqid}, vault.owner_user)["ok"] is True
    assert _visible(vault.reader) == ["Notes", "Projects"]
    assert _run(RESTORE, {"id": plan.sqid}, vault.owner_user)["ok"] is True
    assert _visible(vault.reader) == ["Archive", "Notes", "Plan", "Projects"]


def test_readers_keep_deep_pages_while_a_sibling_is_trashed(vault: Any) -> None:
    """Concealment adds no recursion: pages deeper than the permission depth stay readable."""

    parent = vault.folder
    with actor_context(vault.owner_user):
        for depth in range(12):
            parent = Page.objects.create_in(vault, title=f"Level {depth}", parent=parent, kind=Page.PageKind.FOLDER)
    notes = Page.objects.as_user(vault.owner_user).get(title="Notes")
    assert _run(TRASH, {"id": notes.sqid, "reason": "", "confirm": True}, vault.owner_user)["ok"] is True
    visible = _visible(vault.reader)
    assert "Level 11" in visible and "Notes" not in visible


def test_vault_clone_skips_a_trashed_subtree(vault: Any) -> None:
    """A manager's clone copies only pages outside the trash and below no trashed page."""

    assert _run(TRASH, {"id": vault.folder.sqid, "reason": "", "confirm": True}, vault.owner_user)["ok"] is True
    with actor_context(vault.owner_user):
        clone = Vault.objects.create_from(vault, name="Copy")
        titles = sorted(Page.objects.filter(vault=clone).values_list("title", flat=True))
    assert titles == ["Notes"]


def _visible(user: Any) -> list[str]:
    """Return the page titles ``user`` reads through the pages list, sorted."""

    rows = _query("query { pages(where: {is_trashed: {_eq: false}}) { title } }", {}, user)["pages"]
    return sorted(row["title"] for row in rows)


def _query(query: str, variables: dict[str, Any], user: Any) -> dict[str, Any]:
    """Execute against the knowledge schema composed with the shared record verbs."""

    return result_data(execute_schema(_schema(), query, variables, user=user))


def _run(mutation: str, variables: dict[str, Any], user: Any) -> dict[str, Any]:
    """Run one trash verb and return its action result."""

    data = _query(mutation, variables, user)
    return next(iter(data.values()))


def _schema() -> Any:
    return addon_schema(knowledge_schema.schemas, "public", records.schemas)
