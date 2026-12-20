"""Assemble a named GraphQL schema from the installed apps' contributions.

An addon contributes by defining ``schemas`` in its ``schema`` module: a mapping
of schema name to lists of queries, mutations, types, extensions and Hasura
resources. A resource contributes its roots, types and frontend metadata together.
Only addons are asked: an unrelated app may have a ``schema`` module of its own.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

import strawberry
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import module_has_submodule
from django_compose.components import installed_components
from strawberry.tools import merge_types
from strawberry.types import ExecutionContext
from strawberry_django_hasura import hasura_config

from angee.base.exceptions import DomainError
from graphql import GraphQLError


class AngeeSchema(strawberry.Schema):
    def process_errors(self, errors: list[GraphQLError], execution_context: ExecutionContext | None = None) -> None:
        """Put a ``DomainError``'s code in ``extensions.code``, where clients match on it.

        Strawberry calls this for errors from every phase, parsing included, before the response is built.
        """

        for error in errors:
            if isinstance(error.original_error, DomainError):
                error.extensions = {**(error.extensions or {}), "code": error.original_error.code}
        super().process_errors(errors, execution_context)


def schema_parts() -> dict[str, dict[str, list[Any]]]:
    """Collect schema contributions once per discovery, in installed app order."""
    addons = installed_components(settings.COMPOSE_COMPONENT_GROUP).providers
    result: dict[str, dict[str, list[Any]]] = {}
    for config in apps.get_app_configs():
        if config.name not in addons or not module_has_submodule(config.module, "schema"):
            continue
        contributions = getattr(import_module(f"{config.name}.schema"), "schemas", {})
        for name, contributed in contributions.items():
            if not isinstance(name, str) or not name.isidentifier():
                raise ImproperlyConfigured(f"{config.name} declares invalid GraphQL schema name {name!r}.")
            parts = result.setdefault(name, {
                "query": [], "mutation": [], "types": [], "extensions": [], "resources": [],
            })
            for key, values in contributed.items():
                if key not in parts:
                    raise ImproperlyConfigured(f"{config.name} contributes unsupported {key!r} to schema {name!r}.")
                parts[key].extend(values)
    for parts in result.values():
        for resource in parts["resources"]:
            parts["query"].append(resource.query)
            parts["mutation"].append(resource.mutation)
            parts["types"].extend((resource.node_type, *resource.types))

    # Extend only the endpoints declared by this host's addons.
    from angee.graphql.actions import ActionQuery
    from angee.graphql.impl import ConsoleImplChoicesQuery
    from angee.graphql.related_counts import RelatedCountQuery
    from angee.graphql.trash import TrashMutation

    for name in ("public", "console"):
        if name in result:
            result[name]["mutation"].append(TrashMutation)
    if "console" in result:
        result["console"]["query"].extend((ActionQuery, RelatedCountQuery, ConsoleImplChoicesQuery))
    return result


def build_schema(name: str, *, parts: dict[str, list[Any]] | None = None) -> AngeeSchema:
    """Build the same named schema for HTTP serving and the compose snapshot."""
    if parts is None:
        parts = schema_parts().get(name)
    if not parts or not parts["query"]:
        raise ImproperlyConfigured(f"No enabled addon contributes a query to the {name!r} GraphQL schema.")
    return AngeeSchema(
        query=merge_types("Query", tuple(parts["query"])),
        mutation=merge_types("Mutation", tuple(parts["mutation"])) if parts["mutation"] else None,
        types=parts["types"],
        extensions=parts["extensions"],
        config=hasura_config(),
    )
