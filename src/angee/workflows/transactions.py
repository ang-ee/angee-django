"""Transaction-local limits, savepoint isolation and retryable SQLSTATEs for workflow execution."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from django.db import transaction

from angee.base.locks import database_timeout as database_timeout
from angee.base.locks import sqlstate as sqlstate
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
