"""Settings fragments contributed by the checklist workflow bridge."""

from collections.abc import Mapping
from typing import Any, TypedDict

from angee.jobs.autoconfig import control_queue

SWEEP_ALL_TASK = "workflows_checklists.sweep_all"
SWEEP_ALL_SECONDS = 60

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_unchecked": str,
        "ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS": int,
    },
)

SETTINGS: _Settings = {
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": "angee.workflows_checklists.steps.RunChecklistItem",
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_unchecked": "angee.workflows_checklists.steps.RecordUncheckedItems",
    # How many runs may leave one item without a result before the item is
    # recorded as not checkable and left out of further runs: runs that ended it
    # ``advanced`` since its latest result, and runs that ended at the record's
    # unchanged token.
    "ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS": 10,
}


def settings(namespace: Mapping[str, Any]) -> dict[str, Any]:
    """Recover lost refresh requests. Per-model sweeps run on the general worker."""
    return {
        "CELERY_BEAT_SCHEDULE:append": {
            SWEEP_ALL_TASK: {
                "task": SWEEP_ALL_TASK,
                "schedule": float(SWEEP_ALL_SECONDS),
                "options": {"expires": SWEEP_ALL_SECONDS, "queue": control_queue(namespace)},
            },
        },
    }
