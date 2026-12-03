"""The steps that run a record's checklist items inside one mapped workflow run."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field

from angee.base.models.identity import public_id_of
from angee.base.models.persistence import lock_subject_of
from angee.checklists.contracts import ChecklistStatus
from angee.checklists.managers import StaleChecklistRevision
from angee.checklists.models import ChecklistMixin
from angee.workflows.decision_steps import DecisionStep, apply_proposals
from angee.workflows.maps import MapItem
from angee.workflows.states import ERROR_OUTCOME
from angee.workflows.steps import EmptyOutput, RetryPolicy, Settlement, Step
from angee.workflows_checklists.subjects import ChecklistRunSubject, ItemOutcome

UNCHECKED_DETAIL = "This item could not be checked."
RECORD_LOCK_TIMEOUT = timedelta(seconds=5)
"""How long a step that records on a record waits for the record's lock, which its owner may share widely.

The engine applies it to a DATABASE body as ``Step.lock_timeout``: the wait
then ends as a failure the step may retry, not as a statement that ran into
its thirty seconds.
"""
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


class RunChecklistItem(DecisionStep[ItemInput, ItemOutput, None]):
    """Resolve, evaluate and record one item, asking its question at most once.

    The body of a map over a record's items. The record owns every rule: this
    step calls ``checklist_resolve``, ``checklist_finding`` and
    ``checklist_question_basis`` and records through the checklist owner. An
    item records and asks only at the content token its run was started for;
    the owner's comparison when recording is what refuses a moved record. An
    answer is applied as the person who gave it, under their own write access.

    The record's lock is its owner's and may be wider than the record, so the
    step reads before it takes it: the finding, the question's basis and the
    test of a given answer are all read first, and the lock covers the
    comparison of the token and the writes.
    """

    key = "checklist_item"
    label = "Checklist item"
    outcomes = {
        ItemOutcome.DONE: "Checked",
        ItemOutcome.ADVANCED: "Record updated; checks restarted",
        ItemOutcome.STALE: "Record changed; replaced by a newer check",
    }
    empty_outcomes = Step.empty_outcomes | {ItemOutcome.ADVANCED, ItemOutcome.STALE}
    retry = RECORD_RETRY
    lock_timeout = RECORD_LOCK_TIMEOUT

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
        if record.checklist_revision() != ctx.input.revision:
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
        if request is None or recorded.outcome != ItemOutcome.DONE:
            return recorded
        return ctx.ask(request, state={"basis": basis})

    def _answered(self, ctx: Any, record: Any) -> Settlement:
        """Apply the one answer this item asked for, if its question still stands.

        The test reads, so it is made before the record's lock is taken. Under
        the lock the record's content token is compared with the one the test
        read: unchanged, no edit landed between the test and the write; changed,
        the question is tested again there.
        """
        decision = ctx.step_run.decision.with_actor(ctx.actor)
        withdrawn = not decision.is_open and decision.verdict == []
        question = {"revision": ctx.input.revision, "basis": ctx.state.get("basis"), "actor": ctx.actor}
        tested_at = record.checklist_revision()
        if withdrawn or not record.checklist_question_stands(ctx.input.key, **question):
            return ctx.done(outcome=ItemOutcome.STALE)
        record = lock_subject_of(record)
        if record.checklist_revision() != tested_at and not record.checklist_question_stands(
            ctx.input.key, **question,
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
        """Record the item's finding at its token; a moved token ends the item ``advanced``."""
        finding = record.checklist_finding(ctx.input.key, actor=ctx.actor)
        if finding.key != ctx.input.key:
            raise ValidationError(f"The finding for {ctx.input.key!r} names item {finding.key!r}.")
        try:
            result = record.checklist_record(
                finding.key, finding.status, finding.detail, evidence=finding.evidence, revision=ctx.input.revision,
            )
        except StaleChecklistRevision:
            return ctx.done(outcome=ItemOutcome.ADVANCED)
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
    label = "Record unchecked items"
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
            except StaleChecklistRevision:
                continue
            ctx.record(recorded, "Checklist result", operation="created")
        return ctx.done()
