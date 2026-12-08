"""Django identity for the record-activity authorization fixture."""

from django.apps import AppConfig


class ChatterActivityConfig(AppConfig):
    """Contribute chatter record access to project activities."""

    name = "angee.projects.testing.chatter"
    label = "projects_test_chatter"
    requires_apps = ("angee.projects", "angee.messaging.testing.chatter")
