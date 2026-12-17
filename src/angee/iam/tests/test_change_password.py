"""Spec: openspec iam-sign-in (brick iam-09b-change-password)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user, login
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from rebac import actor_context, system_context

from angee.graphql.testing.documents import execute_schema, graphql_request, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

CHANGE = """mutation($current: String!, $new: String!) {
  change_password(current_password: $current, new_password: $new) { ok validation_errors }
}"""
OLD = "maple-Orbit-29-kettle"
NEW = "copper-Lantern-84-river"


@pytest.fixture
def public() -> Any:
    return addon_schema(iam_schema.schemas, "public")


@pytest.fixture
def ana() -> Any:
    with system_context(reason="test setup"):
        return User.objects.create_user("ana", password=OLD)


def browser(user: Any) -> Any:
    """A browser in which `user` is signed in."""
    request = graphql_request(user, session=True)
    with system_context(reason="test sign-in"):
        login(request, user, backend="angee.iam.backends.ModelBackend")
    return request


def change(public: Any, request: Any, current: str, new: str) -> dict[str, Any]:
    result = execute_schema(public, CHANGE, {"current": current, "new": new}, request=request)
    return result_data(result)["change_password"]


def fresh(user: Any) -> Any:
    with system_context(reason="test check"):
        return User.objects.get(pk=user.pk)


def test_changing_it_keeps_this_browser_and_signs_out_the_others(public: Any, ana: Any) -> None:
    laptop, phone = browser(ana), browser(ana)

    done = change(public, laptop, OLD, NEW)

    assert done["ok"]
    assert fresh(ana).check_password(NEW)
    assert get_user(laptop) == ana
    assert not get_user(phone).is_authenticated


@pytest.mark.parametrize(
    ("current", "new", "field"), [("wrong", NEW, "currentPassword"), (OLD, "short", "newPassword")]
)
def test_a_refusal_names_its_field_and_changes_nothing(
    public: Any, ana: Any, current: str, new: str, field: str
) -> None:
    done = change(public, browser(ana), current, new)

    assert not done["ok"]
    assert list(done["validation_errors"]) == [field]
    assert fresh(ana).check_password(OLD)


def test_wrong_current_passwords_lock_like_wrong_sign_ins(public: Any, ana: Any) -> None:
    request = browser(ana)
    for _ in range(5):
        change(public, request, "wrong", NEW)

    assert not change(public, request, OLD, NEW)["ok"]
    assert fresh(ana).check_password(OLD)


def test_nobody_changes_someone_elses(public: Any, ana: Any) -> None:
    with system_context(reason="test setup"):
        bob = User.objects.create_user("bob", password=OLD)

    signed_out = execute_schema(
        public, CHANGE, {"current": OLD, "new": NEW}, request=graphql_request(AnonymousUser(), session=True)
    )
    with actor_context(bob), pytest.raises(PermissionDenied):
        fresh(ana).change_password(NEW)

    assert [e.extensions["code"] for e in signed_out.errors] == ["PERMISSION_DENIED"]
    assert fresh(ana).check_password(OLD)
