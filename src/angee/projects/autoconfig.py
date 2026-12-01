"""Settings fragments contributed when projects is installed."""

SETTINGS = {
    "ANGEE_FIELD_MAPPING_CLASSES.project": "angee.projects.mappings.ProjectFieldMapping",
    "ANGEE_FIELD_MAPPING_CLASSES.task": "angee.projects.mappings.TaskFieldMapping",
    "ANGEE_TIMELINE_KINDS:append": ["angee.projects.timeline.timeline_kinds"],
}
