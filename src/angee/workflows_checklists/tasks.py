"""Identifier-only task entrypoint for one pass over a record's checklist runs."""

from celery import shared_task
from django.apps import apps

from angee.workflows_checklists.refresh import ChecklistRefresh


@shared_task(name="workflows_checklists.refresh")
def refresh(model_label: str, object_id: int) -> None:
    """Bring one record's checklist runs up to date, after the requesting transaction committed."""
    record = apps.get_model(model_label)._base_manager.filter(pk=object_id).first()
    if record is not None:
        ChecklistRefresh(record).run()
