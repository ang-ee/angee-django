"""Django app identity for the optional workflows test composition."""

from django.apps import AppConfig


class WorkflowsTestingConfig(AppConfig):
    """Install the native synthetic run subject used by the workflow test host."""

    name = "angee.workflows.testing"
    label = "workflows_testing"


class SharedWorkflowsTestingConfig(WorkflowsTestingConfig):
    """Register legacy concrete declarations in the shared source test project."""

    default = False

    def import_models(self) -> None:
        super().import_models()
        from . import shared_models  # noqa: F401 - register source test models during Django population
