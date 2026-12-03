"""Record-side contract for checklist items run as workflow steps.

A model composes :class:`ChecklistRunSubject` beside ``ChecklistMixin``, names
its check workflow and implements the rule of each item. This module imports
nothing from the workflow engine, so a product's models may import it.
"""

from __future__ import annotations

from enum import StrEnum
from inspect import getattr_static
from typing import Any, ClassVar, cast

from django.apps import apps
from django.core import checks
from rebac import actor_context

from angee.checklists.contracts import ChecklistWait
from angee.checklists.models import ChecklistMixin
from angee.decisions.contracts import DecisionRequest
from angee.jobs.enqueue import enqueue_task

REFRESH_TASK = "workflows_checklists.refresh"


class ItemOutcome(StrEnum):
    """How one item ended in its run; only ``DONE`` finished the item at its content token."""

    DONE = "done"
    ADVANCED = "advanced"
    STALE = "stale"


class ChecklistRunSubject:
    """A record whose declared checklist items run together in one workflow run per content token.

    Place it before ``ChecklistMixin`` and the model base. Declare the installed
    workflow's key in ``checklist_workflow_key``: that workflow maps the
    ``checklist_item`` step over the items it is started with, and its service
    user is the one principal every run of this record's checklist acts as.
    Implement ``ChecklistMixin.checklist_finding`` for every declared item, and
    the two methods below for the items that can resolve themselves or ask a
    person.
    """

    checklist_workflow_key: ClassVar[str]

    def checklist_resolve(self, key: str, *, actor: Any) -> DecisionRequest | None:
        """Resolve what item ``key`` can resolve without a person, through this record's own verbs.

        Return the question a person could answer for the rest, or ``None`` when
        there is nothing to ask. Every alternative of a returned question carries
        the outcome ``done``. A resolution converges: called again on unchanged
        facts it writes nothing.
        """

        return None

    def checklist_question_basis(self, key: str, *, actor: Any) -> str | None:
        """Return a digest of what item ``key``'s question is asked on, or ``None``.

        It only reads and does not depend on :meth:`checklist_resolve` having
        run. ``None`` means the question does not outlive a change of this
        record's content token. It is called by the item step and again when a
        person answers, under different ambient scopes, so it reads through
        ``actor`` or structurally and never through the ambient scope.
        """

        return None

    def checklist_question_stands(self, key: str, *, revision: str, basis: str | None, actor: Any) -> bool:
        """Whether a question asked at ``revision`` on ``basis`` may still be answered.

        With a basis, the basis must be unchanged; without one, the record must
        still be at the content token the question was asked at.
        """

        if basis is not None:
            return self.checklist_question_basis(key, actor=actor) == basis
        with actor_context(actor):
            return bool(cast(Any, self).checklist_revision() == revision)

    def checklist_waiting(self, *, actor: Any) -> dict[str, ChecklistWait]:
        """Each item whose row in this record's open check run waits on a question, as ``actor`` may know it.

        A reader who may read the question gets it to open and the people it is
        put to; one who may also answer it is told so. A reader who may not read
        it learns only that the item waits on an answer.
        """

        record = cast(Any, self)
        runs = apps.get_model("workflows", "WorkflowRun").system_queryset().for_subject(record).filter(
            version__workflow__key=self.checklist_workflow_key, parent_step__isnull=True, finished_at__isnull=True,
        )
        rows = apps.get_model("workflows", "StepRun").system_queryset().filter(
            run__in=runs, status="waiting", decision__isnull=False,
        ).order_by("pk").values_list("input", "decision_id")
        asked = {
            item["key"]: decision_id for item, decision_id in rows
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        }
        if not asked:
            return {}
        questions = apps.get_model("decisions", "Decision").objects.with_actor(actor).filter(
            pk__in=asked.values(),
        ).prefetch_related("assignees")
        readable = {question.pk: question for question in questions}
        waits = {}
        for key, decision_id in asked.items():
            question = readable.get(decision_id)
            waits[key] = ChecklistWait() if question is None else ChecklistWait(
                record=question,
                people=tuple(str(person) for person in question.assignees.all()),
                mine=bool(question.is_open and question.with_actor(actor).has_access("act")),
            )
        return waits

    def refresh_checklist(self) -> None:
        """Ask for this record's checklist to be run at its current content token.

        Call it when the record is created and whenever something its content
        token covers changes. A worker acts on it once the caller's transaction
        has committed, so it holds none of the caller's locks; this returns at
        once. Nothing starts while a run for the current token is open or every
        item already has a current result, so repeating the call is harmless.
        """

        record = cast(Any, self)
        enqueue_task(REFRESH_TASK, kwargs={"model_label": record._meta.label, "object_id": record.pk}, robust=True)


def check_checklist_run_subjects(**kwargs: Any) -> list[checks.CheckMessage]:
    """Reject a model that opts in without a checklist, an item rule or a workflow key."""

    del kwargs
    errors: list[checks.CheckMessage] = []
    for model in apps.get_models():
        if not issubclass(model, ChecklistRunSubject):
            continue
        if not issubclass(model, ChecklistMixin):
            errors.append(checks.Error(
                f"{model._meta.label} must compose ChecklistMixin.", obj=model, id="workflows_checklists.E001",
            ))
            continue
        if getattr_static(model, "checklist_finding") is getattr_static(ChecklistMixin, "checklist_finding"):
            errors.append(checks.Error(
                f"{model._meta.label} must implement checklist_finding().", obj=model, id="workflows_checklists.E002",
            ))
        key = getattr(model, "checklist_workflow_key", None)
        if not isinstance(key, str) or not key:
            errors.append(checks.Error(
                f"{model._meta.label} must declare checklist_workflow_key.", obj=model, id="workflows_checklists.E003",
            ))
    return errors
