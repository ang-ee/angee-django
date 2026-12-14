"""Default scheduler, queue, and periodic recovery for Celery workflows."""

from collections.abc import Mapping
from typing import Any

from angee.jobs.autoconfig import control_queue
from angee.workflows_celery.constants import TICK_TASK

DEFAULT_WORKFLOW_SCHEDULER = "angee.workflows_celery.delivery.CeleryScheduler"
_LEGACY_WORKFLOW_SCHEDULER = "angee.workflows.delivery.CeleryScheduler"

SETTINGS = {
    "ANGEE_WORKFLOW_QUEUE": "",
    "ANGEE_WORKFLOW_SCHEDULER": DEFAULT_WORKFLOW_SCHEDULER,
}


def settings(namespace: Mapping[str, Any]) -> dict[str, Any]:
    """Contribute a beat entry only for the selected Celery scheduler."""
    if namespace.get("ANGEE_WORKFLOW_SCHEDULER") not in (DEFAULT_WORKFLOW_SCHEDULER, _LEGACY_WORKFLOW_SCHEDULER):
        return {}
    queue = control_queue(namespace) or namespace.get("ANGEE_WORKFLOW_QUEUE")
    return {
        "CELERY_BEAT_SCHEDULE:append": {
            TICK_TASK: {
                "task": TICK_TASK,
                "schedule": 15.0,
                "options": {"expires": 45, **({"queue": queue} if queue else {})},
            },
        },
    }
