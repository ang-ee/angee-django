"""Native app lifecycle for resource declaration checks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django import conf
from django.apps import AppConfig, apps
from django.core import checks

if TYPE_CHECKING:
    from django_compose.provision import ProvisionContext


class ResourcesConfig(AppConfig):
    """Validate rowless resource contracts after native app population."""

    default = True
    name = "angee.resources"

    def compose_provision(self, context: ProvisionContext) -> None:
        """Reload selected tiers idempotently; explicit project settings opt into demo.

        The load writes through the resource managers, so the database router
        places every row; provisioning passes no database.

        IAM depends on resources for its declarations, placing its provision
        hook later in app order. Run that idempotent hook here too so its checks
        and configured bootstrap admin precede every tier, including adapters
        that act as the admin. Resource-only hosts need no IAM.
        """

        if apps.is_installed("angee.iam"):
            getattr(apps.get_app_config("iam"), "compose_provision")(context)
        context.call('resources', 'load', include_demo=conf.settings.ANGEE_RESOURCE_INCLUDE_DEMO)

    def ready(self) -> None:
        super().ready()
        from angee.resources.kinds import check_entry_kind_registry
        from angee.resources.managers import check_resource_declarations
        from angee.resources.mixins import check_resource_load_mixins
        from angee.resources.sources import check_source_registry

        checks.register(check_entry_kind_registry, checks.Tags.models)
        checks.register(check_resource_load_mixins, checks.Tags.models)
        checks.register(check_source_registry, checks.Tags.models)
        # Before a load: every declared row as its resource class would load it, without the database.
        checks.register(check_resource_declarations, "resources")
