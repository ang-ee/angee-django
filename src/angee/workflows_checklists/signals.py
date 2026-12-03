"""Tell a record's completed checklist again once the run that checked it has ended."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist

from angee.checklists.signals import checklist_completed
from angee.workflows.signals import run_state_changed
from angee.workflows.states import RunStatus
from angee.workflows_checklists.subjects import ChecklistRunSubject, checklist_run_subjects


def announce_after_check_run(sender: Any, *, run_id: int, status: str, **facts: Any) -> None:
    """Ask the checklist owner to announce completion when a record's check run has ended.

    The owner announces when the last result commits. In a check run that is
    inside a step, so its receivers are told while the run is still open and
    whatever its workflow blocks is still blocked. A receiver that returned for
    that reason is told again here, after the run's last write has committed.
    The owner's own test decides whether anything is sent: a run that ended
    without completing the checklist announces nothing. Nothing is read while
    no subject model's completion has a receiver.
    """

    del sender, facts
    if status not in RunStatus.terminal_values():
        return
    subjects: list[Any] = [model for model in checklist_run_subjects() if checklist_completed.has_listeners(model)]
    keys = {model.checklist_workflow_key for model in subjects}
    if not keys:
        return
    run = apps.get_model("workflows", "WorkflowRun").system_queryset().select_related("version__workflow").filter(
        pk=run_id, parent_step__isnull=True, version__workflow__key__in=keys,
    ).first()
    if run is None:
        return
    try:
        record = run.declared_subject()
    except ObjectDoesNotExist:
        return
    if isinstance(record, ChecklistRunSubject) and record.checklist_workflow_key == run.version.workflow.key:
        apps.get_model("checklists", "ChecklistResult").objects.announce_completion(record)


def connect() -> None:
    """Receive the engine's after-commit word that a run changed state."""

    run_state_changed.connect(
        announce_after_check_run, sender=apps.get_model("workflows", "WorkflowRun"),
        dispatch_uid="workflows_checklists.announce_after_check_run",
    )
