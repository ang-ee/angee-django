"""Integration deployment checks."""

from __future__ import annotations

from functools import partial

from django.core import checks

from angee.base.checks import check_sealed_permissions
from angee.integrate.registry import live_session_queues
from angee.jobs.lanes import rendered_queues

REPLACE_SECRET = {"integrate/credential": ("manage",)}
"""Credential management remains with its owner and platform administrators."""

check_replace_secret_permissions = partial(
    check_sealed_permissions, "integrate", REPLACE_SECRET, "integrate.E001",
    "Drop the fragment's arm: replacing a secret stays with the credential's owner "
    "and platform administrators through manage.",
)


def check_live_queues(**kwargs: object) -> list[checks.CheckMessage]:
    """Warn about unusable backends and require coverage for declared live queues."""
    undeclared: set[str] = set()
    queues = live_session_queues(undeclared=undeclared)
    messages: list[checks.CheckMessage] = [
        checks.Warning(
            f"{name} must define session_queue before starting live sessions.",
            id="integrate.W001",
        )
        for name in sorted(undeclared)
    ]
    subscribed = rendered_queues()
    if subscribed is not None:
        messages.extend(
            checks.Error(
                f"Live session queue {queue!r} is missing from ANGEE_JOB_QUEUES.",
                hint="Add the queue to celery_queues and re-render the stack.",
                id="integrate.E005",
            )
            for queue in sorted(queues - subscribed)
        )
    return messages
