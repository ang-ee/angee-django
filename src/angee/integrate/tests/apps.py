"""Django app identity for the test bridge."""

from django.apps import AppConfig


class IntegrationSuiteConfig(AppConfig):
    name = "angee.integrate.tests"
    label = "integrate_suite"
    requires_apps = ("angee.integrate", "angee.messaging")
