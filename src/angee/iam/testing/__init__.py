"""Test helpers for any test host that installs iam. Production code must not import this."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from rebac import roles, system_context

from angee.iam.models import admin_role


def create_user(username: str, *args: Any, **fields: Any) -> Any:
    """A member whose password is its username, unless one is given."""
    fields.setdefault("audience", "member")
    if len(args) < 2:
        fields.setdefault("password", username)
    with system_context(reason="test user"):
        return get_user_model().objects.create_user(username, *args, **fields)


def create_platform_admin(username: str, **fields: Any) -> Any:
    fields.setdefault("audience", "member")
    fields.setdefault("email", f"{username}@example.com")
    fields.setdefault("password", "admin")
    with system_context(reason="test admin"):
        user = get_user_model().objects.create_user(username, **fields)
        roles.grant(actor=user, role=admin_role())
    return user


def fresh(user: Any) -> Any:
    """The user as stored now."""
    with system_context(reason="test check"):
        return get_user_model().objects.get(pk=user.pk)


def can(actor: Any, action: str, row: Any) -> bool:
    return row.with_actor(actor).has_access(action)


@pytest.fixture
def stable_user_factory(request: pytest.FixtureRequest) -> Callable[..., Any]:
    """Users whose names and emails come from the test id and a role word, so reruns match."""
    prefix = sha256(request.node.nodeid.encode()).hexdigest()[:12]

    def create(role: str, **fields: Any) -> Any:
        fields.setdefault("audience", "member")
        with system_context(reason="test user"):
            return get_user_model().objects.create_user(
                f"test-{prefix}-{role}", f"test-{prefix}-{role}@example.test", **fields
            )

    return create
