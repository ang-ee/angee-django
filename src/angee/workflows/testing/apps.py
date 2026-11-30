"""Django app identity for the optional workflows test composition."""

from django.apps import AppConfig


class WorkflowsTestingConfig(AppConfig):
    """Install the native synthetic run subject used by the workflow test host."""

    default = False
    name = "angee.workflows.testing"
    label = "workflows_testing"


class SharedWorkflowsTestingConfig(WorkflowsTestingConfig):
    """Keep the historical package root usable by bare source test projects."""

    default = True

    def import_models(self) -> None:
        super().import_models()
        from . import shared_models  # noqa: F401 - register source test models during Django population
