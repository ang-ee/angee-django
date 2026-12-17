"""Spec: openspec iam-account-actions (bricks iam-08b-issue-reset-password, iam-08c-set-password)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import roles, system_context

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema
from angee.iam.checks import check_account_actions

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

ISSUE = "mutation($id: ID!) { issue_user_password(id: $id) { username password } }"
RESET = """mutation($id: ID!, $rev: Int!) {
  reset_user_password(id: $id, expected_revision: $rev) { username password }
}"""
SET = """mutation($id: ID!, $pw: String!, $rev: Int!) {
  set_user_password(id: $id, password: $pw, expected_revision: $rev) { ok validation_errors }
}"""
ACTIONS = "{ users { username account_actions } }"
STRONG = "maple-Orbit-29-kettle"


@pytest.fixture
def console() -> Any:
    return addon_schema(iam_schema.schemas, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    """Root and Boss are admins; Ana has no password, Bob has one, Cat and Dan are inactive."""
    with system_context(reason="test setup"):
        found = {
            "root": User.objects.create_user("root", audience="member"),
            "boss": User.objects.create_user("boss", audience="member"),
            "ana": User.objects.create_user("ana"),
            "bob": User.objects.create_user("bob", password="old-secret"),
            "cat": User.objects.create_user("cat", is_active=False),
            "dan": User.objects.create_user("dan", password="old-secret", is_active=False),
        }
        roles.grant(actor=found["root"], role="angee/role:admin")
        roles.grant(actor=found["boss"], role="angee/role:admin")
    return found


def fresh(user: Any) -> Any:
    with system_context(reason="test check"):
        return User.objects.get(pk=user.pk)


def refusal(console: Any, query: str, user: Any, **variables: Any) -> str:
    result = execute_schema(console, query, variables, user=user)
    assert result.errors and result.data is None
    return result.errors[0].message


def test_issue_gives_a_first_password_once(console: Any, people: dict[str, Any]) -> None:
    root, ana = people["root"], people["ana"]

    issued = result_data(execute_schema(console, ISSUE, {"id": ana.sqid}, user=root))["issue_user_password"]
    again = refusal(console, ISSUE, root, id=ana.sqid)

    assert issued["username"] == "ana"
    assert "already has a password" in again
    assert fresh(ana).check_password(issued["password"])


def test_reset_replaces_the_password(console: Any, people: dict[str, Any]) -> None:
    root, bob = people["root"], people["bob"]

    reset = execute_schema(console, RESET, {"id": bob.sqid, "rev": bob.revision}, user=root)
    issued = result_data(reset)["reset_user_password"]
    after_reset = fresh(bob)
    stale = execute_schema(console, RESET, {"id": bob.sqid, "rev": bob.revision}, user=root)

    assert after_reset.check_password(issued["password"])
    assert not after_reset.check_password("old-secret")
    assert [e.extensions["code"] for e in stale.errors] == ["STALE_REVISION"]
    assert fresh(bob).password == after_reset.password


def test_the_account_state_decides_which_action_is_open(console: Any, people: dict[str, Any]) -> None:
    root, ana, cat, dan = people["root"], people["ana"], people["cat"], people["dan"]

    rows = result_data(execute_schema(console, ACTIONS, {}, user=root))["users"]

    offered = {row["username"]: [a for a in row["account_actions"] if "password" in a] for row in rows}
    assert offered == {
        "root": [],  # own account
        "boss": [],  # another admin: protected
        "ana": ["issue_password", "set_password"],
        "bob": ["reset_password", "set_password"],
        "cat": [],  # inactive
        "dan": [],  # inactive
    }
    assert "no password to reset" in refusal(console, RESET, root, id=ana.sqid, rev=ana.revision)
    assert "Only active accounts" in refusal(console, ISSUE, root, id=cat.sqid)
    assert "Only active accounts" in refusal(console, RESET, root, id=dan.sqid, rev=dan.revision)


def test_only_admins_may_and_never_on_a_protected_account(console: Any, people: dict[str, Any]) -> None:
    ana, boss = people["ana"], people["boss"]

    own = execute_schema(console, ISSUE, {"id": ana.sqid}, user=ana)

    assert [e.extensions["code"] for e in own.errors] == ["PERMISSION_DENIED"]
    assert "unprotected" in refusal(console, ISSUE, people["root"], id=boss.sqid)
    assert not fresh(ana).has_usable_password()
    assert not fresh(boss).has_usable_password()


def test_an_admin_sets_a_typed_password(console: Any, people: dict[str, Any]) -> None:
    root, bob = people["root"], people["bob"]

    done = result_data(execute_schema(console, SET, {"id": bob.sqid, "pw": STRONG, "rev": bob.revision}, user=root))

    assert done["set_user_password"]["ok"]
    assert fresh(bob).check_password(STRONG)


def test_a_weak_password_is_refused(console: Any, people: dict[str, Any]) -> None:
    root, bob = people["root"], people["bob"]

    done = result_data(execute_schema(console, SET, {"id": bob.sqid, "pw": "a", "rev": bob.revision}, user=root))

    assert not done["set_user_password"]["ok"]
    assert "too short" in done["set_user_password"]["validation_errors"]["password"][0]
    assert fresh(bob).check_password("old-secret")


def test_a_typed_password_never_reaches_another_admin(console: Any, people: dict[str, Any]) -> None:
    root, boss = people["root"], people["boss"]

    done = result_data(execute_schema(console, SET, {"id": boss.sqid, "pw": STRONG, "rev": boss.revision}, user=root))

    assert not done["set_user_password"]["ok"]
    assert not fresh(boss).has_usable_password()


def test_system_code_needs_no_actor_but_keeps_the_protection(people: dict[str, Any]) -> None:
    ana, boss = people["ana"], people["boss"]

    with system_context(reason="test seed"):
        password = User.objects.get(pk=ana.pk).issue_password()
        with pytest.raises(ValidationError, match="unprotected"):
            User.objects.get(pk=boss.pk).issue_password()

    assert fresh(ana).check_password(password)


def test_an_action_without_a_zed_permission_fails_the_system_check(monkeypatch: pytest.MonkeyPatch) -> None:
    assert check_account_actions() == []

    monkeypatch.setattr(User, "account_actions", classmethod(lambda cls: ("rename", "renmae")))

    assert [(e.id, "renmae" in e.msg) for e in check_account_actions()] == [("angee.iam.E005", True)]
