"""Settings fragments contributed by the checklist workflow bridge."""

from typing import TypedDict

_Settings = TypedDict(
    "_Settings",
    {
        "CELERY_BEAT_SCHEDULE:append": dict[str, dict[str, object]],
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_unchecked": str,
        "ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS": int,
    },
)

SETTINGS: _Settings = {
    # The recovery of a lost refresh: every model's out-of-date records, once a minute.
    "CELERY_BEAT_SCHEDULE:append": {
        "workflows_checklists.sweep_all": {
            "task": "workflows_checklists.sweep_all",
            "schedule": 60.0,
            "options": {"expires": 60},
        },
    },
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": "angee.workflows_checklists.steps.RunChecklistItem",
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_unchecked": "angee.workflows_checklists.steps.RecordUncheckedItems",
    # How many runs may leave one item without a result before the item is
    # recorded as not checkable and left out of further runs: runs that ended it
    # ``advanced`` since its latest result, and runs that ended at the record's
    # unchanged token.
    "ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS": 10,
}
