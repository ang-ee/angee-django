"""Keep one run of a record's checklist open at its current content token.

The workflow itself does the work: its map runs each item, collects a failed
one and reports every item's outcome on the run. This module only decides
whether a run is needed, which items it carries, and which earlier run to end,
for one record or, in a sweep, for every record of a model that needs it.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from hashlib import sha256
from time import monotonic
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.db.models.fields.json import KT
from django.db.models.functions import JSONObject
from rebac import actor_context, evaluator_scope, system_context

from angee.base.expressions import JSONArraySubquery
from angee.base.locks import LockKey, record_lock_key, task_lock
from angee.base.models.merge import MergeableMixin
from angee.base.refs import generic_pointer_model
from angee.checklists.contracts import ChecklistStatus
from angee.checklists.managers import SwitchedOffChecklistItem
from angee.provenance.contrib.angee.exceptions import CreationKeyConflict
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows_checklists.steps import UNCHECKED_DETAIL, RunChecklistItem, holds_own_question
from angee.workflows_checklists.subjects import ChecklistRunSubject, ItemOutcome, request_drain, request_sweep

logger = logging.getLogger(__name__)

REQUEST_KEY_PREFIX = "checklist:"


class ChecklistRunBusy(Exception):
    """A run at an earlier content token could not be ended yet; the refresh is worth repeating."""


def _states() -> Any:
    return apps.get_model("checklists", "ChecklistState").objects


def _open_runs(model: type[Any]) -> JSONArraySubquery:
    """Each record's own open check runs, with the token each was started with; not those of a record merged in."""
    target = generic_pointer_model(model)
    opened = apps.get_model("workflows", "WorkflowRun")._base_manager.filter(
        subject_content_type__app_label=target._meta.app_label,
        subject_content_type__model=target._meta.model_name,
        subject_object_id=models.OuterRef("pk"),
        version__workflow__key=model.checklist_workflow_key,
        parent_step__isnull=True,
    ).exclude(status__in=RunStatus.terminal_values())
    return JSONArraySubquery(opened.values(_item=JSONObject(revision=KT("input__items__0__revision"))))


def records_to_refresh(rows: models.QuerySet[Any], *, until: float | None = None, stored: bool = False) -> list[Any]:
    """Return the keys of the records in ``rows`` whose checklist a refresh would act on.

    A record is taken when a run of its checklist is open at another content
    token, when its results do not follow its selection for an item it switches
    off, or when no run is open at its token and a declared item has no result
    at it, or still has the mark of an item switched on again. The checklist
    owner's refresh (``ChecklistStateManager.refresh``) reads each record's
    token and selection once, with its open runs, and answers from the stored
    state it brings to them; this decides from its answer. ``until`` bounds the
    refresh's batches: a state it did not reach reads incomplete, so its record
    is taken. With ``stored`` it reads no token of a record that has a state:
    the stored state answers as of the last refresh (``ChecklistStateManager.stored``).
    It reads as the system: the token is no reader's fact, and neither is which
    run is open.
    """

    return list(_due(rows, until=until, stored=stored))


def _due(rows: models.QuerySet[Any], *, until: float | None, stored: bool) -> dict[Any, Any]:
    """The answers of the records in ``rows`` a refresh would act on, by key (:func:`records_to_refresh`)."""
    states = _states()
    opened = _open_runs(rows.model)
    answers = states.stored(rows, opened_runs=opened) if stored else states.refresh(
        rows, until=until, opened_runs=opened,
    )
    return {pk: record for pk, record in answers.items() if _acts(record)}


def _acts(record: Any) -> bool:
    """Whether a refresh has a run to end or to start, or a selection to apply, from the record's answer.

    A switched-off item lacking its mark is applied whatever runs are open; an
    item without a result at the token, or one switched on again that still has
    its mark, waits for a run at the token to end.
    """
    token = record.revision
    if not token:
        return False
    opened = [run["revision"] for run in record.values["opened_runs"]]
    sides = set(record.unapplied.values())
    return any(other != token for other in opened) or "off" in sides or (
        token not in opened and (not record.complete or "on" in sides)
    )


def _running(model: type[Any]) -> int:
    """How many of the model's check runs are running: items at work, not only waiting on a person."""
    return int(apps.get_model("workflows", "WorkflowRun")._base_manager.filter(
        version__workflow__key=model.checklist_workflow_key, parent_step__isnull=True, status=RunStatus.RUNNING,
    ).count())


def sweep_records(model: type[Any], *, until: float) -> bool:
    """Refresh every record of ``model`` whose checklist is out of date; false while another sweep of it runs.

    A sweep that finds the mark a request set (``refresh_checklists``) clears
    it and reads every offered record's token and selection, bringing each
    stored state to them; whatever is committed from then on belongs to the
    next. A sweep without the mark, the scheduled one say, reads no token of a
    record that has a stored state: it takes the records that state says are
    due, the backlog the last reading left. Either way the records are
    refreshed here, one after another, the newest first: sent as one task each,
    a record still waiting for its worker would be sent again by every sweep
    that follows. One record's failure is logged and the others go on, and a
    record whose earlier run is still at work is taken again by the next sweep.
    The records outside the reach of the check workflow's user are counted and
    said in one line. While ``ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY`` check
    runs of the model are running, those this sweep started included, it starts
    no more: the next sweep takes the records that wait for a run, so a change
    of every record's token is checked a few records at a time. A mark starts
    no run, so a record whose selection switched an item off is still
    refreshed then, without a start: a change of a selection is applied as
    fast as the sweep's time allows. At ``until``, a :func:`time.monotonic`
    instant, the sweep stops and asks for another: one that reads every token
    again when its own reading did not finish, else one that drains; the
    checklist owner's refresh stops its batches of states there too, each
    batch kept once assessed.
    """

    with task_lock(LockKey("workflows_checklists", ("sweep", model._meta.label_lower))) as acquired:
        if not acquired:
            return False
        offered = model.checklist_sweep_records()
        reading = apps.get_model("workflows_checklists", "ChecklistSweep").objects.take(model)
        if reading:
            # A record that left the offered records (posted, say) is closed: its state is assessed once more, as
            # closed, and then no longer depends on its token.
            states = _states()
            states.refresh(
                states.records_with_state(model, closed=False).exclude(pk__in=offered.order_by().values("pk")),
                until=until,
            )
        answers = _due(offered, until=until, stored=not reading)
        read = monotonic() < until
        outside = waiting = 0
        saturated = False
        limit = settings.ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY
        for pk in sorted(answers, reverse=True):
            if monotonic() >= until:
                break
            saturated = saturated or _running(model) >= limit
            if saturated and "off" not in answers[pk].unapplied.values():
                waiting += 1
                continue
            record = model._base_manager.filter(pk=pk).first()
            if record is None:
                continue
            try:
                within = refresh_record(record, start=not saturated)
            except ChecklistRunBusy:
                # The rest of its refresh went on, a new run's start included.
                within = True
            except Exception:
                logger.exception("Could not refresh the checklist of %s %s.", model._meta.label, pk)
                continue
            outside += not within
        if waiting:
            logger.info(
                "%d %s record(s) wait for the running checks of workflow %s; the next sweep takes them.",
                waiting, model._meta.label, model.checklist_workflow_key,
            )
        if outside:
            logger.warning(
                "%d %s record(s) are outside the reach of workflow %s's user and were not checked.",
                outside, model._meta.label, model.checklist_workflow_key,
            )
        if monotonic() >= until:
            # Out of time: the next sweep takes what this one left, reading every token again if this one could not.
            if reading and not read:
                request_sweep(model)
            else:
                request_drain(model)
    return True


def refresh_record(record: ChecklistRunSubject, *, start: bool = True) -> bool:
    """Leave one run open at the record's current token, for the items without a current result.

    A record with no run to end or start and no selection to apply is found so
    in one statement, before any lock is taken. Refreshes of one record run one
    at a time. An offered record within the principal's reach first takes its
    selection (``ChecklistResultManager.select``): the items it switches off are
    marked and left out of the run, and an item switched on again takes its
    earlier result at the token up again, or is run. With ``start`` false, the
    sweep's while its model's checks fill their places, it starts no run and
    leaves the questions of earlier runs for the refresh that does. On an
    offered record within the principal's reach, an earlier run keeps its
    open question while a run at the current token is open or being started.
    If a run due for cancellation is busy or holds an answer its step has
    yet to apply, refresh leaves it open and raises :class:`ChecklistRunBusy`
    after the rest of the refresh. Everything acts as the check workflow's
    principal.

    Returns false for a record that has a run to end or start and is outside
    the principal's reach: the checklist owner says it may not read the
    record's token or record on it. Nothing is started and nothing recorded
    for it, since every item would be refused the same way, and its open runs
    are ended, because no token is that user's to check.

    A record its model leaves out of ``checklist_sweep_records()`` gets no new
    run and no result, whoever asked for the refresh: that population says
    whose checklist may run, for a sweep and for one record alike. A run it
    has open at another token is still ended.

    Call it outside a transaction, as the task does. The lock that orders
    refreshes is the database session's, which a caller's failed transaction
    could not release, and on SQLite it is seen by one process only; there the
    request key alone makes a repeated start a replay.
    """

    checked: Any = record
    within: bool = True
    left: list[int] = []
    # The checklist owner's refresh brings the record's stored state to its token and answers what is due.
    refreshed = _states().refresh(
        type(checked)._base_manager.filter(pk=checked.pk), opened_runs=_open_runs(type(checked)),
    )
    due = any(_acts(record) for record in refreshed.values())
    # A survivor also ends the runs of the records merged into it, which the selection does not read.
    if due or issubclass(generic_pointer_model(type(checked)), MergeableMixin):
        with task_lock(record_lock_key(checked._meta.label_lower, checked.pk, "checklist"), blocking=True):
            within, left = _refresh(checked, start=start)
    # After the lock is released: the product's receivers run when this commits.
    apps.get_model("checklists", "ChecklistResult").objects.announce_completion(checked)
    if left:
        raise ChecklistRunBusy(f"Checklist runs {left} of {checked._meta.label} {checked.pk} are still at work.")
    return within


@evaluator_scope()
def _refresh(record: Any, *, start: bool = True) -> tuple[bool, list[int]]:
    """Do one refresh under the record's refresh lock.

    Return whether the record is within the principal's reach, and the runs
    the refresh had to leave open although it would have ended them. It is one
    unit of the principal's work: its permission reads share an evaluator
    scope of their own, fresh for every record a sweep refreshes, so nothing
    decided for one record is kept for the next.
    """
    runs = apps.get_model("workflows", "WorkflowRun")
    results = apps.get_model("checklists", "ChecklistResult")
    workflow = apps.get_model("workflows", "Workflow").system_queryset().select_related("user").get(
        key=record.checklist_workflow_key,
    )
    principal = workflow.user
    with actor_context(principal):
        try:
            token = results.objects.revision(record)
        except PermissionDenied:
            within, token = False, None
        else:
            within = True
    history = runs.system_queryset().for_subject(record).filter(
        version__workflow=workflow, parent_step__isnull=True,
    )
    if not within:
        opened = history.exclude(status__in=RunStatus.terminal_values()).order_by("pk")
        return False, [run.pk for run in opened if not _end(run)]
    if token is None:
        return True, []
    offered = type(record).checklist_sweep_records().filter(pk=record.pk).exists()
    # The record's selection is its owner's configuration and is applied first, whatever runs are open: a mark, or
    # an earlier result taken up again, needs no run, and an item switched off is left out of the one started.
    switched_off = results.objects.select(record) if offered else None
    cap = settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS
    # Read before the open runs: a run this refresh then misses was started with the key it would use.
    recent = list(history.order_by("-pk")[: cap * 2 + 1])
    opened = list(history.exclude(status__in=RunStatus.terminal_values()).order_by("pk"))
    current = any(_run_token(run) == token for run in opened)
    earlier = [run for run in opened if _run_token(run) != token]
    # An earlier run waiting on a question of its own keeps it for the run at this token, which takes over a
    # question it would ask unchanged and withdraws one it asks differently or not at all.
    asking = {run.pk for run in earlier if offered and holds_own_question(run.pk)}
    left = [run.pk for run in earlier if run.pk not in asking and not _end(run)]
    started = False
    if offered and not current and start:
        latest = results.objects.latest_results(record)
        # An item switched on again whose latest result is still its mark waits for its check like one never run.
        waiting = [
            key for key in type(record).checklist().keys if key not in (switched_off or {}) and (
                key not in latest or latest[key].revision != token
                or (switched_off is not None and latest[key].switched_off)
            )
        ]
        # No run is open at this token, so a run started at it ended and left its waiting items without a result.
        spent = [
            *(_advanced(recent) if waiting else ()),
            *((key, run.created_at) for run in recent if _run_token(run) == token for key in _run_keys(run)),
        ]
        keys, unchecked = [], []
        for key in waiting:
            since = latest[key].created_at if key in latest else None
            if sum(item == key and (since is None or started > since) for item, started in spent) >= cap:
                # It never converges: every run moved the record again, or ended without checking it.
                unchecked.append(key)
            else:
                keys.append(key)
        if keys or unchecked:
            within = _start(workflow, record, keys, token, unchecked=unchecked, after=recent[0].pk if recent else 0)
            started = within and bool(keys)
    if asking and start and not (current or started):
        # No run at this token takes the questions over: they end with their runs.
        left += [run.pk for run in earlier if run.pk in asking and not _end(run)]
    return within, left


def _run_token(run: Any) -> str | None:
    """The content token :func:`_start` gave a run; every item of a run carries the same one."""
    items = run.input.get("items") or [{}]
    token: str | None = items[0].get("revision")
    return token


def _run_keys(run: Any) -> set[str]:
    """The items :func:`_start` gave a run."""
    return {item["key"] for item in run.input.get("items") or [] if "key" in item}


def _advanced(runs: Sequence[Any]) -> list[tuple[str, datetime]]:
    """Each item that ended ``advanced`` in ``runs``, with its run's start; a cancelled run keeps these rows."""
    started = {run.pk: run.created_at for run in runs}
    rows = apps.get_model("workflows", "StepRun").system_queryset().filter(
        run__in=started, outcome=ItemOutcome.ADVANCED,
    ).prefetch_related("run", apps.get_model("workflows", "WorkflowRun").policy_version_prefetch("run__"))
    return [
        (RunChecklistItem.parse_input(row.input).key, started[row.run_id])
        for row in rows if issubclass(row.step, RunChecklistItem)
    ]


def _end(run: Any) -> bool:
    """Cancel a run left at another token; false when it has to be left for now.

    It takes the run's lock and then the locks of its open steps' questions, the
    order the engine's own cancel takes them in, and waits for neither: a lock
    someone holds means a step is at work or an answer is being given. A
    question already answered is left to its step, which decides what the
    answer is worth. An answer that arrives later waits for the withdrawal this
    cancel makes and is refused.
    """
    runs = type(run).objects
    open_steps = apps.get_model("workflows", "StepRun").system_queryset().filter(run=run).exclude(
        status__in=StepRunStatus.terminal_values(),
    )
    questions = apps.get_model("decisions", "Decision").system_queryset()
    with transaction.atomic(), runs.lock_owned_runs(run.pk, skip_locked=True) as held:
        if not held:
            return False
        asked = set(open_steps.filter(decision_id__isnull=False).values_list("decision_id", flat=True))
        locked = list(questions.filter(pk__in=asked).lock_if_supported(skip_locked=True))
        if len(locked) < len(asked) or any(question.verdict for question in locked):
            return False
        with system_context(reason="workflows_checklists.end_run"):
            runs.cancel(run)
    return True


def _start(
    workflow: Any, record: Any, keys: Sequence[str], token: str, *, unchecked: Sequence[str], after: int,
) -> bool:
    """Admit a run and its result writes atomically, including exhausted-item settlement.

    The subject may lend write access only during its admitted execution. A
    refused create rolls back that hook, the run, its steps and dispatch callbacks.
    Naming the predecessor makes concurrent starts repeat the same request.
    """
    identity = (workflow.key, record._meta.label, str(record.pk), token, str(after))
    request_key = REQUEST_KEY_PREFIX + sha256("\x1f".join(identity).encode()).hexdigest()
    runs = apps.get_model("workflows", "WorkflowRun")
    results = apps.get_model("checklists", "ChecklistResult")
    try:
        with transaction.atomic():
            run = runs.objects.start(
                workflow, actor=workflow.user, subject=record, by_record=True,
                input={"items": [{"key": key, "revision": token} for key in keys]}, request_key=request_key,
            )
            with actor_context(workflow.user):
                if not results.objects.can_record(record):
                    raise PermissionDenied("The admitted checklist run cannot record results.")
                for key in unchecked:
                    try:
                        record.checklist_record(key, ChecklistStatus.UNRESOLVED, UNCHECKED_DETAIL, revision=token)
                    except SwitchedOffChecklistItem:
                        # Switched off since this refresh applied the selection: the next one marks it.
                        continue
            if not keys and not _end(run.sudo(reason="workflows_checklists.end_run")):
                raise ValidationError("The exhausted checklist run could not settle.")
    except CreationKeyConflict:
        # Another refresh, having read other results, already started this token's run.
        return True
    except PermissionDenied:
        return False
    except ValidationError:
        logger.exception("Could not start the checklist of %s %s.", record._meta.label, record.pk)
        return False
    return True
