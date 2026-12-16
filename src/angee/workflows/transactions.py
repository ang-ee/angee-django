"""Transaction-local limits, savepoint isolation and failure messages for workflow execution."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta

from angee.base.transactions import LOCK_CONFLICT_SQLSTATES, QUERY_CANCELED
from angee.base.transactions import LOCK_NOT_AVAILABLE as LOCK_NOT_AVAILABLE
from angee.base.transactions import RECOVERY_LOCK_TIMEOUT as RECOVERY_LOCK_TIMEOUT
from angee.base.transactions import atomic_with_lock_timeout as atomic_with_lock_timeout
from angee.base.transactions import database_timeout as database_timeout
from angee.base.transactions import is_lock_timeout as is_lock_timeout
from angee.base.transactions import sqlstate as sqlstate
from angee.workflows.steps import Superseded

logger = logging.getLogger(__name__)
recovery_deadline: ContextVar[float | None] = ContextVar("workflows_recovery_deadline", default=None)
"""Monotonic deadline shared by one tick's phases and their candidate loops."""
RETRYABLE_REASONS = {
    QUERY_CANCELED: "The database took too long to answer.",
    **dict.fromkeys(LOCK_CONFLICT_SQLSTATES, "Records this step needs were in use."),
}
"""What a reader is told of a canceled statement, a deadlock and an unavailable lock.

The driver's own text names statements and settings; it stays on the attempt,
for whoever operates the run.
"""


def recovery_expired() -> bool:
    """Leave unstarted work for a later tick. Direct calls have no recovery deadline."""
    deadline = recovery_deadline.get()
    return deadline is not None and time.monotonic() >= deadline


@contextmanager
def isolate_failure(operation: str, *, lock_timeout: timedelta | None = None) -> Iterator[None]:
    """Isolate one operation and leave a busy recovery candidate for the next tick.

    A lost claim (``Superseded``) still propagates and aborts its execution transaction.
    """
    try:
        with atomic_with_lock_timeout(lock_timeout):
            yield
    except Superseded:
        raise
    except Exception as error:
        if is_lock_timeout(error):
            logger.info("Workflow %s skipped because a lock was busy.", operation)
        else:
            logger.exception("Workflow %s failed.", operation)
