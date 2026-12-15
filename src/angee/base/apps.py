"""Django lifecycle and Angee provisioning for the foundation addon."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.apps import AppConfig
from django.conf import settings
from django.core import checks
from django_compose.serving import artifact_path

if TYPE_CHECKING:
    from django_compose.provision import ProvisionContext


class BaseConfig(AppConfig):
    name = "angee.base"
    label = "base"
    requires_apps = ("django.contrib.contenttypes", "django.contrib.auth", "rebac")

    def ready(self) -> None:
        from . import checks as _checks  # noqa: F401 - register Django system checks
        from .permissions import bind_rebac_schema, declared_schema_path, merged_schema_relpath
        from .signals import connect_model_signals

        if getattr(settings, "COMPOSE_SNAPSHOT", None) is not None:
            for config in self.apps.get_app_configs():
                if declared_schema_path(config) is not None:
                    bind_rebac_schema(config, artifact_path(merged_schema_relpath(config.name)))
        connect_model_signals()

    def compose_provision(self, context: ProvisionContext) -> None:
        """Synchronize the composed policy once the host has provisioned its tables."""
        if checks.tag_exists(checks.Tags.security):
            context.call("check", tags=[checks.Tags.security])
        context.call(
            "rebac",
            "sync",
            database=context.database,
            prune_stale=True,
            yes=True,
            force_overwrite=settings.ANGEE_REBAC_FORCE_OVERWRITE,
            skip_checks=True,
        )
