"""Native test app identity for fixture-only backend declarations."""

from django.apps import AppConfig


class VcsSuiteConfig(AppConfig):
    name = "angee.integrate_vcs.tests"
    label = "integrate_vcs_suite"
    requires_apps = ("angee.integrate_vcs",)
