"""Spec: openspec iam-view-as (brick iam-09c-view-as). Requests go through the real GraphQL endpoint."""

from __future__ import annotations

import json
from typing import Any

import pytest
from django.apps import apps
from django.test import RequestFactory
from rebac import actor_context, roles, system_context

from angee.graphql.testing.documents import execute_view
from angee.graphql.views import graphql_endpoint

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

WHO = "{ current_user { username has_usable_password } real_user { username } viewable_people { display_name } }"


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        found = {
            "root": User.objects.create_user("root", password="secret", audience="member"),
            "boss": User.objects.create_user("boss", audience="member"),
            "ana": User.objects.create_user("ana", password="secret"),
            "bob": User.objects.create_user("bob"),
            "cat": User.objects.create_user("cat", is_active=False),
            "bot": User.objects.create_user("bot", kind="service"),
        }
        roles.grant(actor=found["root"], role="angee/role:admin")
        roles.grant(actor=found["boss"], role="angee/role:admin")
    return found


def ask(user: Any, query: str, view_as: str | None = None) -> tuple[int, dict[str, Any]]:
    headers = {"X-Angee-View-As": view_as} if view_as else {}
    request = RequestFactory().post(
        "/graphql/console/", data={"query": query}, content_type="application/json", headers=headers
    )
    request.user = user
    response = execute_view(request, graphql_endpoint, "console")
    return response.status_code, json.loads(response.content)


def test_an_admin_sees_the_app_as_someone_else(people: dict[str, Any]) -> None:
    root, ana = people["root"], people["ana"]
    pickable = [{"display_name": "ana"}, {"display_name": "bob"}]  # no admins, no inactive people, no bots

    _, normal = ask(root, WHO)
    _, preview = ask(root, WHO, view_as=ana.sqid)

    assert normal["data"] == {
        "current_user": {"username": "root", "has_usable_password": True},
        "real_user": None,
        "viewable_people": pickable,
    }
    assert preview["data"] == {
        "current_user": {"username": "ana", "has_usable_password": None},
        "real_user": {"username": "root"},
        "viewable_people": pickable,
    }


def test_a_preview_has_only_that_persons_rights_and_changes_nothing(people: dict[str, Any]) -> None:
    root, ana, bob = people["root"], people["ana"], people["bob"]
    rename = (
        f'mutation {{ rename_user(id: "{bob.sqid}", first_name: "X", last_name: "", expected_revision: 1) {{ ok }} }}'
    )

    _, seen = ask(root, "{ users { username account_actions } }", view_as=ana.sqid)
    _, refused = ask(root, rename, view_as=ana.sqid)

    assert seen["data"]["users"] == [{"username": "ana", "account_actions": []}]
    assert [e["extensions"]["code"] for e in refused["errors"]] == ["VIEW_AS_READ_ONLY"]


@pytest.mark.parametrize(
    ("viewer", "target"), [("ana", "bob"), ("root", "boss"), ("root", "root"), ("root", "cat"), ("root", "bot")]
)
def test_nobody_else_can_be_viewed_as(people: dict[str, Any], viewer: str, target: str) -> None:
    status, _ = ask(people[viewer], WHO, view_as=people[target].sqid)

    assert status == 403


def test_the_previewed_person_does_not_carry_the_admins_rights(people: dict[str, Any]) -> None:
    person = User.objects.admit_view_as(people["root"], people["ana"].sqid)

    with actor_context(people["ana"]):
        assert not person.has_access("set_active")


def test_an_unknown_id_is_refused_the_same_way(people: dict[str, Any]) -> None:
    assert ask(people["root"], WHO, view_as="not-an-id")[0] == 403
