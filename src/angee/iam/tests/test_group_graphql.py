"""Spec: openspec iam-graphql (brick iam-04-group-graphql)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import roles, system_context

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema

Group = apps.get_model("iam", "Group")
User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

LIST = "{ groups(order_by: [{name: asc}]) { id name } }"
GET = "query($id: String!) { groups_by_pk(id: $id) { id name } }"
CREATE = 'mutation { insert_groups_one(object: {name: "Sales"}) { id name } }'
MEMBERS = "query($id: String!) { groups_by_pk(id: $id) { assignment_subject members { label subject } } }"
ADD = "mutation($id: ID!, $s: String!) { add_group_member(group_id: $id, subject: $s) }"
REMOVE = "mutation($id: ID!, $s: String!) { remove_group_member(group_id: $id, subject: $s) }"
RENAME = 'mutation($id: String!) { update_groups_by_pk(pk_columns: {id: $id}, _set: {name: "Money"}) { name } }'


@pytest.fixture
def console() -> Any:
    return addon_schema(iam_schema.schemas, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        ana = User.objects.create_user("ana")
        bob = User.objects.create_user("bob")
        root = User.objects.create_user("root", audience="member")
        finance = Group.objects.create(name="Finance")
        Group.objects.create(name="Legal")
        finance.members.add(ana)
        roles.grant(actor=root, role="angee/role:admin")
    return {"ana": ana, "bob": bob, "root": root, "finance": finance}


def run(schema: Any, query: str, user: Any, **variables: Any) -> Any:
    return execute_schema(schema, query, variables, user=user)


def denied(result: Any) -> bool:
    return [e.extensions["code"] for e in result.errors or []] == ["PERMISSION_DENIED"]


def test_admin_creates_lists_opens_and_renames_groups(console: Any, people: dict[str, Any]) -> None:
    root, finance = people["root"], people["finance"]

    created = result_data(run(console, CREATE, root))["insert_groups_one"]
    listed = result_data(run(console, LIST, root))["groups"]
    opened = result_data(run(console, GET, root, id=finance.sqid))["groups_by_pk"]
    renamed = result_data(run(console, RENAME, root, id=finance.sqid))["update_groups_by_pk"]

    assert created["name"] == "Sales"
    assert created["id"].startswith("igr_")
    assert [g["name"] for g in listed] == ["Finance", "Legal", "Sales"]
    assert opened == {"id": finance.sqid, "name": "Finance"}
    assert renamed == {"name": "Money"}


def test_member_lists_only_their_groups(console: Any, people: dict[str, Any]) -> None:
    listed = result_data(run(console, LIST, people["ana"]))["groups"]

    assert [g["name"] for g in listed] == ["Finance"]


def test_member_cannot_create_or_rename(console: Any, people: dict[str, Any]) -> None:
    ana, finance = people["ana"], people["finance"]

    assert denied(run(console, CREATE, ana))
    assert denied(run(console, RENAME, ana, id=finance.sqid))
    with system_context(reason="test check"):
        assert Group.objects.filter(name="Sales").count() == 0
        finance.refresh_from_db()
    assert finance.name == "Finance"


def test_current_user_is_the_signed_in_user_or_null(people: dict[str, Any]) -> None:
    public = addon_schema(iam_schema.schemas, "public")
    query = "{ current_user { username } }"

    assert result_data(run(public, query, people["ana"]))["current_user"] == {"username": "ana"}
    assert result_data(run(public, query, None))["current_user"] is None


def members(console: Any, user: Any, group: Any) -> list[str]:
    found = result_data(run(console, MEMBERS, user, id=group.sqid))["groups_by_pk"]
    return [m["label"] for m in found["members"]]


def test_admin_adds_and_removes_a_member(console: Any, people: dict[str, Any]) -> None:
    root, bob, finance = people["root"], people["bob"], people["finance"]
    bob_subject = f"auth/user:{bob.sqid}"

    result_data(run(console, ADD, root, id=finance.sqid, s=bob_subject))
    after_add = members(console, root, finance)
    result_data(run(console, REMOVE, root, id=finance.sqid, s=bob_subject))

    assert after_add == ["ana", "bob"]
    assert members(console, root, finance) == ["ana"]


def test_member_sees_members_but_cannot_change_them(console: Any, people: dict[str, Any]) -> None:
    ana, bob, finance = people["ana"], people["bob"], people["finance"]

    found = result_data(run(console, MEMBERS, ana, id=finance.sqid))["groups_by_pk"]
    refused = run(console, ADD, ana, id=finance.sqid, s=f"auth/user:{bob.sqid}")

    assert found["assignment_subject"] == f"auth/group:{finance.sqid}#member"
    assert found["members"] == [{"label": "ana", "subject": f"auth/user:{ana.sqid}"}]
    assert denied(refused)
    assert members(console, people["root"], finance) == ["ana"]
