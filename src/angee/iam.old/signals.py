"""IAM receivers for sign-ins and account deletion.

Django stamps ``last_login`` from ``user_logged_in`` with a plain instance save.
The account's audit dates are gated (``write__last_login``) so that a consumer's
``write`` never forges them, which would refuse that save. IAM stamps the sign-in
instead, as server-owned bookkeeping under ``system_context``, through a row
update so a sign-in never bumps the account's revision under an open edit.

A demo account's resource ledger row names it by public ID, which a later account
can take over where the database reuses the primary key. Deleting an account
therefore unbinds its demo ledger rows in the same transaction: a later demo
load creates the account again instead of granting its seeded roles to another.
"""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.conf import settings
from django.contrib.auth import user_logged_in
from django.db.models import Model
from django.db.models.signals import post_delete
from django.utils import timezone
from rebac import system_context

from angee.base.signals import pre_grant_write
from angee.iam.roles import guard_guest_grants

DJANGO_LAST_LOGIN_UID = "update_last_login"
"""The ``dispatch_uid`` Django's auth app connects its own stamp with."""


def stamp_last_login(sender: Any, user: Any, **kwargs: Any) -> None:
    """Record the sign-in time on the account that just signed in."""

    now = timezone.now()
    with system_context(reason="iam.sign_in.last_login"):
        type(user)._base_manager.filter(pk=user.pk).update(last_login=now)
    user.last_login = now


def detach_deleted_demo_account(*, instance: Model, using: str, **kwargs: Any) -> None:
    """Detach any demo seed from this account inside the deletion transaction."""

    ledger = apps.get_model("resources", "Resource")
    ledger.objects.db_manager(using).detach_demo_target(instance)


def connect() -> None:
    """Replace Django's sign-in stamp with IAM's and detach deleted demo accounts (idempotent)."""

    user_logged_in.disconnect(dispatch_uid=DJANGO_LAST_LOGIN_UID)
    user_logged_in.connect(stamp_last_login, dispatch_uid="angee.iam.stamp_last_login")
    pre_grant_write.connect(admit_grants, dispatch_uid="angee.iam.admit_grants")

    post_delete.connect(
        detach_deleted_demo_account,
        sender=settings.AUTH_USER_MODEL,
        dispatch_uid="angee.iam.detach_deleted_demo_account",
    )


def admit_grants(*, grants: Any, contexts: Any, using: str, **kwargs: Any) -> None:
    """Keep IAM's audience invariant inside the shared writer's transaction."""

    contexts.enter_context(guard_guest_grants(grants, using=using))
