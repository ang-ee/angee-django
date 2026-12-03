"""Keep one run of a record's checklist open at its current content token.

The workflow itself does the work: its map runs each item, collects a failed
one and reports every item's outcome on the run. This module only decides
whether a run is needed, which items it carries, and which earlier run to end.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from hashlib import sha256
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from rebac import actor_context

from angee.base.locks import record_lock_key, task_lock
from angee.checklists.contracts import ChecklistStatus
from angee.checklists.managers import StaleChecklistRevision
from angee.provenance.contrib.angee.exceptions import CreationKeyConflict
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows_checklists.steps import UNCHECKED_DETAIL, RunChecklistItem
from angee.workflows_checklists.subjects import ChecklistRunSubject, ItemOutcome

logger = logging.getLogger(__name__)

REQUEST_KEY_PREFIX = "checklist:"


class ChecklistRunBusy(Exception):
    """A run at an earlier content token could not be ended yet; the refresh is worth repeating."""


def refresh_record(record: ChecklistRunSubject) -> None:
    """Leave one run open at the record's current token, for the items without a current result.

    Refreshes of one record run one at a time. A run still open at another
    token is cancelled first, whatever it is doing, which withdraws its
    questions; one that is busy, or holds an answer its step has not applied
    yet, is left alone and :class:`ChecklistRunBusy` is raised once the rest is
    done, so the task tries again. Everything acts as the check workflow's
    principal.

    Call it outside a transaction, as the task does. The lock that orders
    refreshes is the database session's, which a caller's failed transaction
    could not release, and on SQLite it is seen by one process only; there the
    request key alone makes a repeated start a replay.
    """

    checked: Any = record
    with task_lock(record_lock_key(checked._meta.label_lower, checked.pk, "checklist"), blocking=True):
        left = _refresh(checked)
    # After the lock is released: the product's receivers run when this commits.
    apps.get_model("checklists", "ChecklistResult").objects.announce_completion(checked)
    if left:
        raise ChecklistRunBusy(f"Checklist runs {left} of {checked._meta.label} {checked.pk} are still at work.")


def _refresh(record: Any) -> list[int]:
    """Do one refresh under the record's refresh lock; return the runs at another token it had to leave."""
    runs = apps.get_model("workflows", "WorkflowRun")
    results = apps.get_model("checklists", "ChecklistResult")
    workflow = apps.get_model("workflows", "Workflow").system_queryset().select_related("user").get(
        key=record.checklist_workflow_key,
    )
    principal = workflow.user
    with actor_context(principal):
        token = record.checklist_revision()
    if token is None:
        return []
    history = runs.system_queryset().for_subject(record).filter(
        version__workflow=workflow, parent_step__isnull=True,
    )
    cap = settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES
    # Read before the open runs: a run this refresh then misses was started with the key it would use.
    recent = list(history.order_by("-pk")[: cap * 2 + 1])
    opened = list(history.exclude(status__in=RunStatus.terminal_values()).order_by("pk"))
    current = any(_run_token(run) == token for run in opened)
    left = [run.pk for run in opened if _run_token(run) != token and not _end(run, principal)]
    if not current:
        latest = results.objects.latest_results(record)
        waiting = [key for key in type(record).checklist().keys if key not in latest or latest[key].revision != token]
        advanced = _advanced(recent) if waiting else []
        keys = []
        for key in waiting:
            since = latest[key].created_at if key in latest else None
            if sum(item == key and (since is None or started > since) for item, started in advanced) >= cap:
                # Its resolution never converges: every run moved the record again.
                _record_unchecked(record, key, token, principal)
            else:
                keys.append(key)
        if keys:
            _start(workflow, record, keys, token, after=recent[0].pk if recent else 0)
    return left


def _run_token(run: Any) -> str | None:
    """The content token :func:`_start` gave a run; every item of a run carries the same one."""
    items = run.input.get("items") or [{}]
    token: str | None = items[0].get("revision")
    return token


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


def _end(run: Any, principal: Any) -> bool:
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
        runs.cancel(run, actor=principal)
    return True


def _start(workflow: Any, record: Any, keys: Sequence[str], token: str, *, after: int) -> None:
    """Start one run as the workflow's principal; naming its predecessor makes a second start a repeat."""
    identity = (workflow.key, record._meta.label, str(record.pk), token, str(after))
    request_key = REQUEST_KEY_PREFIX + sha256("\x1f".join(identity).encode()).hexdigest()
    try:
        apps.get_model("workflows", "WorkflowRun").objects.start(
            workflow, actor=workflow.user, subject=record,
            input={"items": [{"key": key, "revision": token} for key in keys]}, request_key=request_key,
        )
    except CreationKeyConflict:
        # Another refresh, having read other results, already started this token's run.
        return
    except (PermissionDenied, ValidationError):
        logger.exception("Could not start the checklist of %s %s.", record._meta.label, record.pk)


def _record_unchecked(record: Any, key: str, token: str, principal: Any) -> None:
    try:
        with actor_context(principal):
            record.checklist_record(key, ChecklistStatus.UNRESOLVED, UNCHECKED_DETAIL, revision=token)
    except StaleChecklistRevision:
        return
