"""Presence refs: the ``<app_label.ModelName>#<permission>`` refs the session's identity holds at type level."""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from rebac import (
    system_context,
    to_subject_ref,
)
from rebac.roles import grant

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.roles import subject_permitted
from angee.iam.testing import create_platform_admin, create_user

User = get_user_model()
iam_schema = importlib.import_module("angee.iam.schema")
PERMITTED = "query Permitted($refs: [String!]!) { current_user { username permitted(refs: $refs) } }"
ADMIN_REFS = ["iam.User#create", "iam.User#read__last_login", "iam.User#read"]


def _permitted(user: Any, refs: list[str]) -> Any:
    """Ask the public identity read which of ``refs`` ``user`` holds."""

    return execute_schema(addon_schema(iam_schema.schemas, "public"), PERMITTED, {"refs": refs}, user=user)


def _held(user: Any, refs: list[str]) -> list[str]:
    return result_data(_permitted(user, refs))["current_user"]["permitted"]


def test_a_role_holder_holds_its_refs_and_others_do_not(db: None) -> None:
    """The administrator role decides IAM's own arms, held directly or through a group."""

    direct = create_platform_admin("permitted-admin")
    through_group = create_user(username="permitted-group-admin", audience="member", password=None)
    with system_context(reason="test.permitted.group-admin"):
        group = iam_schema.Group.objects.create(name="Permitted administrators")
        group.add_member(str(to_subject_ref(through_group)))
        grant(actor=group, role="angee/role:admin")
    plain = create_user(username="permitted-plain", password=None)

    assert result_data(_permitted(direct, ADMIN_REFS))["current_user"] == {
        "username": "permitted-admin",
        "permitted": ADMIN_REFS,
    }
    assert _held(through_group, ADMIN_REFS) == ADMIN_REFS
    assert _held(plain, ADMIN_REFS) == []
    # Each ref is answered once, in the order first asked.
    assert _held(direct, ["iam.User#read", "iam.User#create", "iam.User#read"]) == ["iam.User#read", "iam.User#create"]


def test_anonymous_sessions_hold_no_ref(db: None) -> None:
    """Signed out there is no identity to hold a ref."""

    assert result_data(_permitted(AnonymousUser(), ADMIN_REFS)) == {"current_user": None}
    assert subject_permitted(None, ADMIN_REFS) == []


def test_an_unknown_model_or_permission_fails_loudly(db: None) -> None:
    """A mistyped ref is an error, never a silently missing entry."""

    admin = create_platform_admin("permitted-typo")
    for ref, problem in (
        ("iam.Nobody#read", 'Unknown model in "iam.Nobody#read"'),
        ("User#read", 'Unknown model in "User#read"'),
        ("iam.User#raed", 'Unknown permission in "iam.User#raed"'),
        ("iam.User", 'Unknown permission in "iam.User"'),
    ):
        result = _permitted(admin, ["iam.User#create", ref])
        assert result.errors is not None
        assert problem in result.errors[0].message
        # Validation does not depend on who asks.
        with pytest.raises(ValueError, match="Unknown"):
            subject_permitted(None, [ref])


def test_a_row_dependent_permission_is_false_at_type_level(db: None) -> None:
    reader = create_user("permitted-reader")
    person = create_user("permitted-person")
    assert reader.with_actor(reader).has_access("read")
    assert not person.with_actor(reader).has_access("read")
    assert _held(reader, ["iam.User#read"]) == []
    admin = create_platform_admin("permitted-all")
    assert _held(admin, ["iam.User#read"]) == ["iam.User#read"]
