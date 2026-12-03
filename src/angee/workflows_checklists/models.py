"""Refusal, when an answer is given, of a checklist item's answer that could not be applied."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django_compose.models import Composable
from rebac import actor_context, system_context

from angee.workflows_checklists.steps import RunChecklistItem


class StandingChecklistQuestion(Composable, extends="decisions.Decision"):
    """Tell the person at once when the answer they are giving could not be applied.

    Two things can stand in its way: the record moved on from the question, or
    the answer changes something the person may not change, and a checklist
    item's answer is applied as the person who gave it. The second test is the
    one applying makes: write on each record a chosen action changes, and the
    action's own resolution as that person, which covers a gated field and a
    related record they cannot read. The step tests the question again, under
    the record's lock, before it applies an answer; that test decides. This one
    spares the person an answer that would be discarded.
    """

    class Meta:
        abstract = True

    def validate_verdict(self, chosen: tuple[Any, ...], *, actor: Any) -> None:
        super().validate_verdict(chosen, actor=actor)
        # Read as the system: the person answering need not be able to see the run that asked.
        steps = apps.get_model("workflows", "StepRun").system_queryset().filter(decision_id=self.pk)
        with system_context(reason="workflows_checklists.validate_verdict"):
            asked = [
                (step, step.run.subject) for step in steps.select_related("run__run_as")
                if issubclass(step.step, RunChecklistItem)
            ]
        if not asked:
            return
        for step, record in asked:
            item = RunChecklistItem.parse_input(step.input)
            if record is None or not record.checklist_question_stands(
                item.key, revision=item.revision, basis=(step.state or {}).get("basis"), actor=step.run.run_as,
            ):
                raise ValidationError("The record changed after this question was asked. Answer its current question.")
        links = {link.record_public_id: link for link in self.records.with_actor(actor).all()}
        try:
            for alternative in chosen:
                for identity, actions in alternative.actions.items():
                    record = self.action_record(links.get(identity), actions, actor=actor)
                    with actor_context(actor):
                        actions.resolve(record, context={"actor": actor}, values=None)
        except (ValueError, ObjectDoesNotExist, PermissionDenied) as error:
            raise ValidationError("This answer changes a record you may not change.") from error
