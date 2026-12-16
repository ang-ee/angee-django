"""Bridge sync dispatch, and the context nested sync code reads: its progress bridge and its deadline."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from angee.jobs import drain
from angee.jobs.timeouts import task_time_budget

if TYPE_CHECKING:
    from angee.integrate.models import Bridge


class SyncDispatch(StrEnum):
    """A durable execution owner will report this sync's terminal result later."""

    DISPATCHED = "dispatched"


_progress_bridge: ContextVar[Bridge | None] = ContextVar("angee_progress_bridge", default=None)


@contextmanager
def progress_bridge_context(bridge: Bridge) -> Iterator[Bridge]:
    """Make ``bridge`` the receiver of progress reports from nested sync code."""

    token = _progress_bridge.set(bridge)
    try:
        yield bridge
    finally:
        _progress_bridge.reset(token)


def current_progress_bridge() -> Bridge | None:
    """Return the bridge whose sync is running here; report through its ``report_progress``."""

    return _progress_bridge.get()


def sync_cycle_deadline(config: Mapping[str, Any], *, now: float) -> float:
    """Return the ``time.monotonic()`` instant a bridge sync starting at ``now`` must stop by.

    The worker's task budget (``task_time_budget``), shortened by the bridge's
    own ``sync_time_budget`` config seconds; a sync that stops there settles
    before the worker's time limit and resumes on its next run. The caller
    reads ``now`` from the clock its own deadline checks read.
    """

    worker_budget = task_time_budget().total_seconds()
    return now + max(0.0, min(worker_budget, float(config.get("sync_time_budget", worker_budget))))


def sync_deadline_reached(deadline: float, *, now: float) -> bool:
    """Worker drain ends the budget at a checkpoint, leaving in-flight adapter calls alone."""
    return drain.draining() or now >= deadline


def report_sync_progress(message: str, **details: Any) -> None:
    """Publish activity on the current worker's bridge when running a tracked sync."""
    bridge = current_progress_bridge()
    if bridge is not None:
        bridge.report_progress(bridge.SyncStage.SYNCING, message=message, details=details)


def report_sync_budget_exhausted(**details: Any) -> None:
    """Record unfinished work for normal resumption after all page reporters have stopped."""
    message = "Sync interrupted by worker shutdown" if drain.draining() else "Sync time budget reached"
    report_sync_progress(message, budget_exhausted=True, **details)


_sync_deadline: ContextVar[float | None] = ContextVar("angee_sync_deadline", default=None)


@contextmanager
def sync_deadline_context(deadline: float | None) -> Iterator[float | None]:
    """Make ``deadline`` (a ``time.monotonic()`` instant) the one the sync running here must stop by.

    The bridge sync sets it once for its cycle; a partition drained on a pool
    worker inherits it through the copied context. A stream driver called with a
    ``deadline=`` enters it too, so a direct caller's deadline reaches the adapter's
    nested reads; ``None`` keeps the enclosing one (a driver called without a
    deadline under a sync stops by the sync's).
    """

    if deadline is None:
        yield _sync_deadline.get()
        return
    token = _sync_deadline.set(deadline)
    try:
        yield deadline
    finally:
        _sync_deadline.reset(token)


def sync_deadline() -> float | None:
    """Return the ``time.monotonic()`` instant the sync running here must stop by, or ``None`` outside one.

    An adapter that parses or fetches where the driver passes no deadline (an
    extraction's nested parse, an identity read, the absence sweep's enumeration)
    stops there.
    """

    return _sync_deadline.get()


__all__ = [
    "SyncDispatch",
    "progress_bridge_context",
    "current_progress_bridge",
    "sync_cycle_deadline",
    "sync_deadline_reached",
    "report_sync_progress",
    "report_sync_budget_exhausted",
    "sync_deadline_context",
    "sync_deadline",
]
