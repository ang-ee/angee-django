"""Native test app identity for base's own test models."""

from django.apps import AppConfig


class BaseSuiteConfig(AppConfig):
    name = "angee.base.tests"
    label = "base_suite"
    requires_apps = ("angee.base",)
