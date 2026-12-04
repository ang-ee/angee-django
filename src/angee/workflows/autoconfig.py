"""Registry and periodic recovery settings contributed by workflows."""

from collections.abc import Mapping
from typing import Any, TypedDict

from angee.workflows.scheduling import DEFAULT_WORKFLOW_SCHEDULER

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_MERGE_GUARDS:append": list[str],
        "ANGEE_TIMELINE_KINDS:append": list[str],
        "ANGEE_GRAPHQL_RELATED_COUNTS:append": list[str],
        "ANGEE_RESOURCE_ENTRY_KIND_CLASSES:append": dict[str, str],
        "ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES": dict[str, str],
        "ANGEE_WORKFLOW_STEP_CLASSES": dict[str, str],
        "ANGEE_WORKFLOW_MAP_CONCURRENCY": int,
        "ANGEE_WORKFLOW_QUEUE": str,
        "ANGEE_WORKFLOW_SCHEDULER": str,
        "ANGEE_WORKFLOW_RETENTION_DAYS": int,
    },
)

SETTINGS: _Settings = {
    "ANGEE_MERGE_GUARDS:append": ["angee.workflows.managers.unfinished_run_merge_guard"],
    "ANGEE_TIMELINE_KINDS:append": ["angee.workflows.timeline.timeline_kinds"],
    "ANGEE_GRAPHQL_RELATED_COUNTS:append": ["angee.workflows.schema.related_counts"],
    "ANGEE_RESOURCE_ENTRY_KIND_CLASSES:append": {
        "workflows.workflowextension": "angee.workflows.resources.WorkflowExtensionResourceKind",
    },
    "ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES": {
        "record_changed": "angee.workflows.triggers.RecordChanged",
        "schedule": "angee.workflows.triggers.Schedule",
    },
    "ANGEE_WORKFLOW_STEP_CLASSES": {
        "ask_decision": "angee.workflows.decision_steps.AskDecision",
        "map": "angee.workflows.maps.Map",
        "await_run": "angee.workflows.awaits.AwaitRun",
    },
    "ANGEE_WORKFLOW_MAP_CONCURRENCY": 10,
    "ANGEE_WORKFLOW_QUEUE": "",
    "ANGEE_WORKFLOW_SCHEDULER": DEFAULT_WORKFLOW_SCHEDULER,
    "ANGEE_WORKFLOW_RETENTION_DAYS": 90,
}


def settings(namespace: Mapping[str, Any]) -> dict[str, Any]:
    """Contribute a beat entry only for the selected Celery scheduler."""
    if namespace.get("ANGEE_WORKFLOW_SCHEDULER", DEFAULT_WORKFLOW_SCHEDULER) != DEFAULT_WORKFLOW_SCHEDULER:
        return {}
    return {
        "CELERY_BEAT_SCHEDULE:append": {
            "workflows.tick": {
                "task": "workflows.tick",
                "schedule": 15.0,
                "options": {"expires": 45},
            },
        },
    }
