"""Execute each claim once and retry only the persistence of its result.

The models own claim, append and settlement. A crashed or hard-limited worker
leaves its turn for expiry on control. No delivery reclaims that turn.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum, auto
from time import monotonic
from typing import Any

from anyio import CancelScope, fail_after
from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.db import InterfaceError, OperationalError, close_old_connections, connection, transaction
from fastmcp.exceptions import ToolError
from rebac import actor_context, system_context

from angee.agents.keeper import keeper
from angee.agents.keeper import logger as lease_logger
from angee.agents.models import (
    PERMANENT_DATA_ERRORS,
    AgentSession,
    JournalBatch,
    JournalResult,
    OpeningCommitUnconfirmed,
    Renewal,
    SettleResult,
    TurnClaim,
    TurnStatus,
    _log_settle,
    journal_logger,
)
from angee.agents.protocol import (
    PUBLIC_SOURCES_META,
    TOOL_BUSY,
    TOOL_NOT_APPLIED,
    TOOL_OUTCOME_META,
    TURN_INTERRUPTED_MESSAGE,
    TURN_PROGRESS_UNSAVED_MESSAGE,
    TURN_RUNTIME_FAILURE_MESSAGE,
)
from angee.agents.runners import StopReason, ToolAdmission, TurnOutcome, TurnStopped
from angee.base.querysets import row_lock_paths
from angee.base.serialization import canonical_json, json_safe, storable_json
from angee.base.transactions import database_timeout, is_lock_timeout
from angee.jobs.timeouts import TASK_SETTLEMENT_RESERVE_SECONDS, task_time_budget
from angee.mcp.graphql import independent_mutations

logger = logging.getLogger(__name__)

HORIZON_MARGIN_SECONDS = 1
RUNNER_CLEANUP_SECONDS = 5
RUNNER_EXIT_SECONDS = 15

SESSION_UPDATE_FLUSH_SECONDS = 0.25
"""Minimum interval between streamed transcript saves."""

SETTLE_FIRST_PROBE_SECONDS = 1.0
"""Give settlement a bounded first attempt even after the local deadline."""

_REJECTED: dict[JournalResult, StopReason] = {
    JournalResult.LOST: "lost",
    JournalResult.DENIED: "denied",
    JournalResult.CONFLICT: "conflict",
    JournalResult.UNSAVED: "unsaved",
    JournalResult.INVALID: "invalid",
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


class _State(Enum):
    PROPOSED = auto()
    ADMITTED = auto()
    DISPATCHED = auto()
    WITHDRAWN = auto()
    SETTLED = auto()


@dataclass
class _Invocation:
    title: str
    state: _State = _State.PROPOSED
    key: str | None = None
    handle: ToolAdmission | None = None
    internal: bool = False


@dataclass(frozen=True)
class Liveness:
    cause: TurnStopped | None
    first: bool


@dataclass(frozen=True)
class Finish:
    journal: JournalBatch | None
    stopped: TurnStopped | None
    usage: dict[str, int]


_PROPOSAL_FIELDS = {"sessionUpdate", "toolCallId", "title", "status", "rawInput"}
_RESULT_FIELDS = {"sessionUpdate", "toolCallId", "status", "rawOutput", "_meta"}
_TOOL_FIELDS = _PROPOSAL_FIELDS | _RESULT_FIELDS


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and storable_json(value) == value


def _freeze(update: dict[str, Any]) -> str:
    return canonical_json(storable_json(update))


class _JournalRace(RuntimeError):
    """Finalization overlapped a journal write. Only the frozen cause and usage are safe."""


class TurnExecution:
    """Single writer and admission authority for one claim. Never hold the local lock across I/O."""

    def __init__(self, claim: TurnClaim, *, started: float) -> None:
        assert claim.turn.deadline_at is not None and claim.turn.started_at is not None
        lease = claim.turn.deadline_at - claim.turn.started_at
        self._started = started
        self._horizon = started + lease.total_seconds() - HORIZON_MARGIN_SECONDS
        self.claim = claim
        self._lock = threading.Lock()
        self._usage: dict[str, int] = {}
        self._pending: list[str] = []
        self._stored = claim.journal_start
        self._flushing = False
        self._closed = False
        self._frozen: Finish | None = None
        self._task: asyncio.Task[Any] | None = None
        self._work: asyncio.Timeout | None = None
        self._work_deadline: float | None = None
        self._backstop: CancelScope | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._runner_done = threading.Event()
        self._cancel_requested = False
        self._ended = False
        self._calls: dict[str, _Invocation] = {}
        self._stopped: TurnStopped | None = None
        self._last_flush = monotonic()

    @contextmanager
    def _transition(self) -> Iterator[None]:
        """Report the first loss after unlocking, even when the transition raises."""
        first = None
        try:
            with self._lock:
                before = self._stopped
                try:
                    yield
                finally:
                    if before is None:
                        first = self._stopped
        finally:
            if first is not None:
                lease_logger.info(
                    "Agent turn %s attempt %s ended locally (%s).", self.claim.turn_id, self.claim.attempt, first.reason
                )

    def _liveness_locked(self, *, finishing: bool = False) -> Liveness:
        if self._frozen is not None:
            return Liveness(TurnStopped("lost"), False)
        if self._stopped is not None:
            return Liveness(self._stopped, False)
        if self._ended and not finishing:
            return Liveness(TurnStopped("lost"), False)
        if self.claim.expired:
            first = self._lose_locked("lost")
            return Liveness(self._stopped, first)
        first = monotonic() >= self._horizon and self._lose_locked("horizon")
        return Liveness(self._stopped, first)

    def require_live(self) -> None:
        with self._transition():
            if cause := self._liveness_locked().cause:
                raise cause
            # A thread-sensitive setup call can return after its awaiting task has timed out.
            if self._work_deadline is not None and monotonic() >= self._work_deadline:
                raise TimeoutError

    def _request_cancel_locked(self) -> None:
        if self._task is not None and not self._cancel_requested:
            with suppress(RuntimeError):  # The runner loop may already be closed.
                loop = self._task.get_loop()
                loop.call_soon_threadsafe(self._cancel_work, loop.time() + RUNNER_CLEANUP_SECONDS)
            self._cancel_requested = True

    def _shorten_backstop(self, cleanup: float) -> None:
        backstop = self._backstop
        if backstop is not None and cleanup < backstop.deadline:
            backstop.deadline = cleanup

    def _cancel_work(self, cleanup: float) -> None:
        # Runs on the runner loop. Share the deadline's single cancellation and protect teardown.
        work = self._work
        if work is not None and not work.expired():
            work.reschedule(asyncio.get_running_loop().time())
        self._shorten_backstop(cleanup)

    def _lose_locked(self, reason: StopReason) -> bool:
        if self._stopped is not None or self._frozen is not None:
            return False
        self._stopped = TurnStopped(reason)
        self._request_cancel_locked()
        return True

    def renewal_claim(self, began: float) -> TurnClaim:
        """A shorter bound is binding even if the database commits and loses its reply."""
        start = self.claim.turn.started_at
        assert start is not None
        floor = start + timedelta(seconds=began - self._started)

        def observe_deadline(deadline: datetime, remaining: timedelta) -> timedelta:
            remaining = max(timedelta(), min(remaining, deadline - floor))
            with self._lock:
                if self._frozen is None:
                    self._set_horizon_locked(began, remaining, committed=False)
            return remaining

        return replace(self.claim, observe_deadline=observe_deadline)

    def _set_horizon_locked(self, began: float, remaining: timedelta, *, committed: bool) -> None:
        horizon = began + remaining.total_seconds() - HORIZON_MARGIN_SECONDS
        if horizon < self._horizon:
            self._horizon = horizon
            if self._task is not None:
                with suppress(RuntimeError):
                    self._task.get_loop().call_soon_threadsafe(self._watchdog)
        elif committed:
            self._horizon = horizon

    def apply_renewal(self, result: Renewal | None, remaining: timedelta | None, *, began: float) -> None:
        """Only a witnessed renewal can advance the horizon. Expiry outlives frozen runner evidence."""
        if result is Renewal.EXPIRED:
            self.claim.observe_liveness(live=False)
        with self._transition():
            if self._frozen is not None or self._liveness_locked().cause:
                return
            if result is Renewal.RENEWED:
                assert remaining is not None
                self._set_horizon_locked(began, remaining, committed=True)
                self._liveness_locked()
            elif result is Renewal.STOP_REQUESTED:
                self._lose_locked("stop")
            elif result not in (None, Renewal.BUSY):
                self._lose_locked("lost")

    def _refuse_locked(self, reason: StopReason, *, withdraw: _Invocation | None = None) -> TurnStopped:
        if withdraw is not None:
            withdraw.state = _State.WITHDRAWN
        if cause := self._liveness_locked().cause:
            return cause
        self._lose_locked(reason)
        assert self._stopped is not None
        return self._stopped

    def _lose(self, reason: StopReason, *, withdraw: _Invocation | None = None) -> TurnStopped:
        with self._transition():
            return self._refuse_locked(reason, withdraw=withdraw)

    def _watchdog(self) -> None:
        with self._transition():
            if self._task is not None and not self._liveness_locked().cause:
                self._arm_locked()

    def _arm_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = asyncio.get_running_loop().call_later(self._horizon - monotonic(), self._watchdog)

    @contextmanager
    def _preserve_cause(self) -> Iterator[None]:
        """The timeouts deliver cancellation. Preserve the execution's first cause through unwinding."""
        try:
            yield
        except TimeoutError as error:
            with self._lock:
                stopped = self._stopped
            if stopped is not None:
                raise stopped from error
            raise

    @asynccontextmanager
    async def _work_scope(self, deadline: float) -> AsyncIterator[None]:
        try:
            with self._preserve_cause():
                async with asyncio.timeout(deadline - monotonic()) as work:
                    with self._transition():
                        if cause := self._liveness_locked().cause:
                            raise cause
                        self._work = work
                        self._work_deadline = deadline
                    yield
        finally:
            with self._lock:
                self._work = None
            self._shorten_backstop(asyncio.get_running_loop().time() + RUNNER_CLEANUP_SECONDS)

    @asynccontextmanager
    async def runner(self, deadline: float) -> AsyncIterator[AbstractAsyncContextManager[None]]:
        """Tie work to this execution so an interrupted sync bridge cannot settle ahead of it."""
        task = asyncio.current_task()
        assert task is not None
        with self._transition():
            if cause := self._liveness_locked().cause:
                raise cause
            if self._task is not None:
                raise self._refuse_locked("invalid")
            self._task = task
            self._runner_done.clear()
            self._arm_locked()
        try:
            # Work gets one cancellation. At the cleanup cutoff every subsequent await must also stop.
            with self._preserve_cause(), fail_after(deadline - monotonic() + RUNNER_CLEANUP_SECONDS) as backstop:
                self._backstop = backstop
                yield self._work_scope(deadline)
        finally:
            with self._lock:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
                self._backstop = None
                self._task = None
                self._runner_done.set()

    def record_usage(self, usage: Mapping[str, int]) -> None:
        """Keep confirmed counters independently of the provider until settlement."""
        with self._lock:
            if not self._ended:
                self._usage = dict(usage)

    def _require_open_locked(self) -> None:
        if self._closed:
            raise RuntimeError("Cannot emit to a closed journal.")
        if cause := self._liveness_locked().cause:
            raise cause

    def __call__(self, update: dict[str, Any]) -> None:
        with self._transition():
            self._require_open_locked()
        kind = update.get("sessionUpdate")
        ident = update.get("toolCallId")
        title = update.get("title")
        status = update.get("status")
        meta = update.get("_meta", {})
        try:
            if kind == "tool_call":
                if not (
                    _identifier(ident)
                    and _identifier(title)
                    and status == "pending"
                    and update.keys() <= _PROPOSAL_FIELDS
                ):
                    raise self._lose("invalid")
            elif kind == "tool_call_update":
                if not (
                    _identifier(ident)
                    and status in ("failed", "completed")
                    and update.keys() <= _RESULT_FIELDS
                    and isinstance(meta, dict)
                    and meta.keys() <= {PUBLIC_SOURCES_META, TOOL_OUTCOME_META}
                ):
                    raise self._lose("invalid")
            elif "toolCallId" in update:
                raise self._lose("invalid")
            stored = storable_json(update)
            # Generic progress payloads can normalize freely. An event's keys
            # and discriminators must describe exactly what we classified.
            if (
                not all(isinstance(key, str) for key in update)
                or (stored.keys() != update.keys() and not _TOOL_FIELDS.isdisjoint(stored))
                or stored.get("sessionUpdate") != kind
                or stored.get("status") != status
                or stored.get("toolCallId") != ident
                or (kind == "tool_call" and stored.get("title") != title)
                or (
                    kind == "tool_call_update"
                    and stored.get("_meta", {}).get(TOOL_OUTCOME_META) != meta.get(TOOL_OUTCOME_META)
                )
            ):
                raise self._lose("invalid")
            item = canonical_json(stored)
        except PERMANENT_DATA_ERRORS:
            logger.exception("Agent turn %s emitted an unstorable update.", self.claim.turn_id)
            raise self._lose("unsaved") from None
        with self._transition():
            self._require_open_locked()
            if kind in ("tool_call", "tool_call_update"):
                assert isinstance(ident, str)
                call = self._calls.get(ident)
                if call and call.state in (_State.SETTLED, _State.WITHDRAWN):
                    raise self._refuse_locked("invalid")
                if kind == "tool_call":
                    assert isinstance(title, str)
                    if call:
                        if call.title != title:
                            raise self._refuse_locked("invalid")
                        return
                    self._calls[ident] = _Invocation(title)
                else:
                    if call is None or (
                        status == "completed"
                        and call.state is not _State.DISPATCHED
                        and not (call.state is _State.ADMITTED and call.internal)
                    ):
                        raise self._refuse_locked("invalid")
                    call.state = _State.SETTLED
            self._pending.append(item)
            if self._flushing or monotonic() - self._last_flush < SESSION_UPDATE_FLUSH_SECONDS:
                return
            self._flushing = True
            start, items = self._stored, tuple(self._pending)
        self._flush(start, items)

    def open_call(self, call_id: str, *, title: str, raw_input: Any, internal: bool = False) -> ToolAdmission:
        """Bind a verified, newly committed position to the validated invocation."""
        try:
            if not _identifier(call_id) or not _identifier(title):
                raise self._lose("invalid")
            key = canonical_json(json_safe(raw_input))
            fields = {"toolCallId": call_id, "title": title, "rawInput": raw_input}
            proposal = _freeze({**fields, "sessionUpdate": "tool_call", "status": "pending"})
            opening = _freeze({**fields, "sessionUpdate": "tool_call_update", "status": "in_progress"})
        except PERMANENT_DATA_ERRORS:
            raise self._lose("unsaved") from None
        # get_autocommit can establish a connection, so read it before taking the local lock.
        try:
            owns = not connection.in_atomic_block and connection.get_autocommit()
        except OperationalError, InterfaceError:
            close_old_connections()
            raise self._lose("uncertain") from None
        with self._transition():
            if cause := self._liveness_locked().cause:
                raise cause
            if self._closed or self._flushing:
                raise RuntimeError("Cannot open a call on a closed or flushing journal.")
            if not owns:
                raise self._refuse_locked("invalid")
            call = self._calls.get(call_id)
            if call is None:
                self._calls[call_id] = call = _Invocation(title)
                self._pending.append(proposal)
            elif call.state is not _State.PROPOSED or call.title != title:
                raise self._refuse_locked("invalid")
            self._pending.append(opening)
            start, items = self._stored, tuple(self._pending)
            self._flushing = True
        if self._flush(start, items, opening=call_id) is None:
            raise self._lose("uncertain")
        reason = self._decide_fresh()
        with self._transition():
            if cause := self._liveness_locked().cause:
                raise cause
            if reason:
                raise self._refuse_locked(reason)
            if call.state is not _State.PROPOSED:
                raise self._refuse_locked("invalid")
            call.state = _State.ADMITTED
            call.key = key
            call.internal = internal
            call.handle = ToolAdmission(call_id)
            return call.handle

    def _decide_fresh(self) -> StopReason | None:
        """The governor can block. Read the exact claim last, including its database deadline."""
        claim = self.claim
        if claim.turn.governed:
            try:
                if claim.turn.governor_admits(lock=False) is not True:
                    return "revoked"
            except Exception:  # noqa: BLE001 - no decision is evidence of neither consent nor revocation
                logger.exception("Could not verify the governor for agent turn %s.", claim.turn_id)
                close_old_connections()
                return "uncertain"
        try:
            status = type(claim.turn).live_claim_status(claim)
        except OperationalError, InterfaceError:
            close_old_connections()
            return "uncertain"
        if status == TurnStatus.RUNNING:
            return None
        return "stop" if status == TurnStatus.STOPPING else "lost"

    def checkpoint(self) -> None:
        self.require_live()
        reason = self._decide_fresh()
        with self._transition():
            if cause := self._liveness_locked().cause:
                raise cause
            if reason:
                raise self._refuse_locked(reason)

    def dispatch(self, admission: ToolAdmission | None, *, call_id: str, tool: str, args: Mapping[str, Any]) -> None:
        try:
            if not _identifier(call_id) or not _identifier(tool):
                raise self._lose("invalid")
            key = canonical_json(json_safe(args))
        except PERMANENT_DATA_ERRORS:
            raise self._lose("invalid") from None
        with self._transition():
            call = self._calls.get(call_id)
            if cause := self._liveness_locked().cause:
                if call and call.state is _State.ADMITTED and admission is call.handle:
                    call.state = _State.PROPOSED
                raise cause
            if (
                admission is None
                or call is None
                or call.state is not _State.ADMITTED
                or call.handle is not admission
                or admission.call_id != call_id
                or call.title != tool
                or call.key != key
            ):
                raise self._refuse_locked("invalid")
        reason = self._decide_fresh()
        with self._transition():
            cause = self._liveness_locked().cause
            if call.state is not _State.ADMITTED:
                raise self._refuse_locked("invalid")
            if cause or reason:
                call.state = _State.PROPOSED
                raise cause or self._refuse_locked(reason or "lost")
            call.state = _State.DISPATCHED
            admission.dispatched = True

    def guard_mutation(self, *, admission: ToolAdmission) -> None:
        """Take only the turn lock, without waiting, until the caller commits the mutation."""
        with self._transition():
            call = self._calls.get(admission.call_id)
            cause = self._liveness_locked().cause
            if call is None or call.handle is not admission or call.state is not _State.DISPATCHED:
                raise cause or self._refuse_locked("invalid")
            if cause:
                raise self._refuse_locked(cause.reason, withdraw=call)
        model = type(self.claim.turn)
        try:
            status = (
                model._base_manager.select_for_update(of=row_lock_paths(model), no_key=True, nowait=True)
                .filter(self.claim.identity())
                .values_list("status", flat=True)
                .first()
            )
        except OperationalError as error:
            if is_lock_timeout(error):
                raise ToolError(TOOL_BUSY) from error
            raise
        live = model.claim_is_live(self.claim)
        with self._transition():
            cause = self._liveness_locked().cause
            if call.state is not _State.DISPATCHED:
                raise self._refuse_locked("invalid")
            if cause or status != TurnStatus.RUNNING or not live:
                raise self._refuse_locked("stop" if status == TurnStatus.STOPPING else "lost", withdraw=call)

    def _flush(self, start: int, items: tuple[str, ...], *, opening: str | None = None) -> JournalResult | None:
        began = monotonic()
        result = None
        try:
            result = type(self.claim.turn).append_journal(self.claim, JournalBatch(start, items), opening=opening)
        except OpeningCommitUnconfirmed:
            logger.warning("Agent turn %s opening commit was not confirmed.", self.claim.turn_id)
            raise self._lose("uncertain") from None
        except OperationalError, InterfaceError:
            close_old_connections()
        finally:
            with self._transition():
                self._flushing = False
                self._last_flush = monotonic()
                if result in (JournalResult.RUNNING, JournalResult.STOPPED):
                    del self._pending[: len(items)]
                    self._stored += len(items)
                if result is JournalResult.STOPPED:
                    self._lose_locked("stop")
                elif result is not None and result in _REJECTED:
                    self._pending.clear()
                    self._calls.clear()
                    self._lose_locked(_REJECTED[result])
                stopped = self._liveness_locked().cause
        _log_flush(self.claim, items, monotonic() - began, result)
        if stopped is not None:
            raise stopped
        return result

    def _finalize_locked(self) -> JournalBatch | None:
        self._closed = True
        if self._flushing:
            return None
        for ident, call in self._calls.items():
            if call.state in (_State.PROPOSED, _State.WITHDRAWN):
                self._pending.append(
                    canonical_json(
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": ident,
                            "status": "failed",
                            "rawOutput": TOOL_NOT_APPLIED,
                        }
                    )
                )
                call.state = _State.SETTLED
        return JournalBatch(self._stored, tuple(self._pending)) if self._pending else None

    def _end_locked(self) -> None:
        self._ended = True
        self._request_cancel_locked()

    def end(self) -> None:
        """Fence runner work immediately, keeping the first stop cause for settlement."""
        with self._lock:
            self._end_locked()

    abandon = end

    def finish(self, *, wait: float = RUNNER_EXIT_SECONDS, usage: dict[str, int] | None = None) -> Finish | None:
        """Confirm runner exit before freezing evidence. An unconfirmed exit leaves the claim for expiry."""
        with self._lock:
            self._end_locked()
            attached = self._task is not None
        if attached and not self._runner_done.wait(wait):
            return None
        with self._transition():
            if self._frozen is not None:
                return self._frozen
            self._liveness_locked(finishing=True)
            journal = self._finalize_locked()
            if self._flushing:
                self._lose_locked("unsaved")
            self._frozen = Finish(journal, self._stopped, (usage or self._usage).copy())
            if self._flushing:
                raise _JournalRace("Cannot race finalization against a journal flush.")
            return self._frozen


@independent_mutations()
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

    execution = TurnExecution(claim, started=started)
    deadline = started + task_time_budget().total_seconds()
    outcome: TurnOutcome | None = None
    stopped: TurnStopped | None = None
    approval_bound = False
    try:
        interrupted = False
        try:
            keeper.register(execution)
            with system_context(reason="agents.session.principal"):
                agent = session.agent
                approval_bound = agent.runtime_backend.inference_approval_role is not None
            with actor_context(claim.principal):
                runner = agent.runtime_backend.session_runner()
                execution.require_live()
                try:
                    outcome = runner.run_turn(
                        session,
                        claim.turn,
                        deferred_results=[],
                        emit=execution,
                        deadline=deadline,
                    )
                finally:
                    execution.end()
        except TurnStopped as error:
            stopped = error
        except TimeoutError, SoftTimeLimitExceeded:
            logger.warning("Agent turn %s exceeded its time limit.", claim.turn_id)
            outcome = TurnOutcome(kind="failed", error="The agent turn exceeded its time limit.")
        except asyncio.CancelledError:
            interrupted = True
            outcome = TurnOutcome(kind="failed", error=TURN_INTERRUPTED_MESSAGE)
        except Exception as error:  # noqa: BLE001 - runtime failures settle this turn without retry.
            if not approval_bound:
                logger.exception("Agent turn %s failed.", claim.turn_id)
            else:
                logger.warning("Approval-bound agent turn %s failed (%s).", claim.turn_id, type(error).__name__)
            outcome = TurnOutcome(kind="failed", error=TURN_RUNTIME_FAILURE_MESSAGE)

        try:
            finish = execution.finish(wait=RUNNER_EXIT_SECONDS, usage=outcome.usage if outcome is not None else None)
        except _JournalRace:
            logger.warning("Agent turn %s finished during a journal flush.", claim.turn_id)
            finish = execution.finish(wait=0)
        if finish is None:
            logger.warning(
                "Agent turn %s returned with its runner still attached. Leaving it for expiry.", claim.turn_id
            )
            return
        close_old_connections()
        stopped = finish.stopped or stopped
        if interrupted and stopped is None:
            logger.warning("Agent turn %s was interrupted.", claim.turn_id)
        if stopped is not None and stopped.reason == "lost":
            logger.info("Agent turn %s attempt %s lost its claim.", claim.turn_id, claim.attempt)
            return
        _settle(
            session,
            claim,
            outcome=outcome,
            stopped=stopped,
            journal=finish.journal,
            usage=finish.usage,
            until=deadline + TASK_SETTLEMENT_RESERVE_SECONDS,
        )
    finally:
        keeper.unregister(execution)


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
