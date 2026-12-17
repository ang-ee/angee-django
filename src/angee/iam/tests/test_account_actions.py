"""Spec: openspec iam-account-actions (brick iam-08-account-actions)."""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from django.apps import apps
from rebac import roles, system_context

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

SET_ACTIVE = """mutation($id: ID!, $active: Boolean!, $rev: Int!) {
  set_user_active(id: $id, active: $active, expected_revision: $rev) { ok code }
}"""
RENAME = """mutation($id: ID!, $first: String!, $last: String!, $rev: Int!) {
  rename_user(id: $id, first_name: $first, last_name: $last, expected_revision: $rev) { ok validation_errors }
}"""
ACTIONS = "{ users(order_by: [{first_name: asc}]) { first_name account_actions } }"


@pytest.fixture
def console() -> Any:
    return addon_schema(iam_schema.schemas, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        root = User.objects.create_user("root", first_name="Root", audience="member")
        other_admin = User.objects.create_user("boss", first_name="Boss", audience="member")
        ana = User.objects.create_user("ana", first_name="Ana")
        User.objects.create_user("bot", first_name="Bot", kind="service")
        User.objects.create_user("sam", first_name="Sam", is_staff=True)
        roles.grant(actor=root, role="angee/role:admin")
        roles.grant(actor=other_admin, role="angee/role:admin")
    return {"root": root, "ana": ana}


def run(console: Any, query: str, user: Any, **variables: Any) -> dict[str, Any]:
    data = result_data(execute_schema(console, query, variables, user=user))
    return next(iter(data.values()))


def fresh(user: Any) -> Any:
    with system_context(reason="test check"):
        return User.objects.get(pk=user.pk)


def test_admin_deactivates_and_reactivates_a_person(console: Any, people: dict[str, Any]) -> None:
    root, ana = people["root"], people["ana"]

    off = run(console, SET_ACTIVE, root, id=ana.sqid, active=False, rev=ana.revision)
    after_off = fresh(ana)
    on = run(console, SET_ACTIVE, root, id=ana.sqid, active=True, rev=after_off.revision)

    assert off["ok"] and on["ok"]
    assert after_off.is_active is False
    assert fresh(ana).is_active is True


def test_a_stale_revision_is_refused(console: Any, people: dict[str, Any]) -> None:
    root, ana = people["root"], people["ana"]
    run(console, SET_ACTIVE, root, id=ana.sqid, active=False, rev=ana.revision)

    stale = execute_schema(console, SET_ACTIVE, {"id": ana.sqid, "active": True, "rev": ana.revision}, user=root)

    assert [e.extensions["code"] for e in stale.errors] == ["STALE_REVISION"]
    assert fresh(ana).is_active is False


def test_admin_renames_and_blank_names_are_refused(console: Any, people: dict[str, Any]) -> None:
    root, ana = people["root"], people["ana"]

    blank = run(console, RENAME, root, id=ana.sqid, first="  ", last="", rev=ana.revision)
    renamed = run(console, RENAME, root, id=ana.sqid, first=" Ana  ", last="Rahman", rev=ana.revision)

    assert blank == {"ok": False, "validation_errors": {"firstName": ["Enter a first or last name."]}}
    assert renamed["ok"]
    assert (fresh(ana).first_name, fresh(ana).last_name) == ("Ana", "Rahman")


def test_a_non_admin_is_refused(console: Any, people: dict[str, Any]) -> None:
    ana = people["ana"]
    with system_context(reason="test setup"):
        bob = User.objects.create_user("bob", first_name="Bob")

    hidden = run(console, SET_ACTIVE, ana, id=bob.sqid, active=False, rev=bob.revision)
    own = execute_schema(console, SET_ACTIVE, {"id": ana.sqid, "active": False, "rev": ana.revision}, user=ana)

    assert hidden == {"ok": False, "code": "not_found"}  # she cannot read Bob
    assert [e.extensions["code"] for e in own.errors] == ["PERMISSION_DENIED"]  # she reads herself, lacks set_active
    assert fresh(bob).is_active is True
    assert fresh(ana).is_active is True


def test_account_actions_skip_protected_and_service_accounts(console: Any, people: dict[str, Any]) -> None:
    rows = result_data(execute_schema(console, ACTIONS, {}, user=people["root"]))["users"]

    offered = {row["first_name"]: row["account_actions"] for row in rows}
    assert offered == {
        "Ana": ["set_active", "rename", "issue_password", "set_password"],  # no password yet, so no reset
        "Boss": [],  # another admin: protected
        "Bot": [],  # service account
        "Root": [],  # own account
        "Sam": [],  # staff
    }


def test_an_addon_can_add_an_action(people: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    own_actions = User.account_actions()
    with monkeypatch.context() as patch:
        patch.setattr(User, "account_actions", classmethod(lambda cls: (*own_actions, "manage")))
        console = addon_schema(importlib.reload(iam_schema).schemas, "console")
        rows = result_data(execute_schema(console, ACTIONS, {}, user=people["root"]))["users"]
    importlib.reload(iam_schema)

    offered = {row["first_name"]: row["account_actions"] for row in rows}
    assert offered["Ana"] == ["set_active", "rename", "issue_password", "set_password", "manage"]
    assert offered["Boss"] == []  # still protected
