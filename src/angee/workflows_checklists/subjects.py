"""Record-side contract for checklist items run as workflow steps.

A model composes :class:`ChecklistRunSubject` beside ``ChecklistMixin``, names
its check workflow and implements the rule of each item. This module imports
nothing from the workflow engine, so a product's models may import it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from functools import partial, reduce
from inspect import getattr_static
from operator import attrgetter, or_
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.apps import apps
from django.core import checks
from django.db import models, transaction
from rebac import actor_context

from angee.checklists.contracts import ChecklistWait
from angee.checklists.managers import publishing_state
from angee.checklists.models import ChecklistMixin
from angee.decisions.contracts import DecisionRequest
from angee.jobs.enqueue import enqueue_task

if TYPE_CHECKING:
    from rebac import RebacMixin

    class _ChecklistHost(ChecklistMixin, RebacMixin): ...
else:
    _ChecklistHost = object

REFRESH_TASK = "workflows_checklists.refresh"
SWEEP_TASK = "workflows_checklists.sweep"


class ItemOutcome(StrEnum):
    """How one item ended in its run; only ``DONE`` finished the item at its content token."""

    DONE = "done"
    ADVANCED = "advanced"
    STALE = "stale"


class ChecklistRunSubject(_ChecklistHost):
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
    checklist_state_kept: ClassVar[bool] = True
    """Its refresh and its sweep reach every change of its token, so its checklist state is stored.

    The sweep's selection and :meth:`checklist_in_flight_page` read that state.
    """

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

    def checklist_waiting(self, *, actor: Any) -> Mapping[str, ChecklistWait]:
        """Each item whose row in this record's open check run waits on a question, as ``actor`` may know it.

        A reader who may read the question gets it to open and the people it is
        put to; one who may also answer it is told so. A reader who may not read
        it learns only that the item waits on an answer.
        """

        return type(self).checklist_waiting_page([self], actor=actor)[cast(Any, self).pk]

    @classmethod
    def checklist_waiting_page(cls, records: Sequence[Any], *, actor: Any) -> dict[Any, dict[str, ChecklistWait]]:
        """:meth:`checklist_waiting` for every one of ``records``, by primary key, in a handful of statements.

        The open check runs, their waiting rows, the questions ``actor`` may read
        with the people each is put to, and the ones ``actor`` may answer are
        each read once, however many records are listed.
        """

        waits: dict[Any, dict[str, ChecklistWait]] = {record.pk: {} for record in records}
        if not records:
            return waits
        run_model = apps.get_model("workflows", "WorkflowRun")
        runs = run_model.system_queryset().filter(
            reduce(or_, (run_model.record_filter(record) for record in records)),
            version__workflow__key=cls.checklist_workflow_key, parent_step__isnull=True, finished_at__isnull=True,
        )
        rows = apps.get_model("workflows", "StepRun").system_queryset().filter(
            run__in=runs, status="waiting", decision__isnull=False,
        ).order_by("pk").values_list("run__subject_object_id", "input", "decision_id")
        by_subject = {str(record.pk): record.pk for record in records}
        asked: dict[Any, dict[str, Any]] = {}
        for subject, item, decision_id in rows:
            if isinstance(item, dict) and isinstance(item.get("key"), str) and str(subject) in by_subject:
                asked.setdefault(by_subject[str(subject)], {})[item["key"]] = decision_id
        if not asked:
            return waits
        questions = apps.get_model("decisions", "Decision").objects.with_actor(actor)
        readable = {
            question.pk: question for question in questions.filter(
                pk__in={decision_id for keys in asked.values() for decision_id in keys.values()},
            ).prefetch_related(*questions.model.assignee_scopes())
        }
        answerable = set(
            questions.with_action("write").open().filter(pk__in=readable).values_list("pk", flat=True),
        ) if readable else set()
        for pk, keys in asked.items():
            for key, decision_id in keys.items():
                question = readable.get(decision_id)
                waits[pk][key] = ChecklistWait() if question is None else ChecklistWait(
                    record=question,
                    people=tuple(str(person) for person in question.assigned_people.all()),
                    mine=decision_id in answerable,
                )
        return waits

    def checklist_in_flight(self) -> str | None:
        """Whether this record's checks are under way: ``running``, ``pending`` or ``None``.

        See :meth:`checklist_in_flight_page`, which this asks for the one record.
        """

        return type(self).checklist_in_flight_page([self]).get(cast(Any, self).pk)

    @classmethod
    def checklist_in_flight_page(
        cls, records: Sequence[Any], *, actor: Any = None,
    ) -> dict[Any, str]:
        """For each of ``records`` whose checks are under way, by primary key: ``running`` or ``pending``.

        ``running`` while a check run of the record is open. ``pending`` when none
        is, the record is offered (:meth:`checklist_sweep_records`) and its stored
        checklist state says a declared item has no result at its token or does
        not follow its selection yet, or it has no results at all and a token
        (``ChecklistStateManager.incomplete``): a refresh is due, and the
        scheduled sweep starts it within a minute. A
        record without a token is never pending, since the sweep never checks
        it. So a reader is told the checks are being run between one run and the
        next, not that they are unsettled. Like the statuses beside
        it, it reads the stored state, so a change of the token the sweep has not
        reached yet is not pending yet. Read as the system, in two statements
        whatever the number of records, and a third for records never checked: it
        is no reader's fact which run is open.
        """

        if not records:
            return {}
        if actor is not None:
            # Page ids bound the selection; the native home read still admits
            # each subject. Completion below remains system-owned sweep state,
            # independent of a reader's visibility of individual findings.
            readable = set(cls.objects.with_actor(actor).with_action("read").filter(
                pk__in=[record.pk for record in records],
            ).values_list("pk", flat=True))
            records = [record for record in records if record.pk in readable]
            if not records:
                return {}
        run_model = apps.get_model("workflows", "WorkflowRun")
        by_subject = {str(record.pk): record.pk for record in records}
        opened = run_model.system_queryset().filter(
            reduce(or_, (run_model.record_filter(record) for record in records)),
            version__workflow__key=cls.checklist_workflow_key, parent_step__isnull=True, finished_at__isnull=True,
        ).values_list("subject_object_id", flat=True)
        under_way = {by_subject[str(subject)]: "running" for subject in opened if str(subject) in by_subject}
        rest = [record.pk for record in records if record.pk not in under_way]
        if rest:
            offered = cls.checklist_sweep_records().filter(pk__in=rest)
            due = apps.get_model("checklists", "ChecklistState").objects.incomplete(offered)
            under_way.update(dict.fromkeys(due, "pending"))
        return under_way

    def refresh_checklist(self) -> None:
        """Ask for this record's checklist to be run at its current content token.

        Call it when the record is created and whenever something its content
        token or its selection covers changes. A worker acts on it once the
        caller's transaction has committed, so it holds none of the caller's
        locks; this returns at once. Nothing starts while a run for the current
        token is open or every item already has a current result, so repeating
        the call is harmless. A call made while the checklist owner publishes a
        change of the stored checklist states is dropped: that change is the
        state's, which no token reads (``angee.checklists.managers.publishing_state``).
        """

        if publishing_state.get():
            return
        record = cast(Any, self)
        enqueue_task(REFRESH_TASK, kwargs={"model_label": record._meta.label, "object_id": record.pk}, robust=True)

    @classmethod
    def refresh_checklists(cls) -> None:
        """Ask for every record of this model whose checklist is out of date to be refreshed.

        Call it when something a content token or a selection may cover
        changed and the caller cannot say for which records: a row another table
        keeps, that the token or the selection reads. Once the caller's
        transaction has committed, one sweep reads every offered record's token
        and selection, and refreshes only the records whose token moved or whose
        selection is not applied. Calls made before that sweep begins share it,
        so a burst of them costs one sweep and at most one more. The writer that
        knows its record still calls :meth:`refresh_checklist`. Like it, a call
        made while the checklist owner publishes a change of the stored
        checklist states is dropped.
        """

        if publishing_state.get():
            return
        transaction.on_commit(partial(request_sweep, cast(Any, cls)), robust=True)

    @classmethod
    def checklist_closed_expression(cls) -> models.Expression | None:
        """A record whose checklist no longer runs is closed: its last results are history, not stale.

        The records :meth:`checklist_sweep_records` leaves out, a posted bill
        say, keep the checks they were decided on after their token moves.
        """

        offered = cls.checklist_sweep_records().order_by().values("pk")
        return models.ExpressionWrapper(~models.Q(pk__in=offered), output_field=models.BooleanField())

    @classmethod
    def checklist_sweep_records(cls) -> models.QuerySet[Any]:
        """Return the records whose checklist may run: every record, unless the model narrows it.

        Leave out the records whose checklist must not run (again), closed
        ones say, or one still being written, by a condition on the record's
        own columns. A sweep selects from it, and a refresh of one record
        starts no run for a record it leaves out, so a refresh asked for while
        a record was in and run after it left starts nothing. It is read as the
        system, so return it unscoped, as the default does. The default leaves
        out a record merged into another.
        """

        return cast(Any, cls)._base_manager.canonical()


def checklist_run_subjects() -> list[type[models.Model]]:
    """Every installed model that runs its checklist as workflow steps, by label."""

    subjects = (
        model for model in apps.get_models() if issubclass(model, ChecklistRunSubject) and not model._meta.proxy
    )
    return sorted(subjects, key=attrgetter("_meta.label"))


def request_sweep(model: type[models.Model]) -> None:
    """Mark ``model``'s records due a sweep that reads every token, and send its task if this call marked them.

    A mark already set means a task was sent that has not begun its sweep, and
    that sweep will see what this caller committed. The task that stands
    behind a mark never lapses; a mark whose task was lost is taken by the
    next drain (:func:`request_drain`), the scheduled one within a minute.
    """

    if apps.get_model("workflows_checklists", "ChecklistSweep").objects.request(model):
        enqueue_task(SWEEP_TASK, kwargs={"model_label": model._meta.label}, robust=True)


def request_drain(model: type[models.Model], *, expires: float | None = None) -> None:
    """Send a sweep of ``model`` that sets no mark: it refreshes what the stored states say is due.

    It reads every token only if a request's mark is set when it begins.
    ``expires``, in seconds, lets a scheduled drain lapse with its tick.
    """

    enqueue_task(SWEEP_TASK, kwargs={"model_label": model._meta.label}, expires=expires, robust=True)


def check_checklist_run_subjects(**kwargs: Any) -> list[checks.CheckMessage]:
    """Reject a model that opts in without a checklist, an item rule, a workflow key or its stored state."""

    del kwargs
    errors: list[checks.CheckMessage] = []
    for model in checklist_run_subjects():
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
        if not model.checklist_state_kept:
            errors.append(checks.Error(
                f"{model._meta.label} runs its checklist as steps but keeps no checklist state.",
                hint="Leave checklist_state_kept as ChecklistRunSubject sets it: the sweep and in-flight read it.",
                obj=model, id="workflows_checklists.E004",
            ))
    return errors
