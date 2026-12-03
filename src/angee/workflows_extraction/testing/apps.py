from django.apps import AppConfig


class WorkflowExtractionTestingConfig(AppConfig):
    """Install the test profile before the extraction models are composed."""

    name = "angee.workflows_extraction.testing"
    label = "workflows_extraction_testing"
    requires_apps = ("angee.extraction",)
