"""Execute each claim once and retry only the persistence of its result.

The models own claim, append and settlement. A crashed or hard-limited worker
leaves its turn for expiry on control. No delivery reclaims that turn.
"""

from __future__ import annotations

import asyncio
import logging
import math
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
    JournalRecovery,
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
    TOOL_OUTCOME_UNKNOWN,
    TOOL_PAYLOAD_OMITTED,
    TURN_INTERRUPTED_MESSAGE,
    TURN_RUNTIME_FAILURE_MESSAGE,
    minimal_tool_update,
)
from angee.agents.runners import StopReason, ToolAdmission, TurnOutcome, TurnStopped
from angee.base.deadlines import bounded_effects
from angee.base.querysets import row_lock_paths
from angee.base.serialization import (
    canonical_json,
    canonical_json_sha256,
    json_bound_violation,
    json_safe,
    jsonb_text_size,
    storable_json,
)
from angee.base.transactions import database_timeout, is_lock_timeout
from angee.graphql.publishing import defer_broadcasts
from angee.jobs.timeouts import TASK_SETTLEMENT_RESERVE_SECONDS, defer_soft_time_limit, task_time_budget
from angee.mcp.graphql import independent_mutations

logger = logging.getLogger(__name__)

HORIZON_MARGIN_SECONDS = 1
RUNNER_CLEANUP_SECONDS = 5
RUNNER_EXIT_SECONDS = 15

SESSION_UPDATE_FLUSH_SECONDS = 1.0
"""Minimum interval for ordinary progress. Admission, tool results and capacity can force earlier saves."""

TURN_JOURNAL_MAX_BYTES = 4 * 1024 * 1024
"""PostgreSQL text bytes for stored updates, pending updates and reserved results."""
TURN_PROGRESS_MAX_BYTES = 2 * 1024 * 1024
"""Progress may use the journal up to this point. The rest is for tool records."""
TURN_PAYLOAD_MAX_BYTES = 3 * 1024 * 1024
"""Keep optional payloads up to this journal size, leaving the last MiB for evidence."""
TURN_EVENT_MAX_DEPTH = 256
"""Keep the existing 200-level tool output contract with headroom for storage and observation."""
TURN_EVENT_MAX_BYTES = 64 * 1024
"""Larger tool records keep their identity and status with an omitted payload."""
TURN_BATCH_MAX_BYTES = 512 * 1024
"""Maximum bytes per ordinary flush, including admission. Settlement commits the remaining suffix together."""
TURN_IDENTIFIER_MAX_BYTES = 1024
"""Reject call IDs and tool titles longer than this in jsonb text bytes."""

assert (
    TURN_EVENT_MAX_BYTES
    <= TURN_BATCH_MAX_BYTES
    <= TURN_PROGRESS_MAX_BYTES
    < TURN_PAYLOAD_MAX_BYTES
    < TURN_JOURNAL_MAX_BYTES
)

SETTLE_FIRST_PROBE_SECONDS = 1.0
"""Give settlement a bounded first attempt even after the local deadline."""

_REJECTED: dict[JournalResult, StopReason] = {
    JournalResult.LOST: "lost",
    JournalResult.DENIED: "denied",
    JournalResult.CONFLICT: "conflict",
    JournalResult.UNSAVED: "unsaved",
    JournalResult.INVALID: "invalid",
}


def _log_flush(claim: TurnClaim, batch: JournalBatch, size: int, duration: float, result: JournalResult | None) -> None:
    if journal_logger.isEnabledFor(logging.INFO):
        journal_logger.info(
            "Agent turn journal flush",
            extra={
                "turn": claim.turn_id,
                "attempt": claim.attempt,
                "items": len(batch.items),
                "bytes": size,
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
    reserve: int
    state: _State = _State.PROPOSED
    key: str | None = None
    handle: ToolAdmission | None = None
    internal: bool = False

    @property
    def can_complete(self) -> bool:
        return self.state is _State.DISPATCHED or (self.state is _State.ADMITTED and self.internal)


def _reservation_delta(proposal: _Invocation | None, result: _Invocation | None) -> int:
    """Create the proposal's reservation or release the result's reservation."""
    if proposal:
        return proposal.reserve
    return -result.reserve if result else 0


@dataclass(frozen=True, slots=True)
class _Write:
    """One emission or admission, including the call transition that must accompany its append."""

    records: tuple[tuple[str, int], ...]
    reduced: int = 0
    ident: str | None = None
    proposal: _Invocation | None = None
    result: _Invocation | None = None

    @property
    def size(self) -> int:
        return sum(size for _, size in self.records)

    @property
    def needed(self) -> int:
        return self.size + _reservation_delta(self.proposal, self.result)


@dataclass(frozen=True)
class Liveness:
    cause: TurnStopped | None
    first: bool


@dataclass(frozen=True)
class Finish:
    journal: JournalBatch | None
    stopped: TurnStopped | None
    usage: dict[str, int]
    rejection: JournalResult | None


_PROPOSAL_FIELDS = {"sessionUpdate", "toolCallId", "title", "status", "rawInput"}
_RESULT_FIELDS = {"sessionUpdate", "toolCallId", "status", "rawOutput", "_meta"}
_TOOL_FIELDS = _PROPOSAL_FIELDS | _RESULT_FIELDS


def _identifier(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= TURN_IDENTIFIER_MAX_BYTES
        and storable_json(value) == value
        and jsonb_text_size(value) <= TURN_IDENTIFIER_MAX_BYTES
    )


def _item_size(update: dict[str, Any]) -> int:
    """Each array item pays for one separator, including the brackets in place of the first."""
    return jsonb_text_size(update) + 2


def _closing(ident: str) -> dict[str, Any]:
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": ident,
        "status": "failed",
        "rawOutput": TOOL_NOT_APPLIED,
    }


def _reserve(ident: str) -> int:
    closing = _closing(ident)
    largest = {**closing, "status": "completed", "_meta": {TOOL_OUTCOME_META: TOOL_OUTCOME_UNKNOWN}}
    return max(_item_size(closing), _item_size(minimal_tool_update(largest)))


def _opening(call_id: str, title: str, raw_input: Any) -> dict[str, Any]:
    return {
        "sessionUpdate": "tool_call_update",
        "status": "in_progress",
        "toolCallId": call_id,
        "title": title,
        "rawInput": raw_input,
    }


# Each identifier's two JSON quotes are part of its bound.
_longest = "x" * (TURN_IDENTIFIER_MAX_BYTES - 2)
assert _item_size(_opening(_longest, _longest, TOOL_PAYLOAD_OMITTED)) <= TURN_EVENT_MAX_BYTES
del _longest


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
        self._pending: list[tuple[str, int]] = []
        self._pending_bytes = 0
        self._stored = claim.journal_start
        self._urgent_until = self._stored
        self._stored_bytes = sum(_item_size(item) for item in claim.turn.updates)
        self._reserved_bytes = 0
        self._minimal_only = False
        self._unconfirmed = False
        self._dropped_items = self._dropped_bytes = self._reduced_items = 0
        self._waiting: _Write | None = None
        self._flushing = False
        self._rejection: JournalResult | None = None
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
            with self._lock, defer_soft_time_limit():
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

    def interrupt(self, reason: StopReason) -> None:
        """Cancel runner work from another thread, preserving the first cause and frozen evidence."""
        self._lose(reason)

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
        with self._lock, defer_soft_time_limit():
            if not self._ended:
                self._usage = dict(usage)

    def _require_open_locked(self) -> None:
        if self._closed:
            raise RuntimeError("Cannot emit to a closed journal.")
        if cause := self._liveness_locked().cause:
            raise cause

    def _used_locked(self) -> int:
        # During a pre-flush, another emitter must not spend the waiting record's
        # capacity or rely on a result releasing its reservation early.
        held = max(0, self._waiting.needed) if self._waiting else 0
        return self._stored_bytes + self._pending_bytes + self._reserved_bytes + held

    def _append_locked(self, write: _Write) -> None:
        """Apply the reservation and call transition together with the retained records."""
        self._reserved_bytes += _reservation_delta(write.proposal, write.result)
        if write.proposal:
            assert write.ident is not None
            self._calls[write.ident] = write.proposal
        self._pending_bytes += write.size
        self._reduced_items += write.reduced
        self._pending.extend(write.records)
        if write.result:
            write.result.state = _State.SETTLED
            write.result.reserve = 0
            # The writer can be saving an earlier prefix. Only confirmation through this offset clears urgency.
            self._urgent_until = self._stored + len(self._pending)

    def _freeze_locked(
        self,
        events: list[tuple[dict[str, Any], int]],
        *,
        unsafe: bool,
        proposal: _Invocation | None = None,
        result: _Invocation | None = None,
    ) -> _Write:
        """Choose the retained tool records together before freezing any payload."""
        ident = events[0][0]["toolCallId"]
        reduced = 0
        for index, (event, size) in enumerate(events):
            if size > TURN_EVENT_MAX_BYTES:
                event["rawInput" if "title" in event else "rawOutput"] = TOOL_PAYLOAD_OMITTED
                size = _item_size(event)
                events[index] = event, size
                reduced += 1
                # A result may still carry more public sources than one record can hold.
                unsafe |= size > TURN_EVENT_MAX_BYTES

        need = sum(size for _, size in events) + _reservation_delta(proposal, result)
        if not unsafe and self._used_locked() + need > min(TURN_PAYLOAD_MAX_BYTES, TURN_JOURNAL_MAX_BYTES):
            self._minimal_only = True
        if unsafe or self._minimal_only:
            for index, (event, _) in enumerate(events):
                event = minimal_tool_update(event)
                events[index] = event, _item_size(event)
            reduced = len(events)
        records = tuple((canonical_json(event), size) for event, size in events)
        return _Write(records, reduced=reduced, ident=ident, proposal=proposal, result=result)

    def _queue_locked(self, write: _Write, *, admission: bool = False) -> None:
        """Defer a write that needs a pre-flush. Concurrent essential records join pending."""
        need = write.needed if admission else write.size
        if not self._flushing and self._pending and self._pending_bytes + need > TURN_BATCH_MAX_BYTES:
            self._waiting = write
        else:
            self._append_locked(write)

    def __call__(self, update: dict[str, Any]) -> None:
        with self._transition():
            self._require_open_locked()
        self._emit(update)

    def recover_result(self, update: dict[str, Any], *, admission: ToolAdmission) -> None:
        """Recover only confirmed returns, never a proposal, dispatch or second closing."""
        if update.get("sessionUpdate") == "tool_call_update":
            self._emit(update, recovering=admission)

    def _emit(self, update: dict[str, Any], *, recovering: ToolAdmission | None = None) -> None:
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
                    and (TOOL_OUTCOME_META not in meta or meta[TOOL_OUTCOME_META] == TOOL_OUTCOME_UNKNOWN)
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
            size = _item_size(stored)
            unsafe = json_bound_violation(stored, depth=TURN_EVENT_MAX_DEPTH) is not None
        except PERMANENT_DATA_ERRORS:
            logger.exception("Agent turn %s emitted an unstorable update.", self.claim.turn_id)
            raise self._lose("unsaved") from None
        with bounded_effects(math.inf), defer_broadcasts(), defer_soft_time_limit():
            with self._transition():
                if recovering is not None:
                    call = self._calls.get(ident) if isinstance(ident, str) else None
                    if self._closed or call is None or call.handle is not recovering or not call.can_complete:
                        return
                    if self._waiting and self._waiting.ident == ident:
                        return
                else:
                    self._require_open_locked()
                proposal = result = None
                if kind in ("tool_call", "tool_call_update"):
                    assert isinstance(ident, str)
                    call = self._calls.get(ident)
                    if self._waiting and self._waiting.ident == ident:
                        if kind != "tool_call" or self._waiting.result:
                            raise self._refuse_locked("invalid")
                        call = self._waiting.proposal or call
                    if call and call.state in (_State.SETTLED, _State.WITHDRAWN):
                        raise self._refuse_locked("invalid")
                    if kind == "tool_call":
                        assert isinstance(title, str)
                        if call:
                            if call.title != title:
                                raise self._refuse_locked("invalid")
                            return
                        proposal = _Invocation(title, _reserve(ident))
                    else:
                        if call is None or (status == "completed" and not call.can_complete):
                            raise self._refuse_locked("invalid")
                        result = call
                    write = self._freeze_locked([(stored, size)], unsafe=unsafe, proposal=proposal, result=result)
                    if proposal and self._used_locked() + write.needed > TURN_JOURNAL_MAX_BYTES:
                        raise self._refuse_locked("unsaved")
                elif (
                    unsafe
                    or size > TURN_EVENT_MAX_BYTES
                    or self._used_locked() + size > TURN_PROGRESS_MAX_BYTES
                    or (self._flushing and self._pending_bytes + size > TURN_BATCH_MAX_BYTES)
                ):
                    self._dropped_items += 1
                    self._dropped_bytes += size
                    return
                else:
                    write = _Write(((canonical_json(stored), size),))
                # Keep even a full batch pending during back-off. A capacity pre-flush would retry early.
                within_interval = monotonic() - self._last_flush < SESSION_UPDATE_FLUSH_SECONDS
                if recovering is not None or (self._unconfirmed and within_interval):
                    self._append_locked(write)
                    return
                self._queue_locked(write)
                if self._flushing or (self._waiting is None and self._stored >= self._urgent_until and within_interval):
                    return
                batch, size = self._prefix_locked()
            self._flush(batch, size)

    def open_call(self, call_id: str, *, title: str, raw_input: Any, internal: bool = False) -> ToolAdmission:
        """Bind a verified, newly committed position to the validated invocation."""
        try:
            if not _identifier(call_id) or not _identifier(title):
                raise self._lose("invalid")
            key = canonical_json_sha256(json_safe(raw_input))
            payload = storable_json(raw_input)
            payload_size = jsonb_text_size(payload)
            unsafe = json_bound_violation(payload, depth=TURN_EVENT_MAX_DEPTH - 1) is not None
        except PERMANENT_DATA_ERRORS:
            raise self._lose("unsaved") from None
        # get_autocommit can establish a connection, so read it before taking the local lock.
        try:
            owns = not connection.in_atomic_block and connection.get_autocommit()
        except OperationalError, InterfaceError:
            close_old_connections()
            raise self._lose("uncertain") from None
        with bounded_effects(math.inf), defer_broadcasts(), defer_soft_time_limit():
            with self._transition():
                if cause := self._liveness_locked().cause:
                    raise cause
                if self._closed or self._flushing:
                    raise RuntimeError("Cannot open a call on a closed or flushing journal.")
                if not owns:
                    raise self._refuse_locked("invalid")
                call = self._calls.get(call_id)
                opening = _opening(call_id, title, None)
                envelopes = [opening]
                new = None
                if call is None:
                    new = call = _Invocation(title, _reserve(call_id))
                    envelopes.insert(0, {**opening, "sessionUpdate": "tool_call", "status": "pending"})
                elif call.state is not _State.PROPOSED or call.title != title:
                    raise self._refuse_locked("invalid")
                # Measure the detached argument once. Only the small envelopes differ.
                events = []
                for event in envelopes:
                    size = _item_size(event) - jsonb_text_size(None) + payload_size
                    event["rawInput"] = payload
                    events.append((event, size))
                write = self._freeze_locked(events, unsafe=unsafe, proposal=new)
                if self._used_locked() + write.needed > TURN_JOURNAL_MAX_BYTES or write.size > TURN_BATCH_MAX_BYTES:
                    raise self._refuse_locked("unsaved")
                self._queue_locked(write, admission=True)
                batch, size = self._prefix_locked()
            self._flush(batch, size, opening=call_id)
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
            key = canonical_json_sha256(json_safe(args))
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
            if cause or reason or self._unconfirmed:
                call.state = _State.PROPOSED
                raise cause or self._refuse_locked(reason or "uncertain")
            call.state = _State.DISPATCHED
            call.key = None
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

    def _prefix_locked(self) -> tuple[JournalBatch, int]:
        """Own the longest bounded prefix. Concurrent tool records can span several batches."""
        self._flushing = True
        size = self._pending_bytes
        count = len(self._pending)
        if size > TURN_BATCH_MAX_BYTES:
            size = count = 0
            for _, amount in self._pending:
                if size + amount > TURN_BATCH_MAX_BYTES:
                    break
                size += amount
                count += 1
        assert count
        return JournalBatch(self._stored, tuple(item for item, _ in self._pending[:count])), size

    def _flush(self, batch: JournalBatch, size: int, *, opening: str | None = None) -> None:
        """Keep ownership through capacity pre-flushes, admission and all queued results."""
        while True:
            began = monotonic()
            result = None
            following = None
            # Only this owner changes _waiting. An opening must end its own strict batch.
            admit = opening if self._waiting is None else None
            try:
                result = type(self.claim.turn).append_journal(self.claim, batch, opening=admit)
            except OpeningCommitUnconfirmed:
                logger.warning("Agent turn %s opening commit was not confirmed.", self.claim.turn_id)
            except OperationalError, InterfaceError:
                close_old_connections()
            finally:
                with self._transition():
                    self._flushing = False
                    self._last_flush = monotonic()
                    waiting, self._waiting = self._waiting, None
                    if result in (JournalResult.RUNNING, JournalResult.STOPPED):
                        count = len(batch.items)
                        del self._pending[:count]
                        self._unconfirmed = False
                        self._pending_bytes -= size
                        self._stored += count
                        self._stored_bytes += size
                        if admit is not None:
                            opening = None  # Results that joined the strict write get ordinary batches.
                        if result is JournalResult.STOPPED:
                            self._lose_locked("stop")
                    elif result is not None:
                        # The runner may already be stopping when the database rejects this batch.
                        self._rejection = result
                        # Keep unsaved tool evidence for isolation during settlement.
                        if result is not JournalResult.UNSAVED or not self._calls:
                            self._pending.clear()
                            self._calls.clear()
                            self._pending_bytes = self._reserved_bytes = 0
                            waiting = None
                        self._lose_locked(_REJECTED[result])
                    elif opening is not None:
                        self._rejection = JournalResult.UNSAVED
                        self._lose_locked("uncertain")
                    else:
                        # Ordinary writes retry. Until then even a previously
                        # admitted tool must not dispatch across an unverified prefix.
                        self._unconfirmed = True
                    stopped = self._liveness_locked().cause
                    if waiting is not None:
                        if stopped is not None or result is None:
                            # Settlement must retain a confirmed result even on a lost acknowledgement.
                            # An admission that never got this far has no opening to record.
                            if opening is None:
                                self._append_locked(waiting)
                        else:
                            self._queue_locked(waiting, admission=opening is not None)
                    if (
                        stopped is None
                        and result is JournalResult.RUNNING
                        and (self._waiting is not None or opening is not None or self._stored < self._urgent_until)
                    ):
                        following = self._prefix_locked()
            _log_flush(self.claim, batch, size, monotonic() - began, result)
            if stopped is not None:
                raise stopped
            if following is None:
                return
            batch, size = following

    def _finalize_locked(self, usage: dict[str, int] | None) -> dict[str, int]:
        """Freeze the settlement and its log counters together after runner exit."""
        self._liveness_locked(finishing=True)
        self._closed = True
        journal = None
        if self._flushing:
            self._rejection = JournalResult.UNSAVED
            self._lose_locked("unsaved")
        else:
            for ident, call in self._calls.items():
                if call.reserve and call.state in (_State.PROPOSED, _State.WITHDRAWN):
                    closing = _closing(ident)
                    record = canonical_json(closing), _item_size(closing)
                    self._append_locked(_Write((record,), result=call))
            if self._pending:
                journal = JournalBatch(self._stored, tuple(item for item, _ in self._pending))
        self._frozen = Finish(journal, self._stopped, (usage or self._usage).copy(), self._rejection)
        return {
            "turn": self.claim.turn_id,
            "attempt": self.claim.attempt,
            "acknowledged_bytes": self._stored_bytes,
            "frozen_bytes": self._pending_bytes if journal else 0,
            "dropped_items": self._dropped_items,
            "dropped_bytes": self._dropped_bytes,
            "reduced_items": self._reduced_items,
        }

    def _end_locked(self) -> None:
        self._ended = True
        self._request_cancel_locked()

    def end(self) -> None:
        """Fence runner work immediately, keeping the first stop cause for settlement."""
        with self._lock, defer_soft_time_limit():
            self._end_locked()

    abandon = end

    def finish(self, *, wait: float = RUNNER_EXIT_SECONDS, usage: dict[str, int] | None = None) -> Finish | None:
        """Confirm runner exit before freezing evidence. An unconfirmed exit leaves the claim for expiry."""
        measurements = None
        try:
            while True:
                with self._transition():
                    if self._frozen is not None:
                        return self._frozen
                    self._end_locked()
                    if self._task is None:
                        measurements = self._finalize_locked(usage)
                        if self._flushing:
                            raise _JournalRace("Cannot race finalization against a journal flush.")
                        return self._frozen
                # The fence precludes reattachment. Only runner exit can set this event.
                if not self._runner_done.wait(wait):
                    return None
        finally:
            if measurements is not None:
                journal_logger.info("Agent turn journal bounds", extra=measurements)


def _timed_out(claim: TurnClaim) -> TurnOutcome:
    logger.warning("Agent turn %s exceeded its time limit.", claim.turn_id)
    return TurnOutcome(kind="failed", error="The agent turn exceeded its time limit.")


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
            outcome = _timed_out(claim)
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
            finish = execution._frozen
        except SoftTimeLimitExceeded:
            outcome = _timed_out(claim)
            finish = execution._frozen
        if finish is None:
            logger.warning(
                "Agent turn %s returned with its runner still attached. Leaving it for expiry.", claim.turn_id
            )
            return
        close_old_connections()
        stopped = finish.stopped or stopped
        if interrupted and stopped is None:
            logger.warning("Agent turn %s was interrupted.", claim.turn_id)
        if finish.rejection is JournalResult.LOST or (stopped is not None and stopped.reason == "lost"):
            logger.info("Agent turn %s attempt %s lost its claim.", claim.turn_id, claim.attempt)
            return
        _settle(
            session,
            claim,
            outcome=outcome,
            stopped=stopped,
            journal=finish.journal,
            rejection=finish.rejection,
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
    recovery: JournalRecovery | None,
    rejection: JournalResult | None,
) -> SettleResult:
    """Return after one settlement transaction and its commit callbacks."""

    with transaction.atomic():
        with (
            database_timeout(timedelta(seconds=min(remaining, 5.0)), setting="statement_timeout"),
            database_timeout(timedelta(seconds=min(remaining, 2.0)), setting="lock_timeout"),
            transaction.atomic(),
        ):
            return session.settle_turn(
                claim, outcome, stopped=stopped, journal=journal, usage=usage, recovery=recovery, rejection=rejection
            )


def _settle(
    session: AgentSession,
    claim: TurnClaim,
    *,
    outcome: TurnOutcome | None,
    stopped: TurnStopped | None,
    journal: JournalBatch | None,
    usage: Mapping[str, int],
    until: float,
    rejection: JournalResult | None = None,
) -> None:
    """Retry persistence within the reserve. Isolate rejected content from prior confirmed results."""

    recovery = None
    delay = 0.1
    while True:
        remaining = max(until - monotonic(), SETTLE_FIRST_PROBE_SECONDS)
        try:
            result = _settle_once(
                session,
                claim,
                outcome=outcome,
                stopped=stopped,
                journal=journal,
                usage=usage,
                remaining=remaining,
                recovery=recovery,
                rejection=rejection,
            )
            if result is SettleResult.REFUSED:
                _log_settle(claim, result, content=False)
            return
        except PERMANENT_DATA_ERRORS:
            if recovery is not None and journal is None:
                raise
            logger.exception(
                "Agent turn %s attempt %s: settlement content is not storable.", claim.turn_id, claim.attempt
            )
            if recovery is not None or monotonic() >= until:
                journal = None
            recovery = JournalRecovery(until, TURN_JOURNAL_MAX_BYTES)
            usage = {
                key: value
                for key, value in usage.items()
                if isinstance(key, str) and type(value) is int and storable_json(key) == key
            }
            outcome = None
            rejection = rejection or JournalResult.UNSAVED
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
