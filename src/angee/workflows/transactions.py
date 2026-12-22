"""Transaction-local limits, savepoint isolation and retryable SQLSTATEs for workflow execution."""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta

from django.db import connection, transaction

from angee.workflows.steps import Superseded

logger = logging.getLogger(__name__)
RETRYABLE_REASONS = {
    "57014": "The database took too long to answer.",
    "40P01": "Records this step needs were in use.",
    "55P03": "Records this step needs were in use.",
}
"""What a reader is told of a canceled statement, a deadlock and an unavailable lock.

The driver's own text names statements and settings; it stays on the attempt,
for whoever operates the run.
"""
RETRYABLE_SQLSTATES = frozenset(RETRYABLE_REASONS)
"""A canceled statement, a deadlock or an unavailable lock: the transaction may succeed when retried."""


def sqlstate(error: Exception) -> str | None:
    """Read the native database driver's SQLSTATE at one boundary."""
    # psycopg database errors carry SQLSTATE; other Django DB causes need not.
    return getattr(error.__cause__, "sqlstate", None)


@contextmanager
def database_timeout(timeout: timedelta, *, setting: str = "statement_timeout") -> Generator[None]:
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
def isolate_failure(operation: str) -> Generator[None]:
    """Run a diagnostic write in its own savepoint and log its failure as ``operation``.

    A lost claim (``Superseded``) still propagates and aborts its execution transaction.
    """
    try:
        with transaction.atomic():
            yield
    except Superseded:
        raise
    except Exception:
        logger.exception("Workflow %s failed.", operation)
