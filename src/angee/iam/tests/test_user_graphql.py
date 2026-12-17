"""Spec: openspec iam-graphql and iam-users (bricks iam-06-user-graphql, iam-10a-create-edit-people)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import roles, system_context

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

LIST = "{ users(order_by: [{first_name: asc}]) { first_name } }"
GET = """query($id: String!) {
  users_by_pk(id: $id) { id first_name last_name username email display_name assignment_subject }
}"""
FIND = '{ users(where: {first_name: {_ilike: "%an%"}}) { first_name } }'
CREATE = "mutation($new: users_insert_input!) { insert_users_one(object: $new) { id } }"
EDIT = """mutation($id: String!, $set: users_set_input!, $rev: Int) {
  update_users_by_pk(pk_columns: {id: $id}, _set: $set, expected_revision: $rev) { username audience }
}"""


@pytest.fixture
def console() -> Any:
    return addon_schema(iam_schema.schemas, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        ana = User.objects.create_user("ana", "ana@example.com", first_name="Ana", last_name="Rahman")
        root = User.objects.create_user("root", first_name="Root", audience="member")
        User.objects.create_user("bob", first_name="Bob")
        roles.grant(actor=root, role="angee/role:admin")
    return {"ana": ana, "root": root}


def run(schema: Any, query: str, user: Any, **variables: Any) -> Any:
    return execute_schema(schema, query, variables, user=user)


def fresh(username: str) -> Any:
    with system_context(reason="test check"):
        return User.objects.get(username=username)


def names(console: Any, query: str, user: Any) -> list[str]:
    return [row["first_name"] for row in result_data(run(console, query, user))["users"]]


def test_admin_lists_and_opens_users(console: Any, people: dict[str, Any]) -> None:
    ana, root = people["ana"], people["root"]

    opened = result_data(run(console, GET, root, id=ana.sqid))["users_by_pk"]

    assert names(console, LIST, root) == ["Ana", "Bob", "Root"]
    assert opened == {
        "id": ana.sqid,
        "first_name": "Ana",
        "last_name": "Rahman",
        "username": "ana",
        "email": "ana@example.com",
        "display_name": "Ana Rahman",
        "assignment_subject": f"auth/user:{ana.sqid}",
    }


def test_a_user_lists_only_themselves(console: Any, people: dict[str, Any]) -> None:
    assert names(console, LIST, people["ana"]) == ["Ana"]


def test_filter_by_first_name(console: Any, people: dict[str, Any]) -> None:
    assert names(console, FIND, people["root"]) == ["Ana"]


def test_admin_creates_and_edits_a_person(console: Any, people: dict[str, Any]) -> None:
    root = people["root"]

    made = result_data(run(console, CREATE, root, new={"username": "cat", "email": "cat@example.com"}))
    cat = fresh("cat")
    edited = run(console, EDIT, root, id=cat.sqid, set={"username": "cathy", "audience": "MEMBER"}, rev=cat.revision)
    stale = run(console, EDIT, root, id=cat.sqid, set={"username": "late"}, rev=cat.revision)

    assert made["insert_users_one"] == {"id": cat.sqid}
    assert (cat.audience, cat.is_person, cat.has_usable_password()) == ("guest", True, False)
    assert result_data(edited)["update_users_by_pk"] == {"username": "cathy", "audience": "MEMBER"}
    assert [e.extensions["code"] for e in stale.errors] == ["STALE_REVISION"]


def test_a_non_admin_creates_and_edits_nobody(console: Any, people: dict[str, Any]) -> None:
    ana = people["ana"]

    made = run(console, CREATE, ana, new={"username": "cat"})
    edited = run(console, EDIT, ana, id=ana.sqid, set={"username": "queen"}, rev=ana.revision)

    assert [e.extensions["code"] for r in (made, edited) for e in r.errors] == ["PERMISSION_DENIED"] * 2


def test_two_people_cannot_share_an_email(console: Any, people: dict[str, Any]) -> None:
    result = run(console, CREATE, people["root"], new={"username": "ana2", "email": "ANA@example.com"})

    assert [e.message for e in result.errors] == ["An account with this email already exists."]


def test_the_forms_accept_only_their_own_fields(console: Any) -> None:
    inputs = {name: set(console._schema.get_type(name).fields) for name in ("users_insert_input", "users_set_input")}

    assert inputs == {
        "users_insert_input": {"username", "email", "first_name", "last_name", "audience"},
        "users_set_input": {"username", "email", "is_staff", "audience"},
    }
    assert "delete_users" not in console.as_str()
