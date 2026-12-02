"""Identifier-only task entrypoint for refreshing one record's checklist run."""

from celery import shared_task
from django.apps import apps

from angee.workflows_checklists.refresh import refresh_record
from angee.workflows_checklists.subjects import REFRESH_TASK


@shared_task(name=REFRESH_TASK, autoretry_for=(Exception,), retry_backoff=True, retry_kwargs={"max_retries": 3})
def refresh(model_label: str, object_id: int) -> None:
    """Start the record's checklist run if it needs one, after the requesting transaction committed.

    Tried again, a few times, while a run at an earlier token is still at work.
    """
    record = apps.get_model(model_label)._base_manager.filter(pk=object_id).first()
    if record is not None:
        refresh_record(record)
