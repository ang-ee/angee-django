"""Django configuration for the GraphQL runtime."""

from __future__ import annotations

from django.apps import AppConfig


class GraphQLConfig(AppConfig):
    """The GraphQL app. It owns no tables; it serves the addons' schemas."""

    default = True
    name = "angee.graphql"

    def ready(self) -> None:
        from angee.graphql import field_types  # noqa: F401 - register scalar mappings before schema discovery
