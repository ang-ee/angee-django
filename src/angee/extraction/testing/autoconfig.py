"""Bind the typed evidence profile before models are composed."""

SETTINGS = {
    "ANGEE_EXTRACTION_PROFILE_CLASSES:append": {
        "retention_notes": "angee.extraction.testing.profiles.NotesProfile",
    },
}
