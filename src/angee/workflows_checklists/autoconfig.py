"""Settings fragments contributed by the checklist workflow bridge."""

from typing import TypedDict

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_unchecked": str,
        "ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES": int,
    },
)

SETTINGS: _Settings = {
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": "angee.workflows_checklists.steps.RunChecklistItem",
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_unchecked": "angee.workflows_checklists.steps.RecordUncheckedItems",
    # How many runs may end one item ``advanced`` since its latest result before
    # the item is recorded as not checkable and left out of further runs.
    "ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES": 10,
}
