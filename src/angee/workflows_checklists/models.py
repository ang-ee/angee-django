"""The bridge's own rows: whether a model is due a full pass of its sweep, and the refusal of a late answer."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import models
from django_compose.models import Composable
from rebac import actor_context, system_context

from angee.base.fields import ModelLabelField
from angee.base.managers import AngeeManager
from angee.base.models.base import AngeeModel
from angee.workflows_checklists.steps import RunChecklistItem
from angee.workflows_checklists.subjects import ChecklistRunSubject

MAY_NOT_CHANGE = "This answer changes a record you may not change."


class ChecklistSweepManager[SweepT: ChecklistSweep](AngeeManager[SweepT]):
    """Owns the one due flag per subject model.

    Not a GraphQL surface: the rows are internal bookkeeping, written whoever
    the ambient actor is.
    """

    def request(self, model: type[models.Model]) -> bool:
        """Set ``model`` due a full pass; true when this call set it.

        Only the caller that set it sends the sweep's task. A model found due
        was set so for a sweep that has not begun, and a sweep clears the flag
        before it reads, so that sweep also sees what this caller committed.
        """

        rows = self.model._base_manager.filter(model_label=model._meta.label)
        due = rows.values_list("due", flat=True).first()
        if due is None:
            return bool(rows.get_or_create(model_label=model._meta.label, defaults={"due": True})[1])
        return not due and bool(rows.filter(due=False).update(due=True))

    def take(self, model: type[models.Model]) -> bool:
        """Clear ``model``'s due flag as a sweep begins; true when it was due a full pass."""

        return bool(self.model._base_manager.filter(model_label=model._meta.label, due=True).update(due=False))

    def unreachable(self, model: type[models.Model]) -> dict[str, str]:
        """The records of ``model`` a sweep found outside its check workflow's reach, each with the token it found."""

        rows = self.model._base_manager.filter(model_label=model._meta.label)
        return dict(rows.values_list("unreachable", flat=True).first() or {})

    def remember_unreachable(self, model: type[models.Model], records: dict[str, str]) -> None:
        """Keep ``records``, by primary key, as ``model``'s records outside the reach, each at the token found."""

        rows = self.model._base_manager.filter(model_label=model._meta.label)
        if not rows.update(unreachable=records):
            rows.get_or_create(model_label=model._meta.label, defaults={"unreachable": records})


class ChecklistSweep(AngeeModel, concrete=True):
    """Whether one subject model is due a full pass of its sweep: ``due``.

    Internal to the bridge: no sqid, no GraphQL surface, no REBAC resource
    type. It makes a burst of requests one sweep: the first request sets the
    model due and sends the task, the rest find it due, and the sweep clears
    the flag before it reads, so every request made until then is covered.
    ``unreachable`` keeps, by primary key, the records a sweep found outside the
    check workflow's reach, each with the token it found: the drain leaves them
    until that token moves, and the full pass takes them again.
    """

    model_label = ModelLabelField(max_length=200, unique=True)
    due = models.BooleanField(default=False)
    unreachable = models.JSONField(default=dict, db_default={})

    objects = ChecklistSweepManager()

    class Meta:
        """Django model options for a sweep's due flag."""

        abstract = True

    def __str__(self) -> str:
        """Return a readable label for Django displays."""

        return f"{self.model_label}: {'due' if self.due else 'swept'}"


class StandingChecklistQuestion(Composable, extends="decisions.Decision"):
    """Tell the person at once when the answer they are giving could not be applied.

    Two things can stand in its way: the record moved on from the question, or
    the answer changes something the person may not change, and a checklist
    item's answer is applied as the person who gave it. The second test is the
    one applying makes: write on each record a chosen action changes, the
    action's own resolution as that person, which covers a gated field and a
    related record they cannot read, and the guard of a method the action
    calls, whose own sentence the person is given. The step tests the question again, under
    the record's lock, before it applies an answer; that test decides. This one
    spares the person an answer that would be discarded.
    """

    class Meta:
        abstract = True

    def validate_verdict(self, chosen: tuple[Any, ...], *, actor: Any) -> None:
        super().validate_verdict(chosen, actor=actor)
        # Read as the system: the person answering need not be able to see the run that asked. Only the
        # newest step waiting on the question applies its answer: an earlier run's step has handed it on.
        steps = apps.get_model("workflows", "StepRun").system_queryset().filter(
            decision_id=self.pk, status="waiting",
        ).order_by("-run_id")[:1]
        with system_context(reason="workflows_checklists.validate_verdict"):
            asked = [
                (step, self._asked_about(step.run)) for step in steps.select_related("run__run_as")
                if issubclass(step.step, RunChecklistItem)
            ]
        if not asked:
            return
        for step, record in asked:
            item = RunChecklistItem.parse_input(step.input)
            if not isinstance(record, ChecklistRunSubject) or not record.checklist_question_stands(
                item.key, revision=item.revision, basis=(step.state or {}).get("basis"), actor=step.run.run_as,
            ):
                raise ValidationError("The record changed after this question was asked. Answer its current question.")
        links = {link.record_public_id: link for link in self.records.with_actor(actor).all()}
        for alternative in chosen:
            for identity, actions in alternative.actions.items():
                try:
                    record = self.action_record(links.get(identity), actions, actor=actor)
                    with actor_context(actor):
                        actions.resolve(record, context={"actor": actor}, values=None)
                except (ValueError, ObjectDoesNotExist, PermissionDenied) as error:
                    raise ValidationError(MAY_NOT_CHANGE) from error
                try:
                    actions.guard(record, actor=actor)
                except PermissionDenied as refused:
                    # The method's own guard wrote this sentence for the person answering.
                    raise ValidationError(str(refused) or MAY_NOT_CHANGE) from refused

    @staticmethod
    def _asked_about(run: Any) -> Any:
        """The record a run's items act on, as its workflow declares it; ``None`` once it is gone.

        The run's generic reference names the canonical row, which for a model
        that extends another model's table is the parent and has no item rules.
        """
        try:
            return run.declared_subject()
        except ObjectDoesNotExist:
            return None
