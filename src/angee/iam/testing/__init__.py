"""Test helpers for the identity addon's users, for any test host that installs iam.

Production settings and serving code must not depend on this test support.
"""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from rebac import system_context
from rebac.roles import grant as grant_role


def create_user(username: str, *args: Any, **fields: Any) -> Any:
    """Create one plain test user whose password is its username."""

    fields.setdefault("audience", "member")
    if len(args) < 2:
        fields.setdefault("password", username)
    with system_context(reason="tests.member_account"):
        return get_user_model().objects.create_user(username, *args, **fields)


def create_platform_admin(username: str, **fields: Any) -> Any:
    """Create a regular user with an explicit platform-admin membership grant."""

    fields.setdefault("audience", "member")
    fields.setdefault("email", f"{username}@example.com")
    fields.setdefault("password", "admin")
    with system_context(reason="test.platform_admin"):
        user = get_user_model().objects.create_user(username=username, **fields)
        grant_role(actor=user, role="angee/role:admin")
    return user


@pytest.fixture
def stable_user_factory(request: pytest.FixtureRequest) -> Callable[..., Any]:
    """Create users whose keys and addresses depend on the test ID and their role."""
    prefix = sha256(request.node.nodeid.encode()).hexdigest()[:12]

    def create(role: str, **fields: Any) -> Any:
        fields.setdefault("audience", "member")
        with system_context(reason="test role account"):
            return get_user_model().objects.create_user(
                username=f"test-{prefix}-{role}",
                email=f"test-{prefix}-{role}@example.test",
                **fields,
            )

    return create
