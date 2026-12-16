"""Renew registered turns and observe Stop on one connection per Celery execution process."""

from __future__ import annotations

import logging
import os
import threading
from collections import Counter
from contextvars import Context
from dataclasses import dataclass
from itertools import batched
from time import monotonic
from typing import TYPE_CHECKING

from celery.exceptions import SoftTimeLimitExceeded
from django.db import DatabaseError, InterfaceError, connection
from rebac import system_context

from angee.agents.models import LEASE_REASON, TURN_LEASE_BATCH, TURN_STOP_POLL_TIMEOUT, Renewal
from angee.base.transactions import is_connection_lost
from angee.jobs import drain

if TYPE_CHECKING:
    from angee.agents.runners import StopReason
    from angee.agents.sessions import TurnExecution

TURN_LEASE_RENEW_SECONDS = 5
TURN_LEASE_BUSY_RETRY_SECONDS = 1
TURN_STOP_POLL_SECONDS = 1
# Allow setup time and leave scheduling slack for the last poll before a five-second renewal.
TURN_STOP_POLL_BUDGET = TURN_STOP_POLL_TIMEOUT.total_seconds() + 0.4
logger = logging.getLogger("angee.agents.lease")


def _close_lost_connection(error: Exception) -> None:
    if isinstance(error, DatabaseError | InterfaceError) and is_connection_lost(error):
        connection.close()


def _interrupt(execution: TurnExecution, reason: StopReason) -> None:
    try:
        execution.interrupt(reason)
    except Exception:  # noqa: BLE001 - keep interrupting the remaining runners
        logger.exception("Could not interrupt turn %s attempt %s.", *execution.claim.key)


@dataclass
class _Round:
    claims: int
    renewed: int = 0
    busy: int = 0
    lost: int = 0
    failed_batches: int = 0
    duration_ms: float = 0


class TurnKeeper:
    """Worker signals enable renewal. Only a registered turn starts the daemon."""

    def __init__(
        self,
        *,
        renew: float = TURN_LEASE_RENEW_SECONDS,
        busy_retry: float = TURN_LEASE_BUSY_RETRY_SECONDS,
    ) -> None:
        self.renew = renew
        self.busy_retry = busy_retry
        self.enabled = False
        self.reset()

    def reset(self) -> None:
        """Forget inherited thread state after fork without touching any parent connection."""
        self.lock = threading.Lock()
        self.doorbell = threading.Event()
        self.thread: threading.Thread | None = None
        self.executions: dict[tuple[int, int], TurnExecution] = {}
        self._draining = False
        self._closing = False
        self._due: float | None = None
        self._poll_due = 0.0
        self._poll_failures = 0
        self._poll_summary_due = 0.0
        self._busy: dict[tuple[int, int], int] = {}
        self._reset_summary()

    def enable(self) -> None:
        with self.lock:
            self.enabled = True

    def drain(self) -> None:
        """Interrupt active runners without retiring their leases before settlement."""
        with self.lock:
            self._draining = True
            snapshot = tuple(self.executions.values())
        for execution in snapshot:
            _interrupt(execution, "shutdown")

    def register(self, execution: TurnExecution) -> None:
        key = execution.claim.key
        with self.lock:
            if key in self.executions:
                raise RuntimeError("Turn attempt already registered.")
            first = not self.executions
            self.executions[key] = execution
            try:
                if self.enabled and (self.thread is None or not self.thread.is_alive()):
                    self._closing = False
                    self.thread = threading.Thread(
                        target=self._run,
                        name="angee-turn-keeper",
                        daemon=True,
                        context=Context(),
                    )
                    self.thread.start()
            except BaseException:
                del self.executions[key]
                if self.thread is not None and not self.thread.is_alive():
                    self.thread = None
                raise
            if first:
                now = monotonic()
                self._due = now + self.renew
                self._poll_due = now + TURN_STOP_POLL_SECONDS
                self.doorbell.set()
            interrupt = self._draining or drain.draining()
        if interrupt:
            execution.interrupt("shutdown")

    def _remove(self, execution: TurnExecution) -> None:
        """Retire exactly this registration, including a confirmed expiry before settlement."""
        key = execution.claim.key
        with self.lock:
            if self.executions.get(key) is execution:
                del self.executions[key]
            # A soft limit can land between deletion and the last wakeup.
            if not self.executions:
                self._due = None
                self.doorbell.set()

    def unregister(self, execution: TurnExecution) -> None:
        try:
            self._remove(execution)
            execution.abandon()
        except SoftTimeLimitExceeded:
            self._remove(execution)
            execution.abandon()
            raise

    def wake(self) -> None:
        """Request an immediate round, even when another round is in flight."""
        with self.lock:
            if self.executions:
                self._due = 0
                self.doorbell.set()

    def close(self) -> None:
        """Join a test daemon. Warm worker shutdown leaves renewal running."""
        with self.lock:
            self._closing = True
            self.doorbell.set()
            thread = self.thread
        if thread:
            thread.join(timeout=5)

    def _run(self) -> None:
        # Thread.start() may have been interrupted before bootstrap signalled readiness.
        with self.lock:
            if self.thread is not threading.current_thread():
                return
        try:
            self._reset_summary()
            entered = False
            while True:
                try:
                    with system_context(reason=LEASE_REASON):
                        entered = True
                        self._serve()
                        return
                except Exception:
                    if entered:
                        raise
                    logger.exception("Could not enter the turn lease scope.")
                    connection.close()
                    with self.lock:
                        if self._closing:
                            return
                        self.doorbell.clear()
                        delay = self.renew if self.executions else None
                    self.doorbell.wait(delay)
        except BaseException:
            logger.exception("Turn lease keeper terminated unexpectedly.")
            raise
        finally:
            connection.close()

    def _serve(self) -> None:
        while True:
            poll: tuple[TurnExecution, ...] = ()
            with self.lock:
                if self._closing:
                    return
                self.doorbell.clear()
                idle = not self.executions
                due = self._due
                now = monotonic()
                if not idle:
                    if due is None or due <= now:
                        # Renewal itself observes Stop, including on a busy retry or wake().
                        self._due = due = None
                        self._poll_due = now + TURN_STOP_POLL_SECONDS
                    elif self._poll_due <= now:
                        self._poll_due = now + TURN_STOP_POLL_SECONDS
                        if due - now >= TURN_STOP_POLL_BUDGET:
                            poll = tuple(self.executions.values())
                    if due is not None:
                        due = min(due, self._poll_due)
            if idle:
                connection.close()
                self.doorbell.wait()
            elif poll:
                self._poll(poll)
            elif due is not None:
                self.doorbell.wait(max(0, due - monotonic()))
            else:
                delay = self.busy_retry if self.round().busy else self.renew
                with self.lock:
                    # A wake or a new first registration during I/O already set the next time.
                    if self.executions and self._due is None:
                        self._due = monotonic() + delay

    def _poll(self, snapshot: tuple[TurnExecution, ...]) -> None:
        """Notify only the sampled registrations, even if a key was reused during the read."""
        try:
            claims = [execution.claim for execution in snapshot]
            stopped = type(claims[0].turn).stop_requests(claims)
        except Exception as error:  # noqa: BLE001 - leave renewal running after a failed read
            _close_lost_connection(error)
            self._poll_failures += 1
            now = monotonic()
            if self._poll_failures == 1:
                logger.exception("Turn Stop poll failed.")
            elif now < self._poll_summary_due:
                return
            else:
                logger.warning("Turn Stop poll still failing.", extra={"poll_failures": self._poll_failures})
            self._poll_summary_due = now + self.renew
            return
        self._poll_failures = 0
        for execution in snapshot:
            if execution.claim.key in stopped:
                _interrupt(execution, "stop")

    def round(self) -> _Round:
        """Renew a snapshot, including attempts still settling. Isolate batch and notification failures."""
        with self.lock:
            snapshot = tuple(self.executions.values())
        started = monotonic()
        record = _Round(len(snapshot))
        streaks = {}
        for batch in batched(snapshot, TURN_LEASE_BATCH):
            began = monotonic()
            try:
                claims = [item.renewal_claim(began) for item in batch if not item.claim.expired]
                results = type(claims[0].turn).renew_claims(claims) if claims else {}
            except Exception as error:  # noqa: BLE001 - an unconfirmed batch never advances a horizon
                record.failed_batches += 1
                _close_lost_connection(error)
                logger.exception("Turn lease renewal failed.")
                results = {}
            for execution in batch:
                key = execution.claim.key
                result, remaining = results.get(key, (None, None))
                if execution.claim.expired:
                    self._remove(execution)
                if result is Renewal.RENEWED:
                    record.renewed += 1
                elif result is Renewal.BUSY:
                    record.busy += 1
                    streaks[key] = self._busy.get(key, 0) + 1
                elif result is not None:
                    record.lost += 1
                    self._losses[result.value] += 1
                try:
                    execution.apply_renewal(result, remaining, began=began)
                except Exception:  # noqa: BLE001 - one runner cannot stop the process's renewals
                    logger.exception("Could not deliver a turn lease result to turn %s attempt %s.", *key)
        self._busy = streaks
        record.duration_ms = (monotonic() - started) * 1000
        self._measure(record)
        return record

    def _reset_summary(self) -> None:
        self._since = monotonic()
        self._rounds = 0
        self._total_ms = self._max_ms = 0.0
        self._max_busy = 0
        self._losses: Counter[str] = Counter()

    def _measure(self, record: _Round) -> None:
        if record.failed_batches or record.duration_ms > 1000:
            logger.info("Agent turn lease round", extra=vars(record))
        self._rounds += 1
        self._total_ms += record.duration_ms
        self._max_ms = max(self._max_ms, record.duration_ms)
        self._max_busy = max(self._max_busy, max(self._busy.values(), default=0))
        if monotonic() - self._since >= 60:
            logger.info(
                "Agent turn lease summary",
                extra={
                    "rounds": self._rounds,
                    "max_busy_streak": self._max_busy,
                    "losses": dict(self._losses),
                    "max_round_ms": self._max_ms,
                    "mean_round_ms": self._total_ms / self._rounds,
                },
            )
            self._reset_summary()


keeper = TurnKeeper()
os.register_at_fork(after_in_child=keeper.reset)
