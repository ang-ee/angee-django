"""Worker time budgets shared by bounded task executors."""

import signal
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from threading import current_thread, main_thread
from types import FrameType

from billiard.pool import SIG_SOFT_TIMEOUT, soft_timeout_sighandler
from django.conf import settings

from angee.base.transactions import RECOVERY_LOCK_TIMEOUT as RECOVERY_LOCK_TIMEOUT

TASK_SETTLEMENT_RESERVE_SECONDS = 30
"""Time reserved for persisting results before either worker limit expires."""


@contextmanager
def defer_soft_time_limit() -> Iterator[None]:
    """Finish a short state transition before delivering the prefork worker's soft limit.

    Only the outermost section sees Billiard's handler. Do not wait for
    other threads or external services while the signal is deferred.
    """
    if (
        SIG_SOFT_TIMEOUT is None
        or current_thread() is not main_thread()
        or signal.getsignal(SIG_SOFT_TIMEOUT) is not soft_timeout_sighandler
    ):
        yield
        return

    pending = False

    def record(signum: int, frame: FrameType | None) -> None:
        nonlocal pending
        pending = True

    signal.signal(SIG_SOFT_TIMEOUT, record)
    try:
        yield
    finally:
        signal.signal(SIG_SOFT_TIMEOUT, soft_timeout_sighandler)
        if pending:
            signal.raise_signal(SIG_SOFT_TIMEOUT)


def task_time_budget() -> timedelta:
    """Reserve settlement time below either worker limit."""

    worker_limit = min(settings.CELERY_TASK_SOFT_TIME_LIMIT, settings.CELERY_TASK_TIME_LIMIT)
    return timedelta(seconds=max(0, worker_limit - TASK_SETTLEMENT_RESERVE_SECONDS))


def task_claim_lease() -> timedelta:
    """Keep a persisted effect claim fenced until after either worker can survive.

    The hard limit may outlive the soft limit; reserve settlement time after
    both so a reaper cannot supersede a still-running task's row fence.
    """

    return timedelta(
        seconds=max(settings.CELERY_TASK_SOFT_TIME_LIMIT, settings.CELERY_TASK_TIME_LIMIT)
        + TASK_SETTLEMENT_RESERVE_SECONDS,
    )
