"""Django identity for the record-task authorization fixture."""

from django.apps import AppConfig


class ChatterTaskConfig(AppConfig):
    """Contribute chatter record access to project tasks."""

    name = "angee.projects.testing.chatter"
    label = "projects_test_chatter"
    requires_apps = ("angee.projects", "angee.messaging.testing.chatter")
