"""Workflow runs on the record timeline: one event per run per record it worked on."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from functools import cached_property
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models.functions import Coalesce
from django.db.models.lookups import Exact
from django.utils.translation import gettext as _
from rebac import GenericTarget, generic_target, system_context

from angee.base.pagination import clamp_page_size
from angee.graphql.relations import with_record_reference_access
from angee.timeline.kinds import Presentation, RecordIdentity, TimelineKind, actor_label
from angee.workflows.states import RunStatus, StepRunStatus, WaitingKind

KIND = "workflows.run"
RUN_MODEL = "workflows.WorkflowRun"
WAITS = "timeline_waits"
"""Where a run read for a reader carries its waiting step rows (:func:`waits_prefetch`)."""

_WAIT_URGENCY = (WaitingKind.ERROR, WaitingKind.RUN, WaitingKind.DECISION, WaitingKind.RECORD, WaitingKind.TIME)
"""Which wait a line names when a run has several: an error, another run, a person, then the rest."""


def waits_prefetch(actor: Any) -> models.Prefetch:
    """A run's waiting step rows in graph order, each with its question as ``actor`` may read it.

    The rows are a fact of the run, so they are read unscoped. A question the
    actor may not read comes back as ``None``, and its line then names nobody.
    """

    decision = apps.get_model("decisions", "Decision")
    questions = decision.objects.with_actor(actor).prefetch_related(*decision.assignee_scopes())
    waiting = apps.get_model("workflows", "StepRun").system_queryset().filter(
        status=StepRunStatus.WAITING,
    ).defer("output", "state", "notes").order_by("rank", "map_index").prefetch_related(
        models.Prefetch("decision", queryset=questions),
    )
    return models.Prefetch("step_runs", queryset=waiting, to_attr=WAITS)


def run_summary(run: Any) -> str:
    """Say in one line where a run stands, for a reader of the record it is about.

    A finished run says its outcome, or why it failed. An open one says how far
    a mapped step is and what it waits on, naming the people asked when the
    reader may see the question, and the step by its reader's name
    (``StepRun.label``). ``run`` carries its waiting rows (:func:`waits_prefetch`).
    """

    if run.status == RunStatus.SUCCEEDED:
        return str(run.outcome_label or _("Done"))
    if run.status == RunStatus.FAILED:
        reason = run.failure_reason
        return _("Failed: %(reason)s") % {"reason": reason} if reason else _("Failed")
    if run.status == RunStatus.CANCELED:
        return _("Stopped")
    if run.status == RunStatus.INTERRUPTED:
        return _("Interrupted")
    waits = [row for row in getattr(run, WAITS, ()) if row.waiting_kind in _WAIT_URGENCY]
    progress = next((
        _("%(settled)s of %(total)s done") % {"settled": row.map_settled, "total": row.map_total}
        for row in getattr(run, WAITS, ()) if row.waiting_kind == WaitingKind.MAP
    ), "")
    if not waits:
        return progress or _("In progress")
    kind = min((row.waiting_kind for row in waits), key=_WAIT_URGENCY.index)
    held = [row for row in waits if row.waiting_kind == kind]
    first = held[0]
    names = ""
    if kind == WaitingKind.DECISION:
        people = dict.fromkeys(
            actor_label(user) for row in held if row.decision is not None for user in row.decision.assigned_people.all()
        )
        names = ", ".join(name for name in people if name)
    waiting = {
        WaitingKind.ERROR: _("Stopped on an error"),
        WaitingKind.RUN: _("Waiting for another run"),
        WaitingKind.DECISION: _("Waiting for %(names)s") % {"names": names} if names else _("Waiting for an answer"),
        WaitingKind.RECORD: _("Waiting for a change"),
        WaitingKind.TIME: _("Waiting"),
    }[kind]
    what = first.label if len(held) == 1 else _("%(label)s and %(count)s more") % {
        "label": first.label, "count": len(held) - 1,
    }
    line = f"{waiting}: {what}"
    return f"{progress} · {line}" if progress else line


def run_records(run: Any) -> list[RecordIdentity]:
    """The records a run is about: its subject, the rows its steps retained, and its parent run.

    Each is an identity, deduped; notification delivery resolves merge redirects. The run
    itself is never among them, so a run never lists itself on its own page.
    Timeline invalidation owns the audited system context for these relation reads.
    """

    seen: set[tuple[int, Any]] = set()
    records: list[RecordIdentity] = []

    def add(content_type_id: int, object_id: Any) -> None:
        if (content_type_id, object_id) in seen:
            return
        content_type = apps.get_model("contenttypes", "ContentType").objects.get_for_id(content_type_id)
        model = content_type.model_class()
        if model is None:
            return
        if model._meta.label == RUN_MODEL and object_id == run.pk:
            return
        seen.add((content_type_id, object_id))
        records.append((model, int(object_id)))

    if run.subject_content_type_id and run.subject_object_id:
        add(run.subject_content_type_id, run.subject_object_id)
    evidence = apps.get_model("workflows", "StepRecord").objects.filter(run_id=run.pk)
    for content_type_id, object_id in evidence.order_by().values_list("content_type_id", "object_id").distinct():
        add(content_type_id, object_id)
    if run.parent_step_id:
        parent_run_id = (
            apps.get_model("workflows", "StepRun").objects
            .filter(pk=run.parent_step_id).values_list("run_id", flat=True).first()
        )
        if parent_run_id:
            run_type = apps.get_model("contenttypes", "ContentType").objects.get_for_model(
                apps.get_model("workflows", "WorkflowRun"), for_concrete_model=False,
            )
            add(run_type.pk, parent_run_id)
    return records


class RunKind(TimelineKind):
    """The runs that worked on a record: one line per workflow and subject, earlier finished runs folded under it.

    A workflow that runs again for the same subject, once per revision say, would
    otherwise bury its current run under its history. Runs of one workflow on
    different subjects (a mail's text and its attachment, each read as a source)
    keep a line each, so one subject's outcome never hides another's. A run still
    open keeps its own line, so a question it waits on is never hidden.
    """

    id = KIND
    sequence = 10
    source_models = (RUN_MODEL, "workflows.StepRun", "workflows.StepRecord")

    def eligible(self, model: type[models.Model]) -> bool:
        return True

    def occurrences(self, record: Any) -> models.QuerySet:
        run = apps.get_model("workflows", "WorkflowRun")
        return run._base_manager.filter(self._record_filter(record))

    def _record_filter(self, record: Any) -> models.Q:
        run = apps.get_model("workflows", "WorkflowRun")
        predicate = run.objects.about_filter(record)
        if isinstance(record, run):
            predicate = (predicate | models.Q(parent_step__run=record)) & ~models.Q(pk=record.pk)
        return predicate

    def queryset(self, record: Any, actor: Any) -> models.QuerySet:
        runs = apps.get_model("workflows", "WorkflowRun").objects.with_actor(actor)
        rows = runs.filter(self._record_filter(record)).distinct().scoped()
        return rows.select_related("version__workflow", "run_as").prefetch_related(waits_prefetch(actor))

    def fold(self, record: Any) -> tuple[Any, Any]:
        """Fold a finished run under the newest run of its workflow on the same subject about this record."""
        run = apps.get_model("workflows", "WorkflowRun")
        newest = run._base_manager.filter(
            self._record_filter(record),
            # A subjectless run reads as subject 0, which no row has, so subjectless runs share one line.
            Exact(Coalesce("subject_content_type_id", 0), Coalesce(models.OuterRef("subject_content_type_id"), 0)),
            Exact(Coalesce("subject_object_id", 0), Coalesce(models.OuterRef("subject_object_id"), 0)),
            version__workflow=models.OuterRef("version__workflow"), pk__gt=models.OuterRef("pk"),
        ).order_by("-pk").values("pk")[:1]
        finished = models.Q(status__in=RunStatus.terminal_values())
        return (
            models.Case(
                models.When(finished, then=models.Value(ContentType.objects.get_for_model(run).pk)),
                output_field=models.IntegerField(),
            ),
            models.Case(models.When(finished, then=models.Subquery(newest)), output_field=models.BigIntegerField()),
        )

    def waiting_on(self, record: Any, actor: Any) -> models.QuerySet | None:
        run = apps.get_model("workflows", "WorkflowRun")
        waiting = models.Q(
            status=RunStatus.WAITING,
            step_runs__status=StepRunStatus.WAITING,
            step_runs__waiting_kind=WaitingKind.DECISION,
        )
        if not run._base_manager.filter(self._record_filter(record), waiting).exists():
            return None
        decisions = apps.get_model("decisions", "Decision").objects.waiting_on(actor)
        return run._base_manager.filter(waiting, step_runs__decision__in=decisions.values("pk"))

    def targets(self, row: Any) -> Iterable[models.Model]:
        return (row,) if row._meta.label == RUN_MODEL else apps.get_model(
            "workflows", "WorkflowRun",
        ).objects.filter(pk=row.run_id)

    def records(self, run: Any) -> Iterable[RecordIdentity]:
        return run_records(run)

    def present(self, rows: Iterable[Any]) -> dict[int, Presentation]:
        return {
            run.pk: Presentation(run.version.workflow.name, run_summary(run), actor_label(run.run_as))
            for run in rows
        }


RECORD_RUN_LIMIT = 20
"""The newest runs a record's timeline lists, and so the most its Runs group counts."""


class TimelineSelection:
    """Read and group a record selection's runs, open decisions and attention."""

    def __init__(
        self, records: Sequence[models.Model], actor: Any, *, run_limit: int = RECORD_RUN_LIMIT,
        run: models.Model | None = None,
    ) -> None:
        self.records = records
        self.actor = actor
        self.run_limit = clamp_page_size(run_limit)
        self.run = run
        """A run to list with the first record whatever its age: the one a reader opened."""
        self.targets = tuple(dict.fromkeys(generic_target(record) for record in records))

    @cached_property
    def runs(self) -> models.QuerySet:
        """The run-owner selection, read only for what :meth:`entries` groups by.

        Ancestry groups by the parent run's id, so no parent step row is loaded; a
        schema reads the grouped runs' own fields through its optimizer.
        """

        runs = apps.get_model("workflows", "WorkflowRun").objects.with_actor(self.actor)
        selected = runs.about(self.records, limit=self.run_limit)
        if self.run is not None:
            selected = runs.filter(models.Q(pk__in=selected.order_by().values("pk")) | models.Q(pk=self.run.pk))
        return selected.order_by("-created_at", "-pk").only(
            "subject_content_type_id", "subject_object_id",
        ).annotate(_parent_run_id=models.F("parent_step__run_id")).prefetch_related("records")

    @cached_property
    def open_decision_count(self) -> int:
        """Preserve record-level attention independently of question readability."""

        decisions = apps.get_model("decisions", "Decision")
        with system_context(reason="workflows.timeline.selection_attention"):
            return int(decisions.objects.open_for(*self.records).count())

    def entries(self, runs: Sequence[Any]) -> Iterator[tuple[GenericTarget, list[Any], list[Any]]]:
        """Group selected runs with their ancestors and readable open decisions."""

        decisions = apps.get_model("decisions", "Decision").objects.with_actor(self.actor)
        questions = list(decisions.open_for(*self.records))
        if questions:
            links = apps.get_model("decisions", "DecisionRecord").objects.with_actor(self.actor)
            # The schema hands these rows to ``DecisionType`` as a plain list, which no
            # field hint reaches, so their per-reader answers are read here in one batch each.
            models.prefetch_related_objects(questions, models.Prefetch(
                "records", queryset=with_record_reference_access(links),
            ), *decisions.model.reader_prefetches(self.actor))
        by_run = {run.pk: run for run in runs}
        named = by_run.get(self.run.pk) if self.run is not None else None
        for position, target in enumerate(self.targets):
            identity = (target.content_type.pk, target.object_id)
            selected = {run.pk for run in runs if (
                (run.subject_content_type_id, run.subject_object_id) == identity
                or any((link.content_type_id, link.object_id) == identity for link in run.records.all()))}
            for run_id in tuple(selected):
                run = by_run[run_id]
                while run._parent_run_id in by_run:
                    run = by_run[run._parent_run_id]
                    if run.pk in selected:
                        break
                    selected.add(run.pk)
            listed = [run for run in runs if run.pk in selected][:self.run_limit]
            if named is not None and position == 0 and named not in listed:
                listed.append(named)
            yield (
                target,
                list(reversed(listed)),
                [decision for decision in questions if any(
                    (link.content_type_id, link.object_id) == identity for link in decision.records.all())],
            )


def timeline_kinds() -> tuple[TimelineKind, ...]:
    return (RunKind(),)
