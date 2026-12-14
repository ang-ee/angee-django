"""Execute each claim once and retry only the persistence of its result.

The models own claim, append and settlement. A crashed or hard-limited worker
leaves its turn for expiry on control. No delivery reclaims that turn.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Mapping
from datetime import timedelta
from time import monotonic
from typing import Any, Literal

from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.db import InterfaceError, OperationalError, close_old_connections, connection, transaction
from rebac import actor_context, system_context

from angee.agents.models import (
    PERMANENT_DATA_ERRORS,
    AgentSession,
    JournalBatch,
    JournalResult,
    SettleResult,
    TurnClaim,
    _log_settle,
    journal_logger,
)
from angee.agents.protocol import TURN_INTERRUPTED_MESSAGE, TURN_PROGRESS_UNSAVED_MESSAGE, TURN_RUNTIME_FAILURE_MESSAGE
from angee.agents.runners import TurnOutcome
from angee.base.serialization import canonical_json, storable_json
from angee.base.transactions import database_timeout
from angee.jobs.timeouts import TASK_SETTLEMENT_RESERVE_SECONDS, task_time_budget

logger = logging.getLogger(__name__)

SESSION_UPDATE_FLUSH_SECONDS = 0.25
"""Minimum interval between streamed transcript saves."""

SETTLE_FIRST_PROBE_SECONDS = 1.0
"""Give settlement a bounded first attempt even after the local deadline."""

type StopReason = Literal["stop", "lost", "denied", "conflict", "unsaved"]


class TurnStopped(Exception):
    """This attempt must end for the given reason."""

    def __init__(self, reason: StopReason) -> None:
        super().__init__(reason)
        self.reason = reason


_REJECTED: dict[JournalResult, StopReason] = {
    JournalResult.LOST: "lost",
    JournalResult.DENIED: "denied",
    JournalResult.CONFLICT: "conflict",
    JournalResult.UNSAVED: "unsaved",
}


def _log_flush(claim: TurnClaim, items: tuple[str, ...], duration: float, result: JournalResult | None) -> None:
    if journal_logger.isEnabledFor(logging.INFO):
        journal_logger.info(
            "Agent turn journal flush",
            extra={
                "turn": claim.turn_id,
                "attempt": claim.attempt,
                "items": len(items),
                "bytes": sum(len(item.encode()) for item in items),
                "duration_ms": duration * 1000,
                "result": result.value if result is not None else "transient",
            },
        )


class TurnExecution:
    """Single journal writer for one claim. Only the flush owner performs I/O, outside the lock."""

    def __init__(self, claim: TurnClaim) -> None:
        self.claim = claim
        self._lock = threading.Lock()
        self._usage: dict[str, int] = {}
        self._pending: list[str] = []
        self._stored = claim.journal_start
        self._flushing = False
        self._closed = False
        self._stopped: TurnStopped | None = None
        self._last_flush = monotonic()

    def record_usage(self, usage: Mapping[str, int]) -> None:
        """Keep the latest confirmed counters even if the runtime is interrupted on exit."""
        with self._lock:
            self._usage = dict(usage)

    @property
    def usage(self) -> dict[str, int]:
        """Take a snapshot independent of the provider and the settling thread."""
        with self._lock:
            return self._usage.copy()

    def __call__(self, update: dict[str, Any]) -> None:
        try:
            item = canonical_json(storable_json(update))
        except PERMANENT_DATA_ERRORS:
            logger.exception("Agent turn %s emitted an unstorable update.", self.claim.turn_id)
            with self._lock:
                self._stopped = self._stopped or TurnStopped("unsaved")
                raise self._stopped
        with self._lock:
            if self._stopped is not None:
                raise self._stopped
            if self._closed:
                raise RuntimeError("The turn's journal is closed for settlement.")
            self._pending.append(item)
            if self._flushing or monotonic() - self._last_flush < SESSION_UPDATE_FLUSH_SECONDS:
                return
            self._flushing = True
            start, items = self._stored, tuple(self._pending)
        self._flush(start, items)

    def _flush(self, start: int, items: tuple[str, ...]) -> None:
        began = monotonic()
        result = None
        try:
            result = type(self.claim.turn).append_journal(self.claim, JournalBatch(start, items))
        except OperationalError, InterfaceError:
            close_old_connections()
        finally:
            with self._lock:
                self._flushing = False
                self._last_flush = monotonic()
                if result in (JournalResult.RUNNING, JournalResult.STOPPED):
                    # Other emitters may already have appended a new suffix.
                    del self._pending[: len(items)]
                    self._stored += len(items)
                if result is JournalResult.STOPPED:
                    self._stopped = self._stopped or TurnStopped("stop")
                elif result is not None and result in _REJECTED:
                    self._pending.clear()
                    self._stopped = self._stopped or TurnStopped(_REJECTED[result])
                stopped = self._stopped
        _log_flush(self.claim, items, monotonic() - began, result)
        if stopped is not None:
            raise stopped

    @property
    def stopped(self) -> TurnStopped | None:
        """Return the first stop even if the runtime caught it."""

        with self._lock:
            return self._stopped

    def final_batch(self) -> JournalBatch | None:
        """Close the journal and return the valid, unacknowledged updates."""

        with self._lock:
            self._closed = True
            if self._flushing:
                raise RuntimeError("Settlement must follow the runner, not race a flush.")
            return JournalBatch(self._stored, tuple(self._pending)) if self._pending else None


def run_next_turn(session_id: int, turn_id: int | None = None) -> None:
    """Claim and execute one turn outside a transaction under its execution actor."""

    if connection.in_atomic_block:
        raise RuntimeError("Agent turns must run outside a database transaction.")
    started = monotonic()
    session_model = apps.get_model("agents", "AgentSession")
    with system_context(reason="agents.session.execute"):
        session = session_model.objects.filter(pk=session_id).first()
        if session is None:
            return
        claim = session.claim_turn(expected_turn_id=turn_id)
        if claim is None:
            return

    execution = TurnExecution(claim)
    deadline = started + task_time_budget().total_seconds()
    outcome: TurnOutcome | None = None
    stopped: TurnStopped | None = None
    approval_bound = False
    try:
        with system_context(reason="agents.session.principal"):
            agent = session.agent
            approval_bound = agent.runtime_backend.inference_approval_role is not None
        with actor_context(claim.principal):
            outcome = agent.runtime_backend.session_runner().run_turn(
                session,
                claim.turn,
                deferred_results=[],
                emit=execution,
                deadline=deadline,
            )
    except TurnStopped as error:
        stopped = error
    except TimeoutError, SoftTimeLimitExceeded:
        logger.warning("Agent turn %s exceeded its time limit.", claim.turn_id)
        outcome = TurnOutcome(kind="failed", error="The agent turn exceeded its time limit.")
    except asyncio.CancelledError:
        logger.warning("Agent turn %s was interrupted.", claim.turn_id)
        outcome = TurnOutcome(kind="failed", error=TURN_INTERRUPTED_MESSAGE)
    except Exception as error:  # noqa: BLE001 - runtime failures settle this turn without retry.
        if not approval_bound:
            logger.exception("Agent turn %s failed.", claim.turn_id)
        else:
            logger.warning("Approval-bound agent turn %s failed (%s).", claim.turn_id, type(error).__name__)
        outcome = TurnOutcome(kind="failed", error=TURN_RUNTIME_FAILURE_MESSAGE)

    close_old_connections()
    try:
        journal = execution.final_batch()
    except RuntimeError:
        logger.exception("Agent turn %s returned during a journal flush.", claim.turn_id)
        journal = None
        stopped = stopped or TurnStopped("unsaved")
    stopped = stopped or execution.stopped
    if stopped is not None and stopped.reason == "lost":
        logger.info("Agent turn %s attempt %s lost its claim.", claim.turn_id, claim.attempt)
        return
    _settle(
        session,
        claim,
        outcome=outcome,
        stopped=stopped,
        journal=journal,
        usage=outcome.usage if outcome is not None and outcome.usage else execution.usage,
        until=deadline + TASK_SETTLEMENT_RESERVE_SECONDS,
    )


def _settle_once(
    session: AgentSession,
    claim: TurnClaim,
    *,
    outcome: TurnOutcome | None,
    stopped: TurnStopped | None,
    journal: JournalBatch | None,
    usage: Mapping[str, int],
    remaining: float,
) -> SettleResult:
    """Return after one settlement transaction and its commit callbacks."""

    with transaction.atomic():
        with (
            database_timeout(timedelta(seconds=min(remaining, 5.0)), setting="statement_timeout"),
            database_timeout(timedelta(seconds=min(remaining, 2.0)), setting="lock_timeout"),
            transaction.atomic(),
        ):
            return session.settle_turn(claim, outcome, stopped=stopped, journal=journal, usage=usage)


def _settle(
    session: AgentSession,
    claim: TurnClaim,
    *,
    outcome: TurnOutcome | None,
    stopped: TurnStopped | None,
    journal: JournalBatch | None,
    usage: Mapping[str, int],
    until: float,
) -> None:
    """Retry persistence within the reserve. After a payload rollback, release the slot without content."""

    content = True
    delay = 0.1
    while True:
        remaining = max(until - monotonic(), SETTLE_FIRST_PROBE_SECONDS)
        try:
            result = _settle_once(
                session, claim, outcome=outcome, stopped=stopped, journal=journal, usage=usage, remaining=remaining
            )
            if result is SettleResult.REFUSED:
                _log_settle(claim, result, content=False)
            return
        except PERMANENT_DATA_ERRORS:
            if not content:
                raise
            logger.exception(
                "Agent turn %s attempt %s: settlement content is not storable.", claim.turn_id, claim.attempt
            )
            content = False
            usage = {
                key: value
                for key, value in usage.items()
                if isinstance(key, str) and type(value) is int and storable_json(key) == key
            }
            outcome = TurnOutcome(kind="failed", error=TURN_PROGRESS_UNSAVED_MESSAGE)
            journal = None
            stopped = None
        except OperationalError, InterfaceError:
            close_old_connections()
            left = until - monotonic()
            if left <= 0:
                break
            time.sleep(min(left, delay))
            if monotonic() >= until:
                break
            delay = min(1.0, delay * 2)
    logger.warning("Agent turn %s attempt %s could not settle within its reserve.", claim.turn_id, claim.attempt)
