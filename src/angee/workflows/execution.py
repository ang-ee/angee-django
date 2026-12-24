"""Run-locked workflow execution and recovery across queryset transition owners."""

from __future__ import annotations

import logging
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.db.models.functions import Now
from rebac import SubjectRef, actor_context, generic_target, system_context
from rebac.actors import is_sudo

from angee.base.exceptions import exception_text
from angee.base.permissions import ensure_evaluator_scope
from angee.base.signals import publish_change
from angee.base.transactions import RETRYABLE_SQLSTATES, sqlstate
from angee.provenance.context import changeset
from angee.provenance.evidence import EvidenceReference, ReferenceAdmissionDenied, readable_records
from angee.workflows.context import StepContext
from angee.workflows.scheduling import ExecutionLimits, get_scheduler
from angee.workflows.states import RecordOperation, StepRunStatus
from angee.workflows.steps import AttemptInterrupted, AttemptRecord, Fail, Retryable, StepMode, Superseded
from angee.workflows.transactions import (
    RECOVERY_LOCK_TIMEOUT,
    RETRYABLE_REASONS,
    database_timeout,
    isolate_failure,
    recovery_deadline,
    recovery_expired,
)

logger = logging.getLogger(__name__)
RECOVERY_SECONDS = 10
"""Stop starting recovery work ten seconds into a tick so overdue delivery gets a turn."""

FENCE_FIRST_PROBE = 1.0
"""Minimum seconds for settlement's first database check, even if the local budget ran out."""

TICK_CANDIDATE_LIMIT = 1000
"""Each tick action examines at most 1,000 candidates, including busy runs.

One wide map of 1,000 waiting items fits in a sweep. A locked early candidate
cannot hide later items within this bound; each is independently rechecked.
"""


class WorkflowExecutor:
    """Compose run locks, actor-scoped bodies and conditional row transitions."""

    stopping = threading.Event()

    @property
    def run_model(self) -> Any:
        return apps.get_model("workflows", "WorkflowRun")

    @property
    def step_model(self) -> Any:
        return apps.get_model("workflows", "StepRun")

    def advance(
        self,
        run: Any,
        step_run: Any = None,
        settlement: AttemptRecord | None = None,
        *,
        records: list[Any] | None = None,
        limits: ExecutionLimits | None = None,
    ) -> None:
        """Advance a locked run, classifying a failure for the run to record durably.

        The caller holds the run lock. A lost fence, a retryable database error, or
        a database error settling an IO attempt escapes to roll back the caller's
        transaction; every other failure becomes the run's, its body writes kept.
        """
        if limits is None:
            limits = get_scheduler().execution_limits()
        try:
            run.advance(step_run, settlement, records=records)
        except Superseded:
            raise
        except Exception as failure:
            if isinstance(failure, OperationalError) and (
                sqlstate(failure) in RETRYABLE_SQLSTATES or step_run is not None and step_run.step.mode == StepMode.IO
            ):
                raise
            logger.exception("Workflow run %s failed during advancement.", run.pk)
            # An advancement failure fails the run; it never schedules a step retry.
            run.fail_advance(step_run, settlement, replace(self._failure(failure, limits), retryable=False))

    def execute(self, step_run_id: int, *, limits: ExecutionLimits | None = None) -> bool:
        """Execute a ready identifier, handing a busy run its delivery back once."""
        scheduler = None
        if limits is None:
            scheduler = get_scheduler()
            limits = scheduler.execution_limits()
        executed = self._execute(step_run_id, limits)
        if executed is None:
            (scheduler or get_scheduler()).return_delivery(step_run_id)
            executed = self._execute(step_run_id, limits)
        return bool(executed)

    def _execute(self, step_run_id: int, limits: ExecutionLimits) -> bool | None:
        """Claim once; return None when the run is held by another transaction."""
        run_id = (
            self.step_model.system_queryset()
            .filter(
                pk=step_run_id,
                status=StepRunStatus.READY,
            )
            .values_list("run_id", flat=True)
            .first()
        )
        if run_id is None:
            return False
        try:
            with self.run_model.objects.select_related("version", "run_as").lock_run(run_id, skip_locked=True) as run:
                if run is None:
                    return None
                if run.is_terminal:
                    return False
                step_run = None
                ctx = None
                try:
                    with system_context(reason="workflows.claim"):
                        step_run = self.step_model.objects.filter(pk=step_run_id).lock_if_supported(no_key=True).get()
                        step_run.run = run
                        attempt = self.step_model.objects.claim(step_run, limits=limits)
                        if attempt is None:
                            return False
                        horizon = self._horizon(step_run)
                        step = step_run.step
                        actor = run.run_as
                        node = run.version.definition.node(step_run.node_key)
                    ctx = StepContext(
                        run=run,
                        step_run=step_run,
                        step=step,
                        attempt=attempt,
                        actor=actor,
                        input=step.parse_input(step_run.input),
                        config=step.parse_config(node.config),
                        now=attempt.started_at,
                        horizon=horizon,
                        runner=self,
                        _io_deadline_cap=attempt.started_at + limits.io_budget,
                    )
                    if step.mode == StepMode.DATABASE:
                        settlement = self._run_body(ctx, limits)
                    else:
                        # The run lock owns this claim transaction. Leave it before
                        # any IO body executes.
                        settlement = None
                except Superseded:
                    raise
                except Exception as failure:
                    if step_run is None:
                        raise
                    settlement = self._failure(failure, limits)
                if settlement is None:
                    with isolate_failure("run change publication"):
                        publish_change(run, action="update", update_fields=None)
                if settlement is not None:
                    if ctx is not None:
                        settlement = replace(settlement, notes=tuple(ctx.pending_notes))
                    self.advance(
                        run,
                        step_run,
                        settlement,
                        records=ctx.pending_records if ctx is not None else None,
                        limits=limits,
                    )
            if settlement is None:
                assert ctx is not None
                if connection.in_atomic_block:
                    raise RuntimeError("An IO step cannot execute inside an enclosing transaction.")
                return self._settle_io(ctx, self._run_body(ctx, limits), limits)
            return True
        except Superseded:
            return False

    @staticmethod
    def _failure(failure: Exception, limits: ExecutionLimits) -> AttemptRecord:
        """Classify a handled failure for its attempt.

        The step keeps the resolved message; the attempt's diagnostic error names
        each exception type along its cause chain, and its stacktrace keeps the trace.
        """
        if isinstance(failure, AttemptInterrupted):
            return AttemptRecord.interrupted(
                diagnostic_error=exception_text(failure, diagnostic=True),
                stacktrace=traceback.format_exc(),
            )
        retry_reason = failure.reader_reason if isinstance(failure, Retryable) else ""
        database_reason = (
            RETRYABLE_REASONS.get(sqlstate(failure) or "") if isinstance(failure, OperationalError) else None
        )
        return AttemptRecord.failure(
            retry_reason or database_reason or exception_text(failure),
            diagnostic_error=exception_text(failure, diagnostic=True),
            timed_out=database_reason is None and isinstance(failure, limits.timeout_errors),
            retry_reason=retry_reason,
            retryable=database_reason is not None or isinstance(failure, Retryable),
            stacktrace=traceback.format_exc(),
        )

    def _run_body(self, ctx: StepContext, limits: ExecutionLimits) -> AttemptRecord:
        """Validate once with the body, rolling back DATABASE writes on failure.

        A body is one unit of work: its permission reads share one evaluator scope,
        as a request's do. A scope the caller already holds is kept.
        """
        database = ctx.step.mode == StepMode.DATABASE
        try:
            with (
                database_timeout(ctx.step.timeout) if database else nullcontext(),
                (
                    database_timeout(ctx.step.lock_timeout, setting="lock_timeout")
                    if database and ctx.step.lock_timeout is not None
                    else nullcontext()
                ),
                transaction.atomic() if database else nullcontext(),
                actor_context(ctx.actor),
                ensure_evaluator_scope(),
                changeset(
                    fresh=True,
                    activity="run",
                    origin=ctx.run,
                ) as failed,
            ):
                if is_sudo():
                    raise RuntimeError("The step body must run under its actor, outside system_context.")
                if (policy := ctx.run.reference_policy) is not None and policy.applies_to(ctx.actor):
                    ctx.run.policy_version.admit_references(ctx.run.input, ctx.actor, subject=ctx.run.subject_reference)
                settlement = ctx.step.check(ctx.step().run(ctx), config=ctx.config)
                settlement = settlement.admit(ctx)
                if isinstance(settlement, Fail):
                    failed()
                    if database:
                        transaction.set_rollback(True)
                return AttemptRecord.from_settlement(settlement)
        except Superseded:
            raise
        except Exception as failure:
            if isinstance(failure, ReferenceAdmissionDenied):
                ctx.pending_notes.clear()
                ctx.pending_records.clear()
            return self._failure(failure, limits)

    def _settle_io(self, ctx: StepContext, settlement: AttemptRecord, limits: ExecutionLimits) -> bool:
        """Always probe the database once. Limit further retries to the remaining claim budget."""
        first = True
        while first or time.monotonic() < ctx.horizon:
            try:
                with self._fenced(ctx, first_probe=first) as current:
                    self.advance(
                        current.run,
                        current,
                        replace(settlement, notes=tuple(ctx.pending_notes)),
                        records=ctx.pending_records,
                        limits=limits,
                    )
                    return True
            except Superseded:
                break
            except OperationalError:
                time.sleep(min(0.05, max(0, ctx.horizon - time.monotonic())))
            except limits.timeout_errors as failure:
                settlement = self._failure(failure, limits)
            first = False
        logger.warning("Workflow step %s attempt %s lost its IO settlement fence.", ctx.step_run.pk, ctx.attempt.number)
        return False

    def _horizon(self, step_run: Any) -> float:
        """Budget conservatively from the start of a single database clock and deadline read."""
        sampled = time.monotonic()
        deadline, db_now = (
            self.step_model._base_manager.filter(pk=step_run.pk)
            .annotate(
                db_now=Now(),
            )
            .values_list("deadline_at", "db_now")
            .get()
        )
        step_run.deadline_at = deadline
        return sampled + (deadline - db_now).total_seconds()

    @contextmanager
    def _fenced(self, ctx: StepContext, *, first_probe: bool = False) -> Iterator[Any]:
        """Lock identity first. Only a fresh statement after both waits can establish liveness."""
        step_run = ctx.step_run
        started = time.monotonic()
        minimum = FENCE_FIRST_PROBE if first_probe else 0.0
        budget = max(ctx.horizon - started, minimum)
        with self.run_model.objects.lock_run(step_run.run_id, timeout=timedelta(seconds=budget)) as run:
            remaining = timedelta(seconds=max(0, budget - (time.monotonic() - started)))
            with system_context(reason="workflows.attempt"), database_timeout(remaining), transaction.atomic():
                current = (
                    self.step_model.objects.filter(
                        pk=step_run.pk,
                        run_id=step_run.run_id,
                    )
                    .lock_if_supported(no_key=True)
                    .first()
                )
                if run is None or current is None or not self.step_model.objects.fenced(step_run).exists():
                    raise Superseded
                current.run = run
                yield current

    def _check_stopping(self) -> None:
        if self.stopping.is_set():
            raise AttemptInterrupted

    def checkpoint(self, ctx: StepContext) -> None:
        """Check a live IO claim at a safe point between external calls."""
        with self._fenced(ctx):
            self._check_stopping()

    def begin_effect(self, ctx: StepContext) -> None:
        """Check for shutdown before writing the marker under the reaper's row lock."""
        with self._fenced(ctx) as current:
            self._check_stopping()
            current.attempts.filter(number=ctx.attempt.number).mark_effect_started()

    def retract_effect(self, ctx: StepContext) -> None:
        """Withdraw the attempt's effect marker under the same lock, for a call that sent nothing."""
        with self._fenced(ctx) as current:
            current.attempts.filter(number=ctx.attempt.number).retract_effect()

    def heartbeat(self, ctx: StepContext, *, until: datetime | None = None) -> None:
        """Publish the database-derived deadline only when the renewal commits."""
        with self._fenced(ctx) as current:
            if until is None:
                until = ctx.attempt.started_at + get_scheduler().execution_limits().io_budget
            if self.step_model.objects.fenced(ctx.step_run).extend_deadline(ctx.step.timeout, until=until) != 1:
                raise Superseded
            horizon = self._horizon(current)

            def renewed() -> None:
                ctx.step_run.deadline_at = current.deadline_at
                ctx.horizon = horizon

            transaction.on_commit(renewed)

    def raise_if_canceled(self, ctx: StepContext) -> None:
        """Cooperatively stop an attempt after cancellation or supersession."""
        with self._fenced(ctx):
            pass

    def record(
        self,
        ctx: StepContext,
        record: Any,
        *,
        label: str,
        operation: str,
        actor: Any,
        reference: bool = False,
    ) -> Any:
        """Stage an actor-readable canonical reference while the attempt is live.

        The label keeps the first characters its column holds; an empty label lets readers show the record's name.
        """
        (fresh,) = readable_records(
            (EvidenceReference.of(record),),
            (actor,),
            reference=reference,
            role="evidence",
            policy=ctx.run.reference_policy if reference else None,
        )
        target = generic_target(fresh)
        if operation not in RecordOperation.values:
            raise ValidationError("Unknown step record operation.")
        with self._fenced(ctx) as current:
            model = current.records.model
            return model(
                run=current.run,
                step_run=current,
                content_type=target.content_type,
                object_id=target.object_id,
                label=label[: model._meta.get_field("label").max_length],
                operation=operation,
            )

    def tick(self) -> dict[str, int]:
        """Recover lifecycle work first. Even a failed prune must allow overdue delivery."""
        try:
            recovered = self.recover()
        finally:
            redispatched = self.redispatch()
        return recovered | {"redispatched": redispatched}

    def recover(self) -> dict[str, int]:
        """Recover durable workflow lifecycle work independently of task registration.

        Schedules record their due occurrences before the trigger ledger drains, so
        new occurrences can be admitted in the same tick. Occurrence rows past retention
        are pruned after the runs that cited them.
        """
        triggers = apps.get_model("workflows", "Trigger").objects
        phases: dict[str, Callable[[], int]] = {
            "reaped": self.reap,
            "woken": self.wake,
            "decisions": self.wake_decisions,
            "runs": self.wake_runs,
            "records": self.wake_records,
            "scheduled": triggers.record_occurrences,
            "drained": triggers.drain,
            "pruned": self.run_model.objects.prune,
            "pruned_occurrences": apps.get_model("workflows", "TriggerEvent").objects.prune,
        }
        with recovery_deadline.set(time.monotonic() + RECOVERY_SECONDS):
            return {name: 0 if recovery_expired() else phase() for name, phase in phases.items()}

    def wake_runs(self, run_id: Any = None) -> int:
        """After-commit delivery and tick recovery share the existing wake transition."""
        candidates = self.step_model.objects.terminal_runs()
        if run_id is not None:
            candidates = candidates.filter(awaited_run_id=run_id)
        return self._each_candidate(candidates, self.step_model.wake)

    def wake_decisions(self, decision_id: Any = None) -> int:
        """Worker delivery and the tick sweep share the run-lock owner."""
        candidates = self.step_model.objects.answered_decisions(decision_id=decision_id)
        return self._each_candidate(candidates, self.step_model.wake)

    def reask_decision(self, decision_id: Any) -> int:
        """Wake the steps still waiting on the open question ``decision_id`` to ask it again; return how many.

        For its asker, when what the question asks has gone stale (its assignees, say).
        A decision step keeps an unchanged question and replaces a changed one
        (``DecisionStep.run``). An answered question wakes through ``wake_decisions``
        instead, and a run another transaction holds is skipped, as the tick skips it.
        """
        candidates = self.step_model.objects.open_decisions(decision_id=decision_id)
        return self._each_candidate(candidates, self.step_model.wake)

    def cancel(self, run_id: int, *, actor: SubjectRef | None) -> None:
        """Recheck cancellation authority and leave a busy run tree for a later delivery."""
        scope = system_context(reason="workflows.cancel") if actor is None else nullcontext()
        with scope:
            run = self.run_model.system_queryset().filter(pk=run_id).first()
            if run is not None:
                self.run_model.objects.cancel(run, actor=actor, timeout=RECOVERY_LOCK_TIMEOUT)

    def wake_records(self, *, content_type_id: int | None = None, object_id: Any = None) -> int:
        """Share after-commit delivery and pending-watch tick recovery with every wake kind."""
        candidates = self.step_model.objects.changed_records(content_type_id=content_type_id, object_id=object_id)
        return self._each_candidate(candidates, self.step_model.wake)

    def _each_candidate(self, candidates: Any, transition: Callable[[Any], bool]) -> int:
        """Hold each bounded candidate's run, then lock its row and apply the row's transition.

        The run is advanced when the transition reports that it changed the plan.
        """
        count = 0
        with system_context(reason="workflows.tick"):
            candidates = candidates.in_active_runs()
            for pk, run_id in list(candidates.order_by("pk").values_list("pk", "run_id")[:TICK_CANDIDATE_LIMIT]):
                if recovery_expired():
                    break
                try:
                    with isolate_failure(f"tick candidate {pk}", lock_timeout=RECOVERY_LOCK_TIMEOUT):
                        with self.run_model.objects.lock_run(run_id, skip_locked=True) as run:
                            if run is None or run.is_terminal:
                                continue
                            step_run = candidates.filter(pk=pk).lock_if_supported(of=("self",), no_key=True).first()
                            if step_run is not None:
                                step_run.run = run
                                if transition(step_run):
                                    self.advance(run)
                                count += 1
                except Superseded:
                    continue
        return count

    def wake(self) -> int:
        """Make each still-due candidate ready after locking its run, then its row."""
        return self._each_candidate(self.step_model.objects.due(), self.step_model.wake)

    def redispatch(self) -> int:
        """Retain historical direct recovery calls through the selected scheduler."""
        return get_scheduler().redispatch()

    def reap(self) -> int:
        """Recover expired committed claims while holding the effect marker's lock."""
        return self._each_candidate(self.step_model.objects.expired(), self.step_model.reap)


executor = WorkflowExecutor()
