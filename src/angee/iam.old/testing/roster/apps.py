"""Django identity for the live-roster authority test contribution."""

from django.apps import AppConfig


class RosterTestingConfig(AppConfig):
    name = "angee.iam.testing.roster"
    label = "iam_roster_test"
    requires_apps = ("angee.iam", "angee.spaces")
