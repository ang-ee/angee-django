"""Django configuration for the parties and knowledge bridge: guard the people vault's move from knowledge."""

from __future__ import annotations

from django.apps import AppConfig


class PartiesKnowledgeConfig(AppConfig):
    """Refuse a resource load that would make a second people vault."""

    default = True
    name = "angee.parties_knowledge"

    def ready(self) -> None:
        """Connect the guard to the resource load."""

        super().ready()
        from angee.parties_knowledge import signals

        signals.connect()
