"""Spec: openspec iam-graphql (brick iam-11a-current-user)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from rebac import roles, system_context

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

# The app shell's identity read, as packages/app/src/providers/documents.public.ts sends it.
IDENTITY = """query AngeeCurrentUser($refs: [String!]!) {
  current_user {
    id username firstName: first_name lastName: last_name email
    isStaff: is_staff isActive: is_active hasUsablePassword: has_usable_password preferences roleRefs: role_refs
    permitted(refs: $refs)
  }
}"""
SAVE = "mutation($p: JSON!) { update_preferences(preferences: $p) { preferences } }"


@pytest.fixture
def public() -> Any:
    return addon_schema(iam_schema.schemas, "public")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        root = User.objects.create_user("root", "root@example.com", "secret", first_name="Root", audience="member")
        ana = User.objects.create_user("ana", "ana@example.com")
        roles.grant(actor=root, role="angee/role:admin")
    return {"root": root, "ana": ana}


def who(public: Any, user: Any, refs: list[str]) -> Any:
    return execute_schema(public, IDENTITY, {"refs": refs}, user=user)


def test_the_app_shell_reads_the_signed_in_person(public: Any, people: dict[str, Any]) -> None:
    root = people["root"]

    me = result_data(who(public, root, ["iam.User#create", "iam.Group#delete"]))["current_user"]

    assert me == {
        "id": root.sqid,
        "username": "root",
        "firstName": "Root",
        "lastName": "",
        "email": "root@example.com",
        "isStaff": False,
        "isActive": True,
        "hasUsablePassword": True,
        "preferences": {},
        "roleRefs": ["angee/role:admin"],
        "permitted": ["iam.User#create", "iam.Group#delete"],
    }


def test_permitted_is_only_what_the_person_holds_and_typos_fail(public: Any, people: dict[str, Any]) -> None:
    ana = people["ana"]

    held = result_data(who(public, ana, ["iam.User#create"]))["current_user"]["permitted"]
    typo = who(public, ana, ["iam.User#craete"])

    assert held == []
    assert "Unknown permission 'iam.User#craete'" in typo.errors[0].message


def test_preferences_are_saved_for_the_signed_in_person(public: Any, people: dict[str, Any]) -> None:
    ana = people["ana"]
    revision = ana.revision

    saved = result_data(execute_schema(public, SAVE, {"p": {"theme": "dark"}}, user=ana))
    not_an_object = execute_schema(public, SAVE, {"p": ["dark"]}, user=ana)
    signed_out = execute_schema(public, SAVE, {"p": {"theme": "x"}}, user=AnonymousUser())

    with system_context(reason="test check"):
        stored = User.objects.get(pk=ana.pk)
    assert saved["update_preferences"] == {"preferences": {"theme": "dark"}}
    assert (stored.preferences, stored.revision) == ({"theme": "dark"}, revision)
    assert not_an_object.errors and signed_out.errors
