"""Django configuration for the GraphQL runtime."""

from __future__ import annotations

from functools import partial

from django.apps import AppConfig
from django.core import checks

from angee.base.conf import check_callable_settings

check_settings = partial(check_callable_settings, single=("ANGEE_IMPL_CHOICES_ADMISSION",))


class GraphQLConfig(AppConfig):
    """The GraphQL app. It owns no tables; it serves the addons' schemas."""

    default = True
    name = "angee.graphql"

    def ready(self) -> None:
        from angee.graphql import field_types  # noqa: F401 - register scalar mappings before schema discovery
        from angee.graphql.related_counts import check_related_counts

        checks.register(check_settings, checks.Tags.security)
        checks.register(check_related_counts, checks.Tags.models)
