"""Django identity for reusable contact composition fixtures."""

from django.apps import AppConfig


class ContactFixtureConfig(AppConfig):
    """Compose fixture-owned contact attributes."""

    name = "angee.parties.testing"
    label = "parties_fixture"
    requires_apps = ("angee.parties",)
