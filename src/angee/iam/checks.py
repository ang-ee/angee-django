"""IAM's system checks."""

from __future__ import annotations

from functools import partial
from typing import Any

from django.contrib.auth import get_user_model
from django.core import checks

from angee.base.checks import check_sealed_permissions
from angee.base.rebac_schema import declared_rebac_definition

# Whoever holds view_as sees everything that person sees, so no addon may widen it.
check_view_as = partial(
    check_sealed_permissions,
    "iam",
    {"auth/user": ("view_as",)},
    "angee.iam.E001",
    "Remove view_as from the addon's zed file. To show a record to more people, widen that record's own read.",
)


def check_account_actions(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Every account action, an addon's included, is a zed permission on auth/user.

    Without it the action is silently refused to everyone.
    """
    user_model = get_user_model()
    definition = declared_rebac_definition(user_model)
    declared = {permission.name for permission in definition.permissions} if definition else set()
    return [
        checks.Error(
            f"Account action '{action}' has no permission on auth/user.",
            hint=f"Declare `permission {action} = ...` on auth/user in the addon's zed file.",
            obj=user_model,
            id="angee.iam.E005",
        )
        for action in user_model.account_actions()
        if action not in declared
    ]
