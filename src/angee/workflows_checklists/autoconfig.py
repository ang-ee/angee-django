"""Settings fragments contributed by the checklist workflow bridge."""

from typing import TypedDict

SWEEP_ALL_TASK = "workflows_checklists.sweep_all"
SWEEP_ALL_SECONDS = 60
"""How often every subject model's backlog is drained from its stored checklist states."""
READ_ALL_ENTRY = "workflows_checklists.read_all"
"""The beat entry that asks every subject model's sweep to read every token and selection again."""
READ_ALL_SECONDS = 3600
"""How often that full reading recovers a change no request named, a refresh task that was lost say."""

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_JOB_KINDS:append": dict[str, str],
        "CELERY_BEAT_SCHEDULE:append": dict[str, dict[str, object]],
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.checklist_unchecked": str,
        "ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS": int,
        "ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY": int,
    },
)

SETTINGS: _Settings = {
    "ANGEE_JOB_KINDS:append": {SWEEP_ALL_TASK: "control"},
    "CELERY_BEAT_SCHEDULE:append": {
        SWEEP_ALL_TASK: {
            "task": SWEEP_ALL_TASK,
            "schedule": float(SWEEP_ALL_SECONDS),
            "options": {"expires": SWEEP_ALL_SECONDS},
        },
        READ_ALL_ENTRY: {
            "task": SWEEP_ALL_TASK,
            "schedule": float(READ_ALL_SECONDS),
            "kwargs": {"read": True},
            "options": {"expires": SWEEP_ALL_SECONDS},
        },
    },
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_item": "angee.workflows_checklists.steps.RunChecklistItem",
    "ANGEE_WORKFLOW_STEP_CLASSES.checklist_unchecked": "angee.workflows_checklists.steps.RecordUncheckedItems",
    # How many runs may leave one item without a result before the item is
    # recorded as not checkable and left out of further runs: runs that ended it
    # ``advanced`` since its latest result, and runs that ended at the record's
    # unchanged token.
    "ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS": 10,
    # How many check runs of one model may be running, items at work and not
    # waiting on a person, before a sweep starts no more: the next sweep takes the
    # rest. A change of every record's token, a new logic version say, is then
    # checked a few records at a time instead of all at once.
    "ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY": 10,
}
