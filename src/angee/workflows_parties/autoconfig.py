"""Register the satellite's typed steps and how the questions they ask read."""

from typing import TypedDict

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_WORKFLOW_STEP_CLASSES.parties_identity_review": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.parties_dedupe_scan": str,
        "ANGEE_WORKFLOW_STEP_CLASSES.parties_dedupe_review": str,
        "ANGEE_DECISIONS_KINDS:append": dict[str, dict[str, str]],
    },
)

SETTINGS: _Settings = {
    "ANGEE_WORKFLOW_STEP_CLASSES.parties_identity_review": "angee.workflows_parties.steps.IdentityReview",
    "ANGEE_WORKFLOW_STEP_CLASSES.parties_dedupe_scan": "angee.workflows_parties.steps.DedupeScan",
    "ANGEE_WORKFLOW_STEP_CLASSES.parties_dedupe_review": "angee.workflows_parties.steps.DedupeReview",
    # How the questions these steps ask read on a card (decisions' ``DecisionKind``).
    "ANGEE_DECISIONS_KINDS:append": {
        "review-party-identity": {
            "label": "Review a contact's details",
            "description": "Confirm the name, address or handle proposed for a contact.",
        },
        "review-dupe-party": {
            "label": "Same contact?",
            "description": "Decide whether two contacts are one, and which one to keep.",
        },
    },
}
