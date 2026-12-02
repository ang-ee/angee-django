"""Record-side contract for checklist items run as workflow steps.

A model composes :class:`ChecklistRunSubject` beside ``ChecklistMixin``, names
its check workflow and implements the rule of each item. This module imports the
engine's own record-side contract, ``angee.workflows.subjects``, and nothing
else from the engine, so a product's models may import it.
"""

from __future__ import annotations

from enum import StrEnum
from inspect import getattr_static
from typing import Any, ClassVar, cast

from django.apps import apps
from django.core import checks
from rebac import actor_context

from angee.checklists.models import ChecklistMixin
from angee.decisions.contracts import DecisionRequest
from angee.jobs.enqueue import enqueue_task
from angee.workflows.subjects import RunSubject

REFRESH_TASK = "workflows_checklists.refresh"
REFRESH_EXPIRES_SECONDS = 600
"""A pass no worker picked up in this time is dropped; any later pass does the same work."""


class ItemOutcome(StrEnum):
    """How one item's run ended; only ``DONE`` finished the item at its content token."""

    DONE = "done"
    ADVANCED = "advanced"
    STALE = "stale"


class ChecklistRunSubject(RunSubject):
    """A record whose declared checklist items run as steps of its check workflow.

    Place it before ``ChecklistMixin`` and the model base. Declare the installed
    workflow's key in ``checklist_workflow_key``; that workflow has one node
    whose step is ``checklist_item``, and its service user is the one principal
    every run of this record's checklist is started as. Implement
    ``ChecklistMixin.checklist_finding`` for every declared item, and the two
    methods below for the items that can resolve themselves or ask a person.

    A model with its own ``admit_run`` or ``settle_run`` for other root
    workflows calls ``super()`` in both; these hooks do nothing for other
    workflows' runs.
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
        record's content token.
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

    def refresh_checklist(self) -> None:
        """Ask for one pass that brings this record's checklist runs up to date.

        The pass runs in a worker once the caller's transaction has committed, so
        it holds none of the caller's locks; this returns at once. A pass starts
        the items that need a run at the current content token and cancels runs
        left waiting on another one. Repeating the call is harmless.
        """

        enqueue_task(
            REFRESH_TASK, kwargs={"model_label": self._meta.label, "object_id": self.pk},  # type: ignore[attr-defined]
            expires=REFRESH_EXPIRES_SECONDS, robust=True,
        )

    def admit_run(self, run: Any) -> None:
        """Admit every run: a run that is out of date ends ``stale`` in its own step."""

    def settle_run(self, run: Any, status: str) -> None:
        """Ask for one pass after one of this record's checklist runs ends unfinished.

        A run whose step ended ``done`` finished its item and needs nothing. The
        hook only reads the ended run and registers an after-commit send.
        """

        del status
        if run.version.workflow.key != self.checklist_workflow_key:
            return
        if set(run.step_runs.values_list("outcome", flat=True)) != {ItemOutcome.DONE}:
            self.refresh_checklist()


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
