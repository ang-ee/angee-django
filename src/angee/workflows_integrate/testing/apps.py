from django.apps import AppConfig


class WorkflowsIntegrateTestingConfig(AppConfig):
    """Compose the native test bridge models beside their integration parent."""

    name = "angee.workflows_integrate.testing"
    label = "workflows_integrate_testing"
