"""Strawberry permission classes other addons put on their GraphQL fields."""

from __future__ import annotations

from typing import Any

import strawberry
from strawberry.permission import BasePermission
from strawberry_django.auth.utils import get_current_user


def is_platform_admin(user: Any) -> bool:
    """Apply IAM's platform role policy to the supplied session user."""
    return user.is_authenticated and user.is_admin


class PlatformAdminPermission(BasePermission):
    message = "Platform admin permission required."
    error_extensions = {"code": "PERMISSION_DENIED", "kind": "denial"}

    def has_permission(self, source: Any, info: strawberry.Info, **kwargs: Any) -> bool:
        return is_platform_admin(get_current_user(info))


ADMIN_PERMISSION_CLASSES: list[type[BasePermission]] = [PlatformAdminPermission]
