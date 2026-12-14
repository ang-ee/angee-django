"""Actor-scoped values, lookups and fenced execution verbs handed to steps."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import InterfaceError, OperationalError, close_old_connections, models
from pydantic import JsonValue
from rebac.resources import model_resource_type

from angee.base.models.identity import instance_from_public_id, public_id_for
from angee.base.permissions import require_rebac_queryset
from angee.base.querysets import row_lock_paths
from angee.decisions.contracts import DecisionRequest
from angee.provenance.evidence import ReferenceAdmissionDenied, ReferenceRole
from angee.workflows.states import DONE_OUTCOME, NoteTone, RunRelation
from angee.workflows.steps import SETTLEMENT_ALLOWANCE, Ask, Done, Fail, NextPage, Step, StepMode, Wait

if TYPE_CHECKING:
    from angee.workflows.execution import WorkflowExecutor

logger = logging.getLogger(__name__)


@dataclass
class StepContext:
    """One claimed attempt with its already-resolved class and scoped principal.

    ``runner`` is the fence owner that claimed the attempt; the fenced verbs act through it.
    """

    run: Any
    step_run: Any
    step: type[Step]
    attempt: Any
    input: Any
    config: Any
    actor: Any
    now: datetime
    horizon: float
    runner: WorkflowExecutor = field(repr=False)
    _io_deadline_cap: datetime | None = field(default=None, repr=False, kw_only=True)
    pending_records: list[models.Model] = field(default_factory=list, init=False, repr=False)
    pending_notes: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)

    @property
    def state(self) -> Any:
        """Return the persisted checkpoint from the preceding wait."""
        return self.step_run.state

    @property
    def map_index(self) -> int | None:
        """Return the item position, including zero, or None outside a map body."""
        return self.step_run.map_index if self.step_run.is_mapped else None

    @property
    def idempotency_key(self) -> str:
        """Return the persisted random token plus this page's zero-based index.

        Retries and time waits retain the key. A completed ``next_page`` advances
        the index, giving the next page its own key without reusing an earlier
        page's external effects. The first claim owns token generation.
        """
        return f"{self.step_run.idempotency_token}:{self.step_run.page_index}"

    @property
    def is_last_attempt(self) -> bool:
        """Whether another failure exhausts the current page's retry allowance."""
        return self.step_run.retries + 1 >= self.step.retry.max_attempts

    @property
    def retry_acknowledged(self) -> bool:
        """Whether an operator accepted a possible duplicate for this attempt."""
        return self.attempt.acknowledged_by_id is not None

    @property
    def subject(self) -> models.Model | None:
        """Resolve the run's declared subject through the shared reference owner."""
        return self._subject(lock=False)

    def subject_for_update(self, *, reference: bool = False) -> models.Model:
        """Lock the actor-readable subject after the already-held workflow rows."""
        self._require_mode(StepMode.DATABASE)
        subject = self._subject(lock=True, reference=reference)
        if subject is None:
            raise ValidationError("This run has no subject.")
        return subject

    def _subject(self, *, lock: bool, reference: bool = False) -> models.Model | None:
        model = self.run.subject_model_class
        if model is None:
            return None
        return self.load(
            model, public_id_for(model, self.run.subject_object_id), lock=lock, reference=reference, role="subject",
        )

    def load[M: models.Model](
        self,
        model: type[M],
        public_id: str,
        *,
        permission: str = "read",
        lock: bool = False,
        reference: bool = False,
        role: ReferenceRole = "evidence",
    ) -> M:
        """Re-read a public id, using ordinary read unless trusted step code opts in.

        ``reference=True`` selects only the run's principal-bound reference map;
        it cannot be combined with an explicit permission. Locking grants no write.
        """
        if lock:
            self._require_mode(StepMode.DATABASE)
        if reference and permission != "read":
            raise ValidationError("Reference admission cannot select an explicit permission.")
        if not model_resource_type(model):
            raise ReferenceAdmissionDenied(f"{model._meta.label} has no actor-scoped read contract.")
        if reference and (policy := self.run.reference_policy) is not None:
            queryset = policy.queryset(model, self.actor, role=role)
        else:
            queryset = require_rebac_queryset(model, actor=self.actor).with_action(permission)
        if lock:
            queryset = queryset.select_for_update(no_key=True, of=row_lock_paths(model))
        instance = instance_from_public_id(model, public_id, queryset=queryset)
        if instance is None:
            raise ReferenceAdmissionDenied("The requested record is absent or inaccessible.")
        return instance

    def done(self, output: Any = None, *, outcome: str = DONE_OUTCOME) -> Done:
        """Construct this step's completion for checking at the body boundary."""
        return self.step.done(output, outcome=outcome)

    def wait(self, *, until: datetime | None = None, state: Any = None) -> Wait:
        """Wait for registered records or an aware deadline, retaining the checkpoint."""
        return Wait(until=until, state=state)

    def watch(self, *records: models.Model) -> None:
        """Observe later saves transactionally; lock records before testing a wait predicate."""
        self._require_mode(StepMode.DATABASE)
        apps.get_model("workflows", "StepWatch").objects.register(self.step_run, records, actor=self.actor)

    def next_page(self, state: Any = None) -> NextPage:
        """Continue with a raw checkpoint; checking and retry reset belong to settlement."""
        return NextPage(state=state)

    def fail(self, message: str) -> Fail:
        """Return a permanent failure; settlement owns its routing outcome."""
        return Fail(error=message)

    def ask(self, request: DecisionRequest, *, state: Any = None, adopt: Any = None) -> Ask:
        """Construct one question; the body boundary owns validation and admission.

        ``adopt`` names an open question a step of another run waits on: when it
        still asks exactly what ``request`` asks, this step waits on it too and
        nothing is asked again; otherwise ``request`` is asked as usual.
        """
        self._require_mode(StepMode.DATABASE)
        return Ask(request=request, state=self.state if state is None else state, adopt=adopt)

    def decision(self, decision_ref: str) -> Any:
        """Read a prior decision asked by a step in this run."""
        self._require_mode(StepMode.DATABASE)
        model = apps.get_model("decisions", "Decision")
        row = instance_from_public_id(
            model,
            decision_ref,
            queryset=model.objects.with_actor(self.actor),
        )
        if row is None or self.run not in row.requesting_records():
            raise PermissionDenied("The decision is absent or inaccessible in this run.")
        return row

    def checkpoint(self) -> None:
        """Yield to a stopping worker only when no call is in flight and no answer awaits settlement."""
        self._require_mode(StepMode.IO)
        self.runner.checkpoint(self)

    def begin_effect(self) -> None:
        """Record possible external effects only while this IO attempt owns its fence."""
        self._require_mode(StepMode.IO)
        self.runner.begin_effect(self)

    def retract_effect(self) -> None:
        """Withdraw :meth:`begin_effect` when the external call provably sent nothing, so a write may retry."""
        self._require_mode(StepMode.IO)
        self.runner.retract_effect(self)

    def heartbeat(self) -> None:
        """Extend this IO attempt's deadline through the fenced transition owner."""
        self._require_mode(StepMode.IO)
        self.runner.heartbeat(self, until=self._io_deadline_cap)

    def io_seconds(self) -> float:
        """Seconds a long external call may take: the claim left, less a reserve to settle its answer.

        The reserve is :data:`~angee.workflows.steps.SETTLEMENT_ALLOWANCE`, at most half the step's timeout.
        Call :meth:`heartbeat` first, so the claim is fresh, and :meth:`renew` after the call.
        """
        self._require_mode(StepMode.IO)
        reserve = min(SETTLEMENT_ALLOWANCE, self.step.timeout / 2)
        return self.horizon - time.monotonic() - reserve.total_seconds()

    def renew(self) -> None:
        """Renew the claim after a long external call; on a database failure, settle on what is left of it.

        The renewal is the first statement on a connection the call left idle. A lost
        fence (``Superseded``) still propagates.
        """
        try:
            self.heartbeat()
        except (OperationalError, InterfaceError):
            logger.warning("Step run %s could not renew its claim; settling on the claim left.", self.step_run.pk,
                           exc_info=True)
            close_old_connections()

    def raise_if_canceled(self) -> None:
        """Stop cooperative IO work when cancellation or a newer attempt won."""
        self._require_mode(StepMode.IO)
        self.runner.raise_if_canceled(self)

    def record(
        self, record: models.Model, label: str = "", *, operation: str = "read", reference: bool = False,
    ) -> Any:
        """Stage actor-readable evidence for this attempt's successful settlement.

        The returned link is unsaved until settlement commits. Failed or
        superseded attempts discard their staged evidence. A refused admission
        also discards staged notes. ``reference=True`` opts in to the run's map.
        """
        try:
            link = self.runner.record(
                self,
                record,
                label=label,
                operation=operation,
                actor=self.actor,
                reference=reference,
            )
        except PermissionDenied:
            self.pending_notes.clear()
            self.pending_records.clear()
            raise
        self.pending_records.append(link)
        return link

    def note(self, message: str, *, tone: str = "info", kind: str = "", data: JsonValue = None) -> None:
        """Retain a reader-facing note with this attempt, whether it succeeds or fails.

        ``kind`` names a typed note (such as ``tool_call``) that readers may render
        from ``data``; the message stays the plain reading. ``StepAttempt.keep_notes``
        owns the per-step cap.
        """
        if tone not in NoteTone.values or not message.strip():
            raise ValidationError("A note needs a message and a supported tone.")
        note: dict[str, Any] = {"tone": tone, "message": message}
        if kind:
            note["kind"] = kind
        if data is not None:
            note["data"] = data
        self.pending_notes.append(note)

    def start_run(self, workflow: Any, *, subject: Any = None, input: Any = None,
                  request_key: str | None = None, relation: str = str(RunRelation.OWNED), version: Any = None) -> Any:
        """Start one child through admission, deriving a retry-stable key when omitted."""
        return type(self.run).objects.start(
            workflow, actor=self.actor, subject=subject, input=input, request_key=request_key,
            parent_step=self.step_run, relation=relation, version=version,
        )

    def cancel_run(self, run: Any) -> None:
        """Request cancellation as this run's actor after the body commits."""
        run.cancel_on_commit(self.actor)

    def _require_mode(self, mode: StepMode) -> None:
        """Reject operations outside their declared transaction boundary."""
        if self.step.mode != mode:
            raise ValidationError(f"This operation requires {mode} mode.")
