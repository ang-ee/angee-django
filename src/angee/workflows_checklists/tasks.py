"""Identifier-only task entrypoint for refreshing one record's checklist run."""

from celery import Task, shared_task
from django.apps import apps

from angee.workflows_checklists.refresh import ChecklistRunBusy, refresh_record
from angee.workflows_checklists.steps import RunChecklistItem
from angee.workflows_checklists.subjects import REFRESH_TASK

ITEM_TIME_LIMIT = int(RunChecklistItem.timeout.total_seconds())
BUSY_RETRY_COUNTDOWNS = (ITEM_TIME_LIMIT // 6, ITEM_TIME_LIMIT // 2, ITEM_TIME_LIMIT * 3 // 2)
"""Seconds before each retry of a refresh that left a busy run; the last falls after an item step's time limit."""


@shared_task(
    name=REFRESH_TASK, bind=True, autoretry_for=(Exception,), retry_backoff=True,
    max_retries=len(BUSY_RETRY_COUNTDOWNS),
)
def refresh(self: Task, model_label: str, object_id: int) -> None:
    """Start the record's checklist run if it needs one, after the requesting transaction committed.

    A refresh that left a run at an earlier token at work is tried again after
    :data:`BUSY_RETRY_COUNTDOWNS`; any other error on Celery's own short backoff.
    """
    record = apps.get_model(model_label)._base_manager.filter(pk=object_id).first()
    if record is None:
        return
    try:
        refresh_record(record)
    except ChecklistRunBusy as busy:
        countdown = BUSY_RETRY_COUNTDOWNS[min(self.request.retries, len(BUSY_RETRY_COUNTDOWNS) - 1)]
        raise self.retry(exc=busy, countdown=countdown) from busy
