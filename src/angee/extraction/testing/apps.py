from django.apps import AppConfig


class ExtractionTestingConfig(AppConfig):
    """Install the test profile before the extraction models are composed."""

    name = "angee.extraction.testing"
    label = "extraction_testing"
    requires_apps = ("angee.extraction",)
