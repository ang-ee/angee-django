"""Settings fragments contributed by the checklist workflow bridge."""

from typing import TypedDict

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": str,
        "ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES": int,
    },
)

SETTINGS: _Settings = {
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": "angee.workflows_checklists.steps.RunChecklistItem",
    # How many of one item's runs may end ``advanced`` since its latest result
    # before the item is recorded as not checkable and left alone.
    "ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES": 10,
}
