"""The steps that run a record's checklist items inside one mapped workflow run."""

from __future__ import annotations

import logging
from datetime import timedelta
from functools import partial
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef
from pydantic import BaseModel, ConfigDict, Field
from rebac import system_context

from angee.base.models.identity import public_id_of
from angee.base.models.persistence import lock_subject_of
from angee.checklists.contracts import ChecklistStatus
from angee.checklists.managers import StaleChecklistRevision, SwitchedOffChecklistItem
from angee.checklists.models import ChecklistMixin
from angee.workflows.decision_steps import DecisionStep, apply_proposals
from angee.workflows.maps import MapItem
from angee.workflows.states import ERROR_OUTCOME, RunStatus, StepRunStatus
from angee.workflows.steps import EmptyOutput, RetryPolicy, Settlement, Step
from angee.workflows_checklists.subjects import ChecklistRunSubject, ItemOutcome

logger = logging.getLogger(__name__)

UNCHECKED_DETAIL = "This item could not be checked."
RECORD_LOCK_TIMEOUT = timedelta(seconds=25)
"""How long a step that records on a record waits for the record's lock, which its owner may share widely.

The engine applies it to a DATABASE body as ``Step.lock_timeout``: the wait
then ends as a failure the step may retry, not as a statement that ran into
its thirty seconds. An owner that holds the lock for tens of seconds (a
ledger's company, while a bill is created) leaves room for one wait in the
queue behind it.
"""
CHECKLIST_STATEMENT_TIMEOUT = timedelta(seconds=120)
"""How long one statement of a checklist item may run: an item reads its record's evidence through
permission-scoped queries that, under a full worker pool, run past the engine's 30-second default."""

RECORD_RETRY = RetryPolicy(max_attempts=3, backoff=timedelta(seconds=2))
"""A step that could not take the lock in time tries twice more, then leaves its work to the next refresh."""


class ItemInput(BaseModel):
    """One item to run and the content token its run was started for."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1)
    revision: str = Field(min_length=1)


class ItemOutput(BaseModel):
    """The result this item recorded last."""

    model_config = ConfigDict(extra="forbid")
    result: str


def checked_record(ctx: Any) -> Any:
    """Return the run's subject, which must opt in to running its checklist as steps."""
    record = ctx.subject
    if not isinstance(record, ChecklistRunSubject) or not isinstance(record, ChecklistMixin):
        raise ValidationError("A checklist item runs about a record that composes ChecklistRunSubject.")
    return record


def held_question(ctx: Any) -> Any:
    """The open question an earlier, still open run of this record's check waits on for this item, or ``None``.

    Its step row is returned, with its decision loaded. Read as the system: which
    run holds a question is no reader's fact.
    """
    steps = apps.get_model("workflows", "StepRun")
    runs = apps.get_model("workflows", "WorkflowRun")
    earlier = runs.system_queryset().filter(
        subject_content_type_id=ctx.run.subject_content_type_id, subject_object_id=ctx.run.subject_object_id,
        version__workflow_id=ctx.run.version.workflow_id, parent_step__isnull=True, pk__lt=ctx.run.pk,
    ).exclude(status__in=RunStatus.terminal_values())
    return steps.system_queryset().filter(
        run__in=earlier, node_key=ctx.step_run.node_key, status=StepRunStatus.WAITING,
        decision__isnull=False, decision__verdict__isnull=True, input__key=ctx.input.key,
    ).select_related("decision").order_by("-pk").first()


def newer_holder(step_run: Any) -> bool:
    """Whether a step of a newer run waits on the question ``step_run`` asked: that run took it over."""
    return bool(apps.get_model("workflows", "StepRun").system_queryset().filter(
        decision_id=step_run.decision_id, status=StepRunStatus.WAITING, run_id__gt=step_run.run_id,
    ).exists())


def holds_own_question(run_id: int) -> bool:
    """Whether a run waits on an open question no step of another run has taken over."""
    steps = apps.get_model("workflows", "StepRun")
    taken = steps._base_manager.filter(
        status=StepRunStatus.WAITING, decision_id=OuterRef("decision_id"),
    ).exclude(run_id=run_id)
    return bool(steps._base_manager.filter(
        run_id=run_id, status=StepRunStatus.WAITING, decision__isnull=False, decision__verdict__isnull=True,
    ).exclude(Exists(taken)).exists())


def end_earlier_run(run_id: int) -> None:
    """Cancel an earlier run of a record's check once every question it waits on was taken over or withdrawn.

    Its cancellation withdraws nothing a newer run took over. A run still at work
    or still holding a question of its own is left to the next refresh.
    """
    runs = apps.get_model("workflows", "WorkflowRun")
    run = runs.system_queryset().filter(pk=run_id).exclude(status__in=RunStatus.terminal_values()).first()
    if run is None or holds_own_question(run_id):
        return
    try:
        with system_context(reason="workflows_checklists.end_earlier_run"):
            runs.objects.cancel(run)
    except ValidationError:
        logger.info("Checklist run %s is at work; the next refresh ends it.", run_id)


class RunChecklistItem(DecisionStep[ItemInput, ItemOutput, None]):
    """Resolve, evaluate and record one item, asking its question at most once.

    The body of a map over a record's items. The record owns every rule: this
    step calls ``checklist_resolve``, ``checklist_finding`` and
    ``checklist_question_basis`` and records through the checklist owner. An
    item records and asks only at the content token its run was started for;
    the owner's comparison when recording is what refuses a moved record. An
    item its record's selection switched off since the run started ends
    ``stale`` without running, and the owner refuses its finding when it is
    switched off while it runs: the refresh marks it. An answer is applied as
    the person who gave it, under their own write access.

    The record's lock is its owner's and may be wider than the record, so the
    step reads before it takes it: the finding, the question's basis and the
    test of a given answer are all read first, and the lock covers the
    comparison of the token and the writes.
    """

    key = "checklist_item"
    icon = "circle-check"
    label = "Checklist item"
    summary = "Check one checklist item, asking its question at most once."
    outcomes = {
        ItemOutcome.DONE: "Checked",
        ItemOutcome.ADVANCED: "Record updated; checks restarted",
        ItemOutcome.STALE: "Record changed; replaced by a newer check",
    }
    empty_outcomes = Step.empty_outcomes | {ItemOutcome.ADVANCED, ItemOutcome.STALE}
    retry = RECORD_RETRY
    lock_timeout = RECORD_LOCK_TIMEOUT
    timeout = CHECKLIST_STATEMENT_TIMEOUT

    @classmethod
    def row_label(cls, input: Any, *, subject_model: Any) -> str:
        """Name the row by its checklist item's own label, as the record's checklist shows it."""
        key = input.get("key") if isinstance(input, dict) else None
        if not isinstance(key, str) or subject_model is None or not issubclass(subject_model, ChecklistMixin):
            return ""
        item = subject_model.checklist().item(key)
        return str(item.label) if item is not None else ""

    def run(self, ctx: Any) -> Settlement:
        record = self._record(ctx)
        if ctx.step_run.decision_id is not None:
            return self._answered(ctx, record)
        if record.checklist_revision() != ctx.input.revision or ctx.input.key in record.checklist_switched_off_items():
            return ctx.done(outcome=ItemOutcome.STALE)
        request = record.checklist_resolve(ctx.input.key, actor=ctx.actor)
        # The resolution wrote through the record's own verbs; evaluate what it left.
        record = self._record(ctx)
        if request is not None and any(
            alternative.outcome != ItemOutcome.DONE for alternative in request.proposal.alternatives
        ):
            raise ValidationError("Every alternative of a checklist item's question carries the outcome done.")
        # Read what the question is asked on before recording takes the record's lock.
        basis = None if request is None else record.checklist_question_basis(ctx.input.key, actor=ctx.actor)
        recorded = self._record_finding(ctx, record)
        if recorded.outcome != ItemOutcome.DONE:
            # The record moved again: the run for its new token decides about an earlier question.
            return recorded
        switched_off = request is not None and ctx.input.key in record.checklist_switched_off_items()
        if switched_off:
            # Switched off since it was resolved: it asks nothing, and an earlier question of the item is withdrawn
            # below. A switch-off committing after this read is marked once this step commits, as the marks wait
            # for the record's lock its recording holds, and that refresh withdraws the question then.
            request = None
        earlier = held_question(ctx)
        if earlier is not None and request is not None and earlier.decision.asks_the_same(request):
            # The same question is already open: its people keep it, and nothing is asked or mailed again.
            transaction.on_commit(partial(end_earlier_run, earlier.run_id), robust=True)
            return ctx.ask(request, state={"basis": basis}, adopt=earlier.decision)
        if earlier is not None:
            # Asked differently now, or no longer asked: the earlier question is withdrawn once.
            with system_context(reason="workflows_checklists.replace_question"):
                earlier.decision.withdraw(
                    actor=ctx.actor,
                    reason="The check was switched off." if switched_off else "The check asks again.",
                )
        if request is None:
            return recorded
        return ctx.ask(request, state={"basis": basis})

    def _answered(self, ctx: Any, record: Any) -> Settlement:
        """Apply the one answer this item asked for, if its question still stands.

        The test reads, so it is made before the record's lock is taken. Under
        the lock the record's content token is compared with the one the test
        read: unchanged, no edit landed between the test and the write; changed,
        the question is tested again there. That its item is still switched on
        is tested again under the lock whatever the token, before anything is
        applied: no answer writes for a check switched off.
        """
        decision = ctx.step_run.decision.with_actor(ctx.actor)
        withdrawn = not decision.is_open and decision.verdict == []
        if newer_holder(ctx.step_run):
            # A newer run of the record's check took this question over; that run applies its answer.
            return ctx.done(outcome=ItemOutcome.STALE)
        question = {"revision": ctx.input.revision, "basis": ctx.state.get("basis"), "actor": ctx.actor}
        tested_at = record.checklist_revision()
        if withdrawn or not record.checklist_question_stands(ctx.input.key, **question):
            return ctx.done(outcome=ItemOutcome.STALE)
        record = lock_subject_of(record)
        if ctx.input.key in record.checklist_switched_off_items() or (
            record.checklist_revision() != tested_at and not record.checklist_question_stands(
                ctx.input.key, **question,
            )
        ):
            return ctx.done(outcome=ItemOutcome.STALE)
        self.apply(ctx, decision)
        # The answer was applied through the record's write owner; evaluate what it left.
        return self._record_finding(ctx, self._record(ctx))

    def apply(self, ctx: Any, decision: Any) -> str:
        """Apply the verdict as the person who gave it, under their own write access."""
        return apply_proposals(decision, actor=decision.answered_by, ctx=ctx)

    @staticmethod
    def _record(ctx: Any) -> Any:
        record = checked_record(ctx)
        if type(record).checklist().item(ctx.input.key) is None:
            raise ValidationError(f"{type(record)._meta.label} declares no checklist item {ctx.input.key!r}.")
        return record

    @staticmethod
    def _record_finding(ctx: Any, record: Any) -> Any:
        """Record the item's finding at its token; a moved token ends the item ``advanced``, a switch-off ``stale``."""
        finding = record.checklist_finding(ctx.input.key, actor=ctx.actor)
        if finding.key != ctx.input.key:
            raise ValidationError(f"The finding for {ctx.input.key!r} names item {finding.key!r}.")
        try:
            result = record.checklist_record(
                finding.key, finding.status, finding.detail, evidence=finding.evidence, revision=ctx.input.revision,
                codes=finding.codes,
            )
        except StaleChecklistRevision:
            return ctx.done(outcome=ItemOutcome.ADVANCED)
        except SwitchedOffChecklistItem:
            return ctx.done(outcome=ItemOutcome.STALE)
        ctx.record(result, "Checklist result", operation="created")
        return ctx.done(ItemOutput(result=public_id_of(result)))


class UncheckedInput(BaseModel):
    """The items a map ran and what the map collected for each, in the same order."""

    model_config = ConfigDict(extra="forbid")
    items: list[ItemInput]
    results: list[MapItem[ItemOutput | EmptyOutput]]


class RecordUncheckedItems(Step[UncheckedInput, None, None]):
    """Record that each failed item could not be checked, from the map's partial results.

    Route the map's ``failed`` outcome here. A map whose failure is routed
    collects it and lets its other items go on; this step turns each collected
    failure into a recorded result, so the checklist can still complete.

    An item that only ran out of attempts on a failure its step may retry
    (``MapItem.transient``: a timeout, a lock it could not take) is left
    without a result. That says nothing about the item, so the next refresh of
    the record runs it again, until the starter's limit of runs records it as
    not checkable.
    """

    key = "checklist_unchecked"
    icon = "circle-x"
    label = "Record unchecked items"
    summary = "Record the checklist items that could not be checked."
    retry = RECORD_RETRY
    lock_timeout = RECORD_LOCK_TIMEOUT

    @classmethod
    def row_label(cls, input: Any, *, subject_model: Any) -> str:
        """Name the row by what it did: how many checks it was handed that could not be completed."""
        del subject_model
        results = input.get("results") if isinstance(input, dict) else None
        errors = [result for result in results or () if isinstance(result, dict)
                  and result.get("outcome") == ERROR_OUTCOME]
        again = sum(result.get("transient") is True for result in errors)
        failed = len(errors) - again
        said = []
        if failed:
            said.append("1 check could not be completed" if failed == 1 else f"{failed} checks could not be completed")
        if again:
            said.append("1 check will be tried again" if again == 1 else f"{again} checks will be tried again")
        return "; ".join(said)

    def run(self, ctx: Any) -> Settlement:
        record = checked_record(ctx)
        for item, result in zip(ctx.input.items, ctx.input.results, strict=True):
            if result.outcome != ERROR_OUTCOME or result.transient is True:
                continue
            try:
                recorded = record.checklist_record(
                    item.key, ChecklistStatus.UNRESOLVED, UNCHECKED_DETAIL, revision=item.revision,
                )
            except (StaleChecklistRevision, SwitchedOffChecklistItem):
                continue
            ctx.record(recorded, "Checklist result", operation="created")
        return ctx.done()
