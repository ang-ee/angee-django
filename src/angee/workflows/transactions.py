"""Transaction-local limits, savepoint isolation and failure messages for workflow execution."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

from django.db import connection, transaction

from angee.base.transactions import LOCK_CONFLICT_SQLSTATES, QUERY_CANCELED
from angee.workflows.steps import Superseded

logger = logging.getLogger(__name__)
RETRYABLE_REASONS = {
    QUERY_CANCELED: "The database took too long to answer.",
    **dict.fromkeys(LOCK_CONFLICT_SQLSTATES, "Records this step needs were in use."),
}
"""What a reader is told of a canceled statement, a deadlock and an unavailable lock.

The driver's own text names statements and settings; it stays on the attempt,
for whoever operates the run.
"""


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
def isolate_failure(operation: str) -> Iterator[None]:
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
