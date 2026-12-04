"""AppConfig for the bridge's test-only record."""

from django.apps import AppConfig


class WorkflowsChecklistsTestingConfig(AppConfig):
    """Installed only by the bridge's test host, through ``angee_test_apps``."""

    name = "angee.workflows_checklists.testing"
    label = "workflows_checklists_testing"
    default_auto_field = "django.db.models.BigAutoField"
