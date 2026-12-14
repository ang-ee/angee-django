"""IAM's start-up checks: its sealed account permissions and the open set of account actions."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from functools import partial

from django.apps import AppConfig
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import checks
from django.db import connections
from django.utils.module_loading import import_string

from angee.base.checks import check_sealed_permissions
from angee.base.permissions import declared_rebac_definition
from angee.iam.auth import SESSION_BACKEND

ACCOUNT_PREVIEW = {"auth/user": ("manage",)}
"""Account preview, ``admin->member`` alone: a platform-admin action.

A fragment arm on ``auth/user#manage`` would let that relation act as the
account; each addon grants its display need through its own record's read.
"""

check_view_as_admin_only = partial(
    check_sealed_permissions, "iam", ACCOUNT_PREVIEW, "angee.iam.E001",
    "Drop the fragment's arm: preview stays a platform-admin action; grant the display need "
    "through the fragment's own record's read.",
)

SET_PASSWORD = {"auth/user": ("write__password",)}
"""The platform-admin/write/field-write intersection; fragments cannot bypass its gates."""

check_set_password_permissions = partial(
    check_sealed_permissions, "iam", SET_PASSWORD, "angee.iam.E003",
    "Drop the fragment's arm: Set password stays with platform admins through both write gates, "
    "and an arm on either gate cannot widen the intersection.",
)

ACCOUNT_DISCLOSURES = {"auth/user": ("read__is_active", "read__is_staff")}
"""Account state is private to its owner and writers."""

check_account_disclosures = partial(
    check_sealed_permissions, "iam", ACCOUNT_DISCLOSURES, "angee.iam.E004",
    "Account state reads stay with the owner and writers through the field gates.",
)


def check_audience_classification(
    app_configs: Sequence[AppConfig] | None = None, *, databases: Sequence[str] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """Refuse active people without any member, the skipped R1 backfill signature.

    Account state survives copied templates, re-adoption and squashing of native
    history. Empty installations pass. This deployment check runs from provision
    after migration, before bootstrap, never from ordinary pre-migration checks.
    """

    del app_configs, kwargs
    users = get_user_model()
    errors: list[checks.CheckMessage] = []
    for alias in databases or ():
        connection = connections[alias]
        if users._meta.db_table not in connection.introspection.table_names():
            continue
        people = users._base_manager.using(alias).filter(kind="person", is_active=True)
        if people.exists() and not people.filter(audience="member").exists():
            errors.append(checks.Error(
                f"No active person account is a member on {alias}; the R1 account backfill may have been skipped.",
                hint="Verify which existing accounts should be members and repair only those accounts. "
                "Preserve legitimate guests; do not rerun the blanket backfill on a classified deployment.",
                obj=users, id="angee.iam.E007",
            ))
    return errors


def check_account_actions(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """``angee.iam.E005``: account actions are unique and gated by ``auth/user#manage``.

    Donors contribute business verbs through ``User.account_actions``. Their
    authorization shares the closed manage permission. Each action also applies
    the account owner's ``account_action_refusals``.
    """

    del app_configs, kwargs
    users = get_user_model()
    actions = users.account_actions()
    errors: list[checks.CheckMessage] = []
    if duplicated := sorted(action for action, count in Counter(actions).items() if count > 1):
        errors.append(checks.Error(
            f"{users._meta.label}.account_actions() offers {', '.join(duplicated)} more than once.",
            hint="Each addon adds its own action once; leave an action another addon offers to that addon.",
            obj=users,
            id="angee.iam.E005",
        ))
    definition = declared_rebac_definition(users)
    declared = {permission.name for permission in definition.permissions} if definition is not None else set()
    if undeclared := sorted({"manage"} - declared):
        errors.append(checks.Error(
            f"{users._meta.label}.account_actions() requires {', '.join(undeclared)}, "
            "which the composed auth/user does not declare.",
            hint="Declare manage on auth/user; account actions use that closed permission.",
            obj=users,
            id="angee.iam.E005",
        ))
    return errors


def check_authentication_backends(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """``angee.iam.E006``: every ``AUTHENTICATION_BACKENDS`` entry imports, and ``SESSION_BACKEND`` is listed.

    Django imports the backends only when someone signs in, so an entry that
    no longer imports makes every sign-in raise, a password's included, while
    start-up says nothing. Every session records ``SESSION_BACKEND``, so a list
    without it signs people in and then loads none of their sessions.
    """

    del app_configs, kwargs
    errors: list[checks.CheckMessage] = []
    backends = list(settings.AUTHENTICATION_BACKENDS)
    for path in backends:
        try:
            import_string(path)
        except ImportError as error:
            errors.append(checks.Error(
                f"AUTHENTICATION_BACKENDS lists {path!r}, which does not import ({error}).",
                hint="Remove it, or install the addon that provides it.",
                id="angee.iam.E006",
            ))
    if SESSION_BACKEND not in backends:
        errors.append(checks.Error(
            f"AUTHENTICATION_BACKENDS does not list {SESSION_BACKEND!r}, which loads every session IAM opens.",
            hint="Keep IAM's ModelBackend in AUTHENTICATION_BACKENDS; IAM's autoconfig appends it.",
            id="angee.iam.E006",
        ))
    return errors
