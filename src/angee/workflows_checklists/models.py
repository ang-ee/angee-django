"""Refusal, when an answer is given, of a checklist item's question that no longer stands."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError
from django_compose.models import Composable
from rebac import system_context

from angee.workflows_checklists.steps import RunChecklistItem


class StandingChecklistQuestion(Composable, extends="decisions.Decision"):
    """Tell the person at once when the record moved on from the question they are answering.

    The step makes the same test, under the record's lock, before it applies an
    answer; that one decides. This one only spares the person an answer that
    would be discarded.
    """

    class Meta:
        abstract = True

    def validate_verdict(self, chosen: tuple[Any, ...], *, actor: Any) -> None:
        super().validate_verdict(chosen, actor=actor)
        with system_context(reason="workflows_checklists.validate_verdict"):
            steps = list(self.requesting_steps.select_related("run__run_as"))
            asked = [
                (step, step.run.subject) for step in steps if issubclass(step.step, RunChecklistItem)
            ]
        for step, record in asked:
            item = RunChecklistItem.parse_input(step.input)
            if record is None or not record.checklist_question_stands(
                item.key, revision=item.revision, basis=(step.state or {}).get("basis"), actor=step.run.run_as,
            ):
                raise ValidationError("The record changed after this question was asked. Answer its current question.")
