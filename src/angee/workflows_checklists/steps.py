"""The step that runs one declared checklist item of the run's record."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field

from angee.base.models.identity import public_id_of
from angee.checklists.managers import StaleChecklistRevision
from angee.checklists.models import ChecklistMixin
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.steps import RetryPolicy, Settlement, Step
from angee.workflows_checklists.subjects import ChecklistRunSubject, ItemOutcome


class ItemInput(BaseModel):
    """The item to run and the content token the run was started for."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1)
    revision: str = Field(min_length=1)


class ItemOutput(BaseModel):
    """The result this run recorded last."""

    model_config = ConfigDict(extra="forbid")
    result: str


class RunChecklistItem(DecisionStep[ItemInput, ItemOutput, None]):
    """Resolve, evaluate and record one item, asking its question at most once.

    The record owns every rule: this step calls ``checklist_resolve``,
    ``checklist_finding`` and ``checklist_question_basis`` and records through
    the checklist owner. A run records and asks only at the content token it was
    started for; the owner's comparison when recording is the fence.
    """

    key = "checklist_item"
    label = "Checklist item"
    outcomes = {
        ItemOutcome.DONE: "Recorded",
        ItemOutcome.ADVANCED: "Record updated; checks restarted",
        ItemOutcome.STALE: "Record changed; replaced by a newer check",
    }
    empty_outcomes = Step.empty_outcomes | {ItemOutcome.ADVANCED, ItemOutcome.STALE}
    retry = RetryPolicy(max_attempts=3, backoff=timedelta(seconds=2))

    def run(self, ctx: Any) -> Settlement:
        record = self._record(ctx)
        if ctx.step_run.decision_id is not None:
            return self._answered(ctx, record)
        if record.checklist_revision() != ctx.input.revision:
            return ctx.done(outcome=ItemOutcome.STALE)
        request = record.checklist_resolve(ctx.input.key, actor=ctx.actor)
        recorded = self._record_finding(ctx, record)
        if request is None or recorded.outcome != ItemOutcome.DONE:
            return recorded
        basis = record.checklist_question_basis(ctx.input.key, actor=ctx.actor)
        return ctx.ask(request, state={"basis": basis})

    def _answered(self, ctx: Any, record: Any) -> Settlement:
        """Apply the one answer this run asked for, if its question still stands."""
        decision = ctx.step_run.decision.with_actor(ctx.actor)
        withdrawn = not decision.is_open and decision.verdict == []
        if withdrawn or not record.checklist_question_stands(
            ctx.input.key, revision=ctx.input.revision, basis=ctx.state.get("basis"), actor=ctx.actor,
        ):
            return ctx.done(outcome=ItemOutcome.STALE)
        self.apply(ctx, decision)
        return self._record_finding(ctx, record)

    @staticmethod
    def _record(ctx: Any) -> Any:
        record = ctx.subject
        if not isinstance(record, ChecklistRunSubject) or not isinstance(record, ChecklistMixin):
            raise ValidationError("A checklist item runs about a record that composes ChecklistRunSubject.")
        if type(record).checklist().item(ctx.input.key) is None:
            raise ValidationError(f"{type(record)._meta.label} declares no checklist item {ctx.input.key!r}.")
        return record

    @staticmethod
    def _record_finding(ctx: Any, record: Any) -> Any:
        """Record the item's finding at the run's token; a moved token ends the run ``advanced``."""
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
