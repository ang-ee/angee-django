"""Compose executable GraphQL fixture contributions through their native contract."""

from typing import Any

from django.apps import AppConfig

from angee.base.testing.packages import make_addon
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas


def schema_addon(schemas: dict[str, dict[str, tuple[object, ...]]]) -> AppConfig:
    """Build a package-backed addon exposing the supplied executable schema objects."""

    return make_addon(schemas=schemas)


def addon_schema(schemas: dict[str, Any], name: str, *composed: dict[str, Any]) -> Any:
    """Build one addon-only GraphQL schema from its raw ``schemas`` mapping.

    ``composed`` mappings (another addon's ``schemas``, e.g. the shared record
    verbs) contribute their same-named bucket parts after the addon's own.
    """

    parts = {
        key: tuple(part for source in (schemas, *composed) for part in source.get(name, {}).get(key, ()))
        for key in SCHEMA_PART_KEYS
    }
    return GraphQLSchemas([schema_addon({name: parts})]).build(name)
