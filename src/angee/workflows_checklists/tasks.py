"""Identifier-only task entrypoints for refreshing one record's checklist run, or a model's."""

import logging
from time import monotonic

from celery import Task, shared_task
from django.apps import apps

from angee.jobs.timeouts import task_time_budget
from angee.workflows_checklists.autoconfig import SWEEP_ALL_SECONDS, SWEEP_ALL_TASK
from angee.workflows_checklists.refresh import ChecklistRunBusy, refresh_record, sweep_records
from angee.workflows_checklists.steps import RunChecklistItem
from angee.workflows_checklists.subjects import (
    REFRESH_TASK,
    SWEEP_TASK,
    checklist_run_subjects,
    request_drain,
    request_sweep,
)

logger = logging.getLogger(__name__)

ITEM_TIME_LIMIT = int(RunChecklistItem.timeout.total_seconds())
BUSY_RETRY_COUNTDOWNS = (ITEM_TIME_LIMIT // 6, ITEM_TIME_LIMIT // 2, ITEM_TIME_LIMIT * 3 // 2)
"""Seconds before each retry of a refresh that left a busy run; the last falls after an item step's time limit."""
SWEEP_WAIT_SECONDS = 5
"""Seconds before a sweep that found another at work looks again."""


@shared_task(
    name=REFRESH_TASK, bind=True, autoretry_for=(Exception,), retry_backoff=True,
    max_retries=len(BUSY_RETRY_COUNTDOWNS),
)
def refresh(self: Task, model_label: str, object_id: int) -> None:
    """Start the record's checklist run if it needs one, after the requesting transaction committed.

    A refresh that left a run at an earlier token at work is tried again after
    :data:`BUSY_RETRY_COUNTDOWNS`; any other error on Celery's own short backoff.
    A record outside the reach of its check workflow's user is said in one
    line and not tried again.
    """
    record = apps.get_model(model_label)._base_manager.filter(pk=object_id).first()
    if record is None:
        return
    try:
        within = refresh_record(record)
    except ChecklistRunBusy as busy:
        countdown = BUSY_RETRY_COUNTDOWNS[min(self.request.retries, len(BUSY_RETRY_COUNTDOWNS) - 1)]
        raise self.retry(exc=busy, countdown=countdown) from busy
    if not within:
        logger.warning(
            "%s %s is outside the reach of workflow %s's user and was not checked.",
            model_label, object_id, record.checklist_workflow_key,
        )


@shared_task(name=SWEEP_TASK, bind=True, max_retries=None)
def sweep(self: Task, model_label: str) -> None:
    """Refresh the records of one model whose checklist is out of date, one sweep of it at a time.

    A sweep that finds another at work waits its turn: the one at work selected
    its records before this one was asked for.
    """
    if not sweep_records(apps.get_model(model_label), until=monotonic() + task_time_budget().total_seconds()):
        raise self.retry(countdown=SWEEP_WAIT_SECONDS)


@shared_task(name=SWEEP_ALL_TASK)
def sweep_all(timestamp: int | None = None, *, full_pass: bool = False) -> None:
    """Ask for a sweep of every model that runs its checklist as steps, whether or not one was asked for.

    Every minute it drains: each sweep refreshes what the stored checklist
    states say is due, reading no token of a record that has one, and makes
    the full pass of a model left due by a lost task. Its task lapses with the
    tick, so a saturated worker gathers no backlog. Every hour
    (``full_pass``) it sets each model due, so its next sweep makes the full
    pass: the recovery of a change no request named, a refresh task that was
    lost say.
    """
    del timestamp
    for model in checklist_run_subjects():
        if full_pass:
            request_sweep(model)
        else:
            request_drain(model, expires=SWEEP_ALL_SECONDS)
