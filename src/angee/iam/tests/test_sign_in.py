"""Spec: openspec iam-sign-in (brick iam-09a-sign-in)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user
from django.contrib.auth.models import AnonymousUser
from rebac import system_context

from angee.graphql.testing.documents import execute_schema, graphql_request, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

LOGIN = """mutation($name: String!, $pw: String!) {
  login(username: $name, password: $pw) { ok user { username } }
}"""
PASSWORD = "maple-Orbit-29-kettle"
REFUSED = {"ok": False, "user": None}


@pytest.fixture
def public() -> Any:
    return addon_schema(iam_schema.schemas, "public")


@pytest.fixture(autouse=True)
def people() -> None:
    with system_context(reason="test setup"):
        User.objects.create_user("ana", password=PASSWORD)
        User.objects.create_user("bob", password=PASSWORD)
        User.objects.create_user("cat", password=PASSWORD, is_active=False)
        User.objects.create_user("bot", password=PASSWORD, kind="service")


def visitor() -> Any:
    """A new request from the same IP address, with nobody signed in."""
    return graphql_request(AnonymousUser(), session=True)


def sign_in(public: Any, username: str, password: str, request: Any = None) -> dict[str, Any]:
    result = execute_schema(public, LOGIN, {"name": username, "pw": password}, request=request or visitor())
    return result_data(result)["login"]


def test_a_person_signs_in_stays_signed_in_and_signs_out(public: Any) -> None:
    request = visitor()

    signed_in = sign_in(public, "ana", PASSWORD, request)
    next_request_user = get_user(request)
    execute_schema(public, "mutation { logout }", request=request)

    assert signed_in == {"ok": True, "user": {"username": "ana"}}
    assert next_request_user.username == "ana"
    assert next_request_user.last_login is not None
    assert not get_user(request).is_authenticated


@pytest.mark.parametrize(("username", "password"), [("ana", "wrong"), ("cat", PASSWORD), ("bot", PASSWORD)])
def test_wrong_passwords_inactive_people_and_bots_are_refused(public: Any, username: str, password: str) -> None:
    assert sign_in(public, username, password) == REFUSED


def test_deactivating_someone_ends_their_session(public: Any) -> None:
    request = visitor()
    sign_in(public, "ana", PASSWORD, request)

    with system_context(reason="test"):
        User.objects.filter(username="ana").update(is_active=False)

    assert not get_user(request).is_authenticated


def test_five_wrong_tries_lock_that_person_only(public: Any) -> None:
    for _ in range(5):
        sign_in(public, "ana", "wrong")

    assert sign_in(public, "ana", PASSWORD) == REFUSED
    assert sign_in(public, "bob", PASSWORD)["ok"]  # same IP address


def test_many_guesses_in_one_request_still_lock(public: Any) -> None:
    guesses = " ".join(f'g{n}: login(username: "ana", password: "wrong") {{ ok }}' for n in range(5))
    right = f'last: login(username: "ana", password: "{PASSWORD}") {{ ok }}'

    result = result_data(execute_schema(public, f"mutation {{ {guesses} {right} }}", request=visitor()))

    assert result["last"] == {"ok": False}
