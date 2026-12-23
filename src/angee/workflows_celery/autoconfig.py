"""Default scheduler, job kinds, and periodic recovery for Celery workflows."""

from collections.abc import Mapping
from typing import Any

from angee.workflows_celery.constants import (
    CANCEL_TASK,
    EXECUTE_TASK,
    TICK_TASK,
    WAKE_DECISIONS_TASK,
    WAKE_RECORDS_TASK,
    WAKE_RUN_TASK,
)

DEFAULT_WORKFLOW_SCHEDULER = "angee.workflows_celery.delivery.CeleryScheduler"
_LEGACY_WORKFLOW_SCHEDULER = "angee.workflows.delivery.CeleryScheduler"

SETTINGS = {
    "ANGEE_JOB_INFLIGHT:append": {"workflows_celery": "angee.workflows_celery.inflight.steps"},
    "ANGEE_JOB_KINDS:append": {
        TICK_TASK: "control",
        CANCEL_TASK: "control",
        EXECUTE_TASK: "workflow",
        WAKE_RUN_TASK: "workflow",
        WAKE_DECISIONS_TASK: "workflow",
        WAKE_RECORDS_TASK: "workflow",
    },
    "ANGEE_WORKFLOW_SCHEDULER": DEFAULT_WORKFLOW_SCHEDULER,
}


def settings(namespace: Mapping[str, Any]) -> dict[str, Any]:
    """Contribute a beat entry only for the selected Celery scheduler."""
    if namespace.get("ANGEE_WORKFLOW_SCHEDULER") not in (DEFAULT_WORKFLOW_SCHEDULER, _LEGACY_WORKFLOW_SCHEDULER):
        return {}
    return {
        "CELERY_BEAT_SCHEDULE:append": {
            TICK_TASK: {
                "task": TICK_TASK,
                "schedule": 15.0,
                "options": {"expires": 45},
            },
        },
    }
