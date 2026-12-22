"""Settings contributed by intake: how the questions it asks read."""

from typing import TypedDict

_Settings = TypedDict("_Settings", {"ANGEE_DECISIONS_KINDS:append": dict[str, dict[str, str]]})

SETTINGS: _Settings = {
    # How the access question a need asks reads on a card (decisions' ``DecisionKind``).
    "ANGEE_DECISIONS_KINDS:append": {
        "intake.access": {
            "label": "Grant access",
            "description": "Someone asks for access to a task or project you manage.",
        },
    },
}
