"""Small task submission API over Celery."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from django.db import transaction

from angee.base.deadlines import effect_deadline
from angee.jobs.celery import app as celery_app


def enqueue_task(
    name: str,
    *,
    kwargs: Mapping[str, Any],
    queue: str | None = None,
    expires: float | datetime | None = None,
    robust: bool = False,
) -> None:
    """Send one named Celery task after the current transaction commits.

    Without an active transaction the send is immediate. Celery applies the Jobs
    ``CELERY_TASK_PUBLISH_RETRY_POLICY`` to this send, beat and task retries alike.
    Broker errors propagate after that budget, including at commit, unless
    ``robust=True`` asks Django to log them and continue later commit callbacks.

    Within bounded_effects a robust send gets one attempt. Further sends wait for
    recovery after the first failure or when the phase runs out of time.

    ``expires`` (seconds or an absolute instant) discards the task if no worker
    picks it up in time — a periodic reconciler enqueues with the tick period so
    a saturated or absent worker never accumulates a stale backlog.
    """

    payload = dict(kwargs)
    deadline = effect_deadline.get() if robust else None

    def send() -> None:
        """A named callback also supplies Django's robust error logger's qualname."""
        if deadline is not None and deadline.remaining("publish") is None:
            return
        try:
            celery_app.send_task(
                name, kwargs=payload, queue=queue, expires=expires, **({"retry": False} if deadline is not None else {})
            )
        except Exception:
            if deadline is not None:
                deadline.failed.add("publish")
            raise

    transaction.on_commit(send, robust=robust)
