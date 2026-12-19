"""Assemble a named GraphQL schema from the installed apps' contributions.

An addon contributes by defining ``schemas`` in its ``schema`` module: a mapping
of schema name to ``{"query": [...], "mutation": [...], "types": [...], "extensions": [...]}``;
every key but ``query`` may be left out.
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


def build_schema(name: str) -> strawberry.Schema:
    """Merge every enabled addon's contribution to the schema called ``name``."""

    addons = installed_components(settings.COMPOSE_COMPONENT_GROUP).providers
    parts: dict[str, list[Any]] = {"query": [], "mutation": [], "types": [], "extensions": []}
    for config in apps.get_app_configs():
        if config.name not in addons or not module_has_submodule(config.module, "schema"):
            continue
        contributed = getattr(import_module(f"{config.name}.schema"), "schemas", {}).get(name, {})
        for key, values in contributed.items():
            parts[key].extend(values)
    if not parts["query"]:
        raise ImproperlyConfigured(f"No enabled addon contributes a query to the {name!r} GraphQL schema.")
    return AngeeSchema(
        query=merge_types("Query", tuple(parts["query"])),
        mutation=merge_types("Mutation", tuple(parts["mutation"])) if parts["mutation"] else None,
        types=parts["types"],
        extensions=parts["extensions"],
        config=hasura_config(),
    )
