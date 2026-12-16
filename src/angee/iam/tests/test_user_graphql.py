"""Spec: openspec iam-graphql, users (brick iam-06-user-graphql)."""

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


@pytest.fixture
def console() -> Any:
    return addon_schema(iam_schema.schemas, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        ana = User.objects.create_user("ana", "ana@example.com", first_name="Ana", last_name="Rahman")
        root = User.objects.create_user("root", first_name="Root")
        User.objects.create_user("bob", first_name="Bob")
        roles.grant(actor=root, role="angee/role:admin")
    return {"ana": ana, "root": root}


def run(schema: Any, query: str, user: Any, **variables: Any) -> Any:
    return execute_schema(schema, query, variables, user=user)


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


def test_users_have_no_write_roots(console: Any) -> None:
    mutations = console.as_str()

    for root in ("insert_users", "update_users", "delete_users"):
        assert root not in mutations
