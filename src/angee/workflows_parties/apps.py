"""Django identity of the parties workflow steps addon."""

from django.apps import AppConfig


class WorkflowsPartiesConfig(AppConfig):
    """Name the addon readably: its steps are grouped under this name in Studio."""

    name = "angee.workflows_parties"
    verbose_name = "Parties"
