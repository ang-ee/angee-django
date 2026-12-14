"""Transaction-local limits, savepoint isolation and retryable SQLSTATEs for workflow execution."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from typing import TypeGuard

from django.db import OperationalError, connection, transaction

from angee.workflows.steps import Superseded

logger = logging.getLogger(__name__)
RECOVERY_LOCK_TIMEOUT = timedelta(milliseconds=250)
"""Maximum wait per lock in recovery and deferred cancellation."""
recovery_deadline: ContextVar[float | None] = ContextVar("workflows_recovery_deadline", default=None)
"""Monotonic deadline shared by one tick's phases and their candidate loops."""
LOCK_NOT_AVAILABLE = "55P03"
RETRYABLE_REASONS = {
    "57014": "The database took too long to answer.",
    "40P01": "Records this step needs were in use.",
    LOCK_NOT_AVAILABLE: "Records this step needs were in use.",
}
"""What a reader is told of a canceled statement, a deadlock and an unavailable lock.

The driver's own text names statements and settings; it stays on the attempt,
for whoever operates the run.
"""
RETRYABLE_SQLSTATES = frozenset(RETRYABLE_REASONS)
"""A canceled statement, a deadlock or an unavailable lock: the transaction may succeed when retried."""


def recovery_expired() -> bool:
    """Leave unstarted work for a later tick. Direct calls have no recovery deadline."""
    deadline = recovery_deadline.get()
    return deadline is not None and time.monotonic() >= deadline


def sqlstate(error: Exception) -> str | None:
    """Read the native database driver's SQLSTATE at one boundary."""
    # psycopg database errors carry SQLSTATE; other Django DB causes need not.
    return getattr(error.__cause__, "sqlstate", None)


def is_lock_timeout(error: object) -> TypeGuard[OperationalError]:
    """Recognize a busy lock, including failures returned by robust signal receivers."""
    return isinstance(error, OperationalError) and sqlstate(error) == LOCK_NOT_AVAILABLE


@contextmanager
def database_timeout(timeout: timedelta, *, setting: str = "statement_timeout") -> Iterator[None]:
    """Bound each PostgreSQL statement, flooring sub-millisecond limits to 1 ms."""
    previous = None
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting(%s)", [setting])
            previous = cursor.fetchone()[0]
            cursor.execute(
                "SELECT set_config(%s, %s, true)",
                [setting, str(max(1, int(timeout.total_seconds() * 1000)))],
            )
    try:
        yield
    finally:
        if previous is not None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config(%s, %s, true)", [setting, previous])


@contextmanager
def atomic_with_lock_timeout(timeout: timedelta | None) -> Iterator[None]:
    """Bound every lock wait and roll back failed SQL before restoring the previous limit."""
    with transaction.atomic():
        if timeout is None:
            yield
        else:
            with database_timeout(timeout, setting="lock_timeout"), transaction.atomic():
                yield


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
