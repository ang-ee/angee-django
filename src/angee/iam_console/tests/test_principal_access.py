"""Spec: openspec iam-console (part C2, a person's or group's access)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import roles, system_context

from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema
from angee.iam.testing import create_platform_admin, create_user
from angee.iam_console import schema as console_schema

Group = apps.get_model("iam", "Group")

pytestmark = pytest.mark.django_db

ACCESS = """query($s: String!) { iam_principal_access(subject: $s) {
  subject roles { role source_label direct } permissions { resource_type permission } } }"""


@pytest.fixture
def console() -> Any:
    return addon_schema({**iam_schema.schemas, **console_schema.schemas}, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        admins = Group.objects.create(name="Admins")
        ana = create_user("ana")
        admins.members.add(ana)
        roles.grant(actor=admins, role="angee/role:admin")
        return {"root": create_platform_admin("root"), "ana": ana, "bob": create_user("bob"), "admins": admins}


def access(console: Any, people: dict[str, Any], subject: str, *, user: str = "root") -> Any:
    return execute_schema(console, ACCESS, {"s": subject}, user=people[user])


def test_a_role_held_through_a_group_shows_where_it_comes_from(console: Any, people: dict[str, Any]) -> None:
    found = access(console, people, f"auth/user:{people['ana'].public_id}").data["iam_principal_access"]

    assert found["roles"] == [{"role": "angee/role:admin", "source_label": "Admins", "direct": False}]
    assert {"resource_type": "auth/group", "permission": "create"} in found["permissions"]


def test_a_person_without_roles_may_not_create_groups(console: Any, people: dict[str, Any]) -> None:
    found = access(console, people, f"auth/user:{people['bob'].public_id}").data["iam_principal_access"]

    assert found["roles"] == []
    assert {"resource_type": "auth/group", "permission": "create"} not in found["permissions"]


def test_a_group_shows_its_own_roles(console: Any, people: dict[str, Any]) -> None:
    found = access(console, people, f"auth/group:{people['admins'].public_id}#member").data["iam_principal_access"]

    assert found["roles"] == [{"role": "angee/role:admin", "source_label": "", "direct": True}]


def test_admins_through_a_group_may_look_and_members_may_not(console: Any, people: dict[str, Any]) -> None:
    allowed = access(console, people, f"auth/user:{people['bob'].public_id}", user="ana")
    denied = access(console, people, f"auth/user:{people['ana'].public_id}", user="bob")

    assert allowed.errors is None
    assert denied.errors[0].extensions["code"] == "PERMISSION_DENIED"
