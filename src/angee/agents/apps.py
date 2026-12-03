"""Django config for Angee's agents addon."""

from __future__ import annotations

from django.apps import AppConfig
from django.core import checks


class AgentsConfig(AppConfig):
    """Source app manifest for agent catalogue models."""

    default = True
    name = "angee.agents"

    def ready(self) -> None:
        """Run agents ready-time hooks after app population."""

        super().ready()
        from angee.agents import signals
        from angee.agents.checks import check_approved_deployments

        signals.connect()
        checks.register(check_approved_deployments, checks.Tags.compatibility)
