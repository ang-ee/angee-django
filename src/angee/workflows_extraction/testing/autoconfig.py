"""Bind the workflow evidence profile before models are composed."""

SETTINGS = {
    "ANGEE_EXTRACTION_PROFILE_CLASSES:append": {
        "step_text": "angee.workflows_extraction.testing.profiles.TextProfile",
    },
}
