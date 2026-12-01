"""Native knowledge suite declarations."""

from django.apps import AppConfig


class KnowledgeSuiteConfig(AppConfig):
    name = "angee.knowledge.tests"
    label = "knowledge_suite"
    requires_apps = ("angee.knowledge",)
