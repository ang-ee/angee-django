"""Django identity of the knowledge workflow steps addon."""

from django.apps import AppConfig


class WorkflowsKnowledgeConfig(AppConfig):
    """Name the addon readably: its steps are grouped under this name in Studio."""

    name = "angee.workflows_knowledge"
    verbose_name = "Knowledge"
