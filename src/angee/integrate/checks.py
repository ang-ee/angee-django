"""Integration deployment checks."""

from __future__ import annotations

from functools import partial

from django.conf import settings
from django.core import checks

from angee.base.checks import check_sealed_permissions
from angee.integrate.registry import live_session_queues

REPLACE_SECRET = {"integrate/credential": ("manage",)}
"""Credential management remains with its owner and platform administrators."""

check_replace_secret_permissions = partial(
    check_sealed_permissions, "integrate", REPLACE_SECRET, "integrate.E001",
    "Drop the fragment's arm: replacing a secret stays with the credential's owner "
    "and platform administrators through manage.",
)


def check_live_queues(**kwargs: object) -> list[checks.Error]:
    """External workers can omit the rendered subscription list."""
    queues = settings.ANGEE_JOB_QUEUES
    if queues is None:
        return []
    missing = live_session_queues() - {queue.strip() for queue in queues.split(",") if queue.strip()}
    return [
        checks.Error(f"Live session queue {queue!r} is missing from ANGEE_JOB_QUEUES.", id="integrate.E005")
        for queue in sorted(missing)
    ]
