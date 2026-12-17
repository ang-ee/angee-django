"""Django configuration for the Angee model foundation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.apps import AppConfig

if TYPE_CHECKING:
    from django_compose.provision import ProvisionContext


class BaseConfig(AppConfig):
    """The foundation app. It owns no tables; it supplies the abstract record models."""

    default = True
    name = "angee.base"
    label = "base"
    requires_apps = ("django.contrib.contenttypes", "django.contrib.auth", "rebac")

    def compose_provision(self, context: ProvisionContext) -> None:
        """Load every app's ``permissions.zed`` into the database after migrations."""

        context.call("rebac", "sync", database=context.database, yes=True)
