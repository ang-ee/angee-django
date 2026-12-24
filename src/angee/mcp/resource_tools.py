"""Generate bounded read tools from the GraphQL data-resource registry.

The resource registry owns which models, roots, and fields a schema exposes. This
module translates that declaration once, when the process-wide MCP server is built,
then delegates document compilation and actor-scoped execution to
:class:`~angee.mcp.graphql.GraphQLTool`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django.db.models.fields.reverse_related import ForeignObjectRel
from fastmcp import FastMCP
from fastmcp.tools import Tool
from graphql import GraphQLInputObjectType, get_named_type
from strawberry.utils.str_converters import to_snake_case

from angee.base.permissions import declared_rebac_definition
from angee.graphql.access import is_gated_read_axis
from angee.graphql.data.contracts import DataResourceFieldMetadata, DataResourceMetadata
from angee.graphql.schema import GraphQLSchemas
from angee.mcp.graphql import (
    ACTOR_EXECUTION_META,
    FILTER_OPERATORS,
    RECORD_REPRESENTATION,
    GraphQLTool,
    register_graphql_tools,
)
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG, RESOURCE_READER_TOOL_TAG
from mcp.types import ToolAnnotations

RESOURCE_SCHEMA = "console"
"""Schema bucket used by the session UI for messaging, knowledge, and notes."""

MAX_SUMMARY_FIELDS = 8
"""Most fields one generated summary row carries, declared or defaulted."""


@dataclass(frozen=True, slots=True)
class ResourceToolCatalogueEntry:
    """One generated resource and the two tools that expose it."""

    name: str
    description: str
    query_tool: str
    read_tool: str


def register_resource_tools(server: FastMCP) -> None:
    """Register the honest resource catalogue and deterministic generated readers."""

    specs, catalogue = resource_tool_specs()
    server.add_tool(
        Tool.from_function(
            _catalogue_reader(catalogue),
            name="list_resources",
            description="List the data resources available through generated read tools.",
            annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
            meta=ACTOR_EXECUTION_META,
            tags={ALWAYS_LOADED_TOOL_TAG, RESOURCE_READER_TOOL_TAG},
        )
    )
    register_graphql_tools(server, list(specs))


def resource_tool_specs(
    schemas: GraphQLSchemas | None = None,
) -> tuple[tuple[GraphQLTool, ...], tuple[ResourceToolCatalogueEntry, ...]]:
    """Return generated GraphQL declarations and catalogue entries in stable order."""

    schemas = schemas or GraphQLSchemas.from_discovery()
    graphql_schema = schemas.graphql_schema(RESOURCE_SCHEMA)
    query_root = graphql_schema.query_type
    if query_root is None:
        raise ImproperlyConfigured(f"GraphQL schema {RESOURCE_SCHEMA!r} has no query root.")

    specs: list[GraphQLTool] = []
    catalogue: list[ResourceToolCatalogueEntry] = []
    resources = sorted(
        schemas.resources(RESOURCE_SCHEMA),
        key=lambda resource: (resource.roots.list_name or "", resource.model_label),
    )
    for resource in resources:
        list_name = resource.roots.list_name
        detail_name = resource.roots.detail_name
        if not list_name or not detail_name:
            continue
        if list_name not in query_root.fields or detail_name not in query_root.fields:
            raise ImproperlyConfigured(
                f"Resource {resource.model_label!r} declares missing console query roots {list_name!r}/{detail_name!r}."
            )

        list_field = query_root.fields[list_name]
        detail_field = query_root.fields[detail_name]
        _require_collection_arguments(resource, list_field)
        id_arg = _detail_id_arg(resource, detail_field)
        summary_fields, detail_fields, search_fields = _resource_projections(resource)
        filter_fields = _resource_filter_fields(resource)
        resource_name = to_snake_case(list_name)
        query_name = f"query_{resource_name}"
        read_name = f"read_{resource_name}"
        description = _resource_description(resource)
        source_label = RECORD_REPRESENTATION if _has_record_references(resource) else None
        specs.extend(
            (
                GraphQLTool(
                    operation=list_name,
                    name=query_name,
                    fields=summary_fields,
                    description=f"Query a bounded summary list of {description}.",
                    schema=RESOURCE_SCHEMA,
                    limit_arg="limit",
                    args=("offset",),
                    search_fields=search_fields,
                    filter_fields=filter_fields,
                    tags=frozenset({RESOURCE_READER_TOOL_TAG}),
                    source_label=source_label,
                ),
                GraphQLTool(
                    operation=detail_name,
                    name=read_name,
                    fields=detail_fields,
                    description=f"Read one {description} record by public id.",
                    schema=RESOURCE_SCHEMA,
                    id_arg=id_arg,
                    tags=frozenset({RESOURCE_READER_TOOL_TAG}),
                    source_label=source_label,
                ),
            )
        )
        catalogue.append(
            ResourceToolCatalogueEntry(
                name=resource_name,
                description=description,
                query_tool=query_name,
                read_tool=read_name,
            )
        )
    return tuple(specs), tuple(catalogue)


def check_resource_tool_specs(
    app_configs: Any = None,
    **kwargs: Any,
) -> list[checks.CheckMessage]:
    """Fail Django's system check when console resources cannot compile to tools.

    It compiles every generated reader, summary projection and filter included, onto a throwaway
    server, so drift fails here instead of in the first agent turn that builds the process server.
    """

    del app_configs, kwargs
    try:
        register_resource_tools(FastMCP(name="angee.mcp.E001"))
    except Exception as error:  # noqa: BLE001 - system checks must report drift, not abort registration
        return [
            checks.Error(
                f"Generated MCP resource tools do not match the console schema: {error}",
                hint="Rebuild the runtime/schema or fix the owning resource metadata/root contract.",
                id="angee.mcp.E001",
            )
        ]
    return []


def _catalogue_reader(
    catalogue: tuple[ResourceToolCatalogueEntry, ...],
) -> Callable[[], dict[str, list[dict[str, str]]]]:
    """Bind the immutable generated catalogue into a request-independent callable."""

    def list_resources() -> dict[str, list[dict[str, str]]]:
        """Return generated resources, independent of the caller's row visibility."""

        return {
            "resources": [
                {
                    "name": entry.name,
                    "description": entry.description,
                    "query_tool": entry.query_tool,
                    "read_tool": entry.read_tool,
                }
                for entry in catalogue
            ]
        }

    return list_resources


def _resource_projections(
    resource: DataResourceMetadata,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return summary, detail, and search projections from resource-owned metadata."""

    readable = tuple(field for field in resource.fields if _is_safe_scalar(resource, field))
    if not readable:
        raise ImproperlyConfigured(f"Resource {resource.model_label!r} exposes no safe scalar fields.")

    detail = _with_public_id(resource, tuple(field.name for field in readable))
    summary = _with_public_id(resource, _summary_field_names(resource, readable))
    search = tuple(
        field.name
        for field in readable
        if resource.query.fields.get(field.name) is not None
        and resource.query.fields[field.name].filter is not None
        and field.scalar == "String"
        and field.name != resource.query.identity.field
    )
    return summary, detail, search


def _summary_field_names(
    resource: DataResourceMetadata,
    readable: tuple[DataResourceFieldMetadata, ...],
) -> tuple[str, ...]:
    """Return the resource's declared summary row, or its representation and status or choice fields.

    A row summary identifies a record and says where it stands; ``read_*``
    returns the rest. Resource metadata resolves a declaration against the final
    readable node, as it does ``context_fields``; this reader adds only its own
    projection rule, the same one its default and detail rows follow: bounded,
    ungated leaves, at most :data:`MAX_SUMMARY_FIELDS`.
    """

    candidates = {field.name: field for field in readable if _is_summary_field(resource, field)}
    declared = resource.summary_fields
    if declared:
        unavailable = [name for name in declared if name not in candidates]
        if unavailable:
            raise ImproperlyConfigured(
                f"Resource {resource.model_label!r} declares summary_fields {unavailable!r} that are not readable "
                "bounded leaves of its generated reader."
            )
        if len(declared) > MAX_SUMMARY_FIELDS:
            raise ImproperlyConfigured(
                f"Resource {resource.model_label!r} declares {len(declared)} summary_fields; a summary row carries "
                f"at most {MAX_SUMMARY_FIELDS}."
            )
        return declared
    defaulted = (
        resource.record_representation,
        *(name for name, field in candidates.items() if _is_status_like(field)),
    )
    return tuple(dict.fromkeys(name for name in defaulted if name in candidates))[:MAX_SUMMARY_FIELDS]


def _is_status_like(field: DataResourceFieldMetadata) -> bool:
    """Whether the field's own metadata says where a record stands: a status presentation or a closed choice."""

    return field.status_display is not None or field.kind == "enum"


def _resource_filter_fields(resource: DataResourceMetadata) -> tuple[str, ...]:
    """Return the resource's filterable fields a generated query offers as exact, list or range filters."""

    return tuple(
        name
        for name, query_field in resource.query.fields.items()
        if (spec := query_field.filter) is not None
        and spec.scalar != "JSON"
        and not set(spec.operators).isdisjoint(FILTER_OPERATORS)
    )


def _is_safe_scalar(resource: DataResourceMetadata, field: DataResourceFieldMetadata) -> bool:
    """Return whether a metadata field can be projected without a nested selection.

    A non-null field the model's declared policy gates with ``read__<field>`` is
    left out: redaction would null it and fail the projection. The tool shape is
    static, so it reads the composed declaration, never the database-synced policy.
    """

    if not field.readable or field.kind not in {"scalar", "enum"} or field.scalar == "JSON":
        return False
    model = resource.model
    if model is None:
        return True
    model_field = _model_field(model, field)
    if model_field is None:
        return True
    return model_field.null or not is_gated_read_axis(model, model_field.name, definition_for=declared_rebac_definition)


def _is_summary_field(resource: DataResourceMetadata, field: DataResourceFieldMetadata) -> bool:
    """Keep collection rows narrow by omitting unbounded text and JSON bodies."""

    model = resource.model
    if model is None:
        return field.scalar != "JSON"
    model_field = _model_field(model, field)
    return not isinstance(model_field, models.TextField)


def _with_public_id(resource: DataResourceMetadata, fields: tuple[str, ...]) -> tuple[str, ...]:
    """Expose the resource public id as the compiler-owned ``sqid`` name exactly once."""

    projected = tuple("sqid" if name == resource.query.identity.field else name for name in fields)
    return projected if "sqid" in projected else ("sqid", *projected)


def _model_field(
    model: type[models.Model],
    field: DataResourceFieldMetadata,
) -> models.Field[Any, Any] | ForeignObjectRel | None:
    """Return the Django field the resource metadata resolved behind a wire field, if any.

    The metadata finalizes ``model_field_name`` for aliased wire names and leaves
    it empty for a field no model column backs, so this never re-decodes the name.
    """

    return None if field.model_field_name is None else model._meta.get_field(field.model_field_name)


def _has_record_references(resource: DataResourceMetadata) -> bool:
    """Whether the readers publish a record reference per returned row: a model's rows identified by a public ``ID``.

    Such readers declare ``source_label=RECORD_REPRESENTATION``, which the compiler resolves; a computed
    resource, or one keyed by another scalar, has no record identity to reference.
    """

    identity = next((field for field in resource.fields if field.name == resource.query.identity.field), None)
    return resource.model is not None and identity is not None and identity.scalar == "ID"


def _resource_description(resource: DataResourceMetadata) -> str:
    """Return the model-owned human name used by the generated catalogue."""

    if resource.model is None:
        return resource.model_label
    return str(resource.model._meta.verbose_name_plural)


def _require_collection_arguments(resource: DataResourceMetadata, field: Any) -> None:
    """Fail at registration if a console collection cannot honor the bounded contract."""

    missing = sorted({"limit", "offset"}.difference(field.args))
    if missing:
        raise ImproperlyConfigured(
            f"Resource {resource.model_label!r} collection {resource.roots.list_name!r} "
            f"lacks generated-tool argument(s) {missing}."
        )


def _detail_id_arg(resource: DataResourceMetadata, field: Any) -> str:
    """Return the root argument carrying the public id for one detail operation."""

    if "id" in field.args:
        return "id"
    for name, argument in field.args.items():
        input_type = get_named_type(argument.type)
        if isinstance(input_type, GraphQLInputObjectType):
            input_fields = input_type.fields
            if "id" in input_fields:
                return str(name)
    raise ImproperlyConfigured(
        f"Resource {resource.model_label!r} detail {resource.roots.detail_name!r} has no public-id argument."
    )
