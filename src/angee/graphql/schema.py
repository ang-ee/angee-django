"""Assemble a named GraphQL schema from the installed apps' contributions.

An addon contributes by defining ``schemas`` in its ``schema`` module: a mapping
of schema name to ``{"query": [...], "mutation": [...], "types": [...]}``.
Only addons are asked: an unrelated app may have a ``schema`` module of its own.
"""

from __future__ import annotations

from importlib import import_module

import strawberry
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import module_has_submodule
from django_compose.components import installed_components
from strawberry.tools import merge_types


def build_schema(name: str) -> strawberry.Schema:
    """Merge every enabled addon's contribution to the schema called ``name``."""

    addons = installed_components(settings.COMPOSE_COMPONENT_GROUP).providers
    parts: dict[str, list[type]] = {"query": [], "mutation": [], "types": []}
    for config in apps.get_app_configs():
        if config.name not in addons or not module_has_submodule(config.module, "schema"):
            continue
        contributed = getattr(import_module(f"{config.name}.schema"), "schemas", {}).get(name, {})
        for key, values in contributed.items():
            parts[key].extend(values)
    if not parts["query"]:
        raise ImproperlyConfigured(f"No enabled addon contributes a query to the {name!r} GraphQL schema.")
    return strawberry.Schema(
        query=merge_types("Query", tuple(parts["query"])),
        mutation=merge_types("Mutation", tuple(parts["mutation"])) if parts["mutation"] else None,
        types=parts["types"],
    )
