"""Native test app identity for fixture-only backend declarations."""

from django.apps import AppConfig


class AgentSuiteConfig(AppConfig):
    name = "angee.agents.tests"
    label = "agents_suite"
    requires_apps = ("angee.agents",)
