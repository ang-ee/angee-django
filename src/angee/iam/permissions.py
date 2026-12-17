"""Strawberry permission classes other addons put on their GraphQL fields."""

from __future__ import annotations

from typing import Any

import strawberry
from strawberry.permission import BasePermission
from strawberry_django.auth.utils import get_current_user


class PlatformAdminPermission(BasePermission):
    message = "Platform admin permission required."
    error_extensions = {"code": "PERMISSION_DENIED"}

    def has_permission(self, source: Any, info: strawberry.Info, **kwargs: Any) -> bool:
        user = get_current_user(info)
        return user.is_authenticated and user.is_admin


ADMIN_PERMISSION_CLASSES: list[type[BasePermission]] = [PlatformAdminPermission]
