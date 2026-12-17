"""Spec: openspec iam-console (part C1, roles and grants)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import system_context

from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema
from angee.iam.testing import create_platform_admin, create_user
from angee.iam_console import schema as console_schema

User = apps.get_model("iam", "User")
Group = apps.get_model("iam", "Group")

pytestmark = pytest.mark.django_db

ADMIN = "angee/role:admin"
ROLES = "{ iam_roles(order_by: [{role_id: asc}]) { id declared grantable } }"
GRANTS = "{ iam_grants { subject subject_label role } }"
GRANT = "mutation($s: String!, $r: String!) { grant_role(subject: $s, role: $r) }"
REVOKE = "mutation($s: String!, $r: String!) { revoke_role(subject: $s, role: $r) }"


@pytest.fixture
def console() -> Any:
    return addon_schema({**iam_schema.schemas, **console_schema.schemas}, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        finance = Group.objects.create(name="Finance")
        return {
            "root": create_platform_admin("root", first_name="Root"),
            "ana": create_user("ana", first_name="Ana"),
            "gus": create_user("gus", audience="guest"),
            "finance": finance,
        }


def user_ref(user: Any) -> str:
    return f"auth/user:{user.public_id}"


def run(schema: Any, query: str, user: Any, **variables: Any) -> Any:
    return execute_schema(schema, query, variables, user=user)


def test_admins_see_roles_and_grants_and_members_see_nothing(console: Any, people: dict[str, Any]) -> None:
    root, ana = people["root"], people["ana"]

    roles = run(console, ROLES, root).data["iam_roles"]
    grants = run(console, GRANTS, root).data["iam_grants"]
    as_member = run(console, ROLES, ana).data["iam_roles"]

    assert {"id": ADMIN, "declared": True, "grantable": True} in roles
    assert {"subject": user_ref(root), "subject_label": "Root", "role": ADMIN} in grants
    assert as_member == []


def test_an_admin_grants_and_revokes_a_role(console: Any, people: dict[str, Any]) -> None:
    root, ana, finance = people["root"], people["ana"], people["finance"]
    group = f"auth/group:{finance.public_id}#member"

    granted = [run(console, GRANT, root, s=subject, r=ADMIN).data for subject in (user_ref(ana), group)]
    assert granted == [{"grant_role": True}] * 2
    assert ana.is_admin

    revoked = run(console, REVOKE, root, s=user_ref(ana), r=ADMIN).data
    assert revoked == {"revoke_role": True}
    assert {grant["subject"] for grant in run(console, GRANTS, root).data["iam_grants"]} == {user_ref(root), group}


@pytest.mark.parametrize(
    ("subject", "role", "field"),
    [
        ("gus", ADMIN, "subject"),
        ("nobody", ADMIN, "subject"),
        ("ana", "angee/role:missing", "role"),
        ("ana", "iam/protected:main", "role"),
    ],
)
def test_bad_grants_are_refused(console: Any, people: dict[str, Any], subject: str, role: str, field: str) -> None:
    target = user_ref(people[subject]) if subject in people else "auth/user:usr_doesnotexist"

    result = run(console, GRANT, people["root"], s=target, r=role)

    assert result.errors and field in str(result.errors[0].extensions)


def test_members_cannot_grant(console: Any, people: dict[str, Any]) -> None:
    result = run(console, GRANT, people["ana"], s=user_ref(people["ana"]), r=ADMIN)

    assert result.errors[0].extensions["code"] == "PERMISSION_DENIED"
    assert not people["ana"].is_admin
