"""Django identity for checklists."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.apps import AppConfig

if TYPE_CHECKING:
    from django_compose.provision import ProvisionContext


class ChecklistsConfig(AppConfig):
    default = True
    name = "angee.checklists"
    requires_apps = ("django.contrib.contenttypes",)

    def ready(self) -> None:
        """Publish the records whose stored checklist state a refresh changed.

        ``ChecklistState.change_batch_targets`` names them; the state itself is no feed.
        """

        super().ready()
        from django.apps import apps

        from angee.base.signals import connect_observers

        connect_observers(apps.get_model("checklists", "ChecklistState"))

    def compose_provision(self, context: ProvisionContext) -> None:
        """Assess the stored checklist states that are behind on every provision (``checklist_states``).

        A new declaration of a model's checklist, or results stored before the
        model kept its state, reach the stored state here. With nothing behind it
        costs a few indexed reads per model that keeps a state.
        """

        context.call("checklist_states")
