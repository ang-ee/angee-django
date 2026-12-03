"""Django identity for the pgvector test provider settings."""

from django.apps import AppConfig


class PgVectorSuiteConfig(AppConfig):
    name = "angee.knowledge_graph_pgvector.tests"
    label = "pgvector_suite"
    requires_apps = ("angee.agents",)
