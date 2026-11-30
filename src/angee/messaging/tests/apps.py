"""Django identity for the messaging test settings contributor."""

from django.apps import AppConfig


class MessagingFixtureConfig(AppConfig):
    """Install test-only backend declarations."""

    name = "angee.messaging.tests"
    label = "messaging_fixture"
    requires_apps = ("angee.messaging", "angee.work")
