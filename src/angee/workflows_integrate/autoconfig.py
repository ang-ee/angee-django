"""Contribute sync and archive steps through the native workflow registries."""

from typing import TypedDict

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_WORKFLOW_ARCHIVE_EXTRACTOR_CLASSES": dict[str, str],
        "ANGEE_WORKFLOW_STEP_CLASSES.integrate_stream": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.integrate_rescan": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.integrate_conflicts": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.http_request": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.archive_probe": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.archive_gate": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.archive_execute": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.archive_summary": str,
        "ANGEE_DECISIONS_KINDS:append": dict[str, dict[str, str]],
    },
)

SETTINGS: _Settings = {
    "ANGEE_WORKFLOW_ARCHIVE_EXTRACTOR_CLASSES": {},
    "ANGEE_WORKFLOW_STEP_CLASSES.integrate_stream": "angee.workflows_integrate.steps.StreamStage",
    "ANGEE_WORKFLOW_STEP_CLASSES.integrate_rescan": "angee.workflows_integrate.steps.Rescan",
    "ANGEE_WORKFLOW_STEP_CLASSES.integrate_conflicts": "angee.workflows_integrate.steps.ConflictReview",
    "ANGEE_WORKFLOW_STEP_CLASSES.http_request": "angee.workflows_integrate.http_steps.HttpRequest",
    "ANGEE_WORKFLOW_STEP_CLASSES.archive_probe": "angee.workflows_integrate.archive_steps.ArchiveProbe",
    "ANGEE_WORKFLOW_STEP_CLASSES.archive_gate": "angee.workflows_integrate.archive_steps.ArchiveGate",
    "ANGEE_WORKFLOW_STEP_CLASSES.archive_execute": "angee.workflows_integrate.archive_steps.ArchiveExecute",
    "ANGEE_WORKFLOW_STEP_CLASSES.archive_summary": "angee.workflows_integrate.archive_steps.ArchiveSummary",
    # How the questions these steps ask read on a card (decisions' ``DecisionKind``).
    "ANGEE_DECISIONS_KINDS:append": {
        "review-sync-conflict": {
            "label": "Review sync conflicts",
            "description": "Records changed on both sides of a sync: recheck each once it is settled.",
        },
        "map-archive": {
            "label": "Map an archive import",
            "description": "Choose where an archive's items are imported.",
        },
    },
}
