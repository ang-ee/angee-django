"""Test helpers for the identity addon's users, for any test host that installs iam.

Production settings and serving code must not depend on this test support.
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from rebac import system_context
from rebac.roles import grant as grant_role


def create_user(username: str) -> Any:
    """Create one plain test user whose password is its username."""

    return get_user_model().objects.create_user(username=username, password=username)


def create_platform_admin(username: str, **fields: Any) -> Any:
    """Create a regular user with an explicit platform-admin membership grant."""

    fields.setdefault("email", f"{username}@example.com")
    fields.setdefault("password", "admin")
    with system_context(reason="test.platform_admin"):
        user = get_user_model().objects.create_user(username=username, **fields)
        grant_role(actor=user, role="angee/role:admin")
    return user
