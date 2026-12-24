"""Synthetic GraphQL data-resource contracts for MCP tool tests."""

import strawberry
import strawberry_django
from django.db import models
from graphql import (
    GraphQLArgument,
    GraphQLBoolean,
    GraphQLEnumType,
    GraphQLField,
    GraphQLID,
    GraphQLInputField,
    GraphQLInputObjectType,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)
from rebac.schema import parse_zed

from angee.base.fields.state import StateField
from angee.graphql.data.contracts import (
    DataQueryField,
    DataQueryFilter,
    DataQueryIdentity,
    DataQueryValueMap,
    DataResourceEnumValueMetadata,
    DataResourceFieldMetadata,
    DataResourceMetadata,
    DataResourceQuery,
    DataResourceRoots,
    DataResourceTypeNames,
)


class ProbeStatus(models.TextChoices):
    """A probe record's lifecycle; its GraphQL symbols differ from the stored values."""

    OPEN = "open", "Open"
    DONE = "done", "Done"


class ResourceToolProbe(models.Model):
    """Field shapes used to test bounded projections without a database table."""

    title = models.CharField(max_length=100)
    body = models.TextField()
    secret = models.CharField(max_length=100)
    optional_secret = models.CharField(max_length=100, null=True)
    status = StateField(choices_enum=ProbeStatus, default=ProbeStatus.OPEN)

    class Meta:
        app_label = "agents"
        managed = False
        verbose_name_plural = "probe records"


PROBE_DECLARATION = parse_zed(
    "definition tests/probe {\n"
    "    relation owner: auth/user\n"
    "    permission read = owner\n"
    "    permission read__secret = owner\n"
    "    permission read__optional_secret = owner\n"
    "}\n"
).get_definition("tests/probe")
"""The probe's declared policy: both secrets are owner-gated reads."""


@strawberry_django.type(ResourceToolProbe, name="ResourceToolProbe")
class ResourceToolProbeNode:
    """The probe node's Django type, which the compiler reads to name the model behind returned rows."""

    title: str


@strawberry.type
class _ProbeQuery:
    probe: ResourceToolProbeNode | None = None


class ResourceToolSchemas:
    """Small GraphQLSchemas duck type for registration-time generation."""

    def __init__(self, resources: tuple[DataResourceMetadata, ...]) -> None:
        self._resources = resources
        self._schema = _probe_schema(resources)
        self._types = strawberry.Schema(query=_ProbeQuery)

    def graphql_schema(self, name: str) -> GraphQLSchema:
        assert name == "console"
        return self._schema

    def build(self, name: str) -> strawberry.Schema:
        """Return the Strawberry schema naming the probe node's Django type.

        The introspected schema above carries no Strawberry field definitions, so no probe field labels a link.
        """

        assert name == "console"
        return self._types

    def resources(self, name: str) -> tuple[DataResourceMetadata, ...]:
        assert name == "console"
        return self._resources


def probe_resource(name: str) -> DataResourceMetadata:
    """Return one resource declaration whose roots are named by ``name``.

    ``title`` represents a probe; ``status`` is its state field, filterable by
    equality and membership through the value map its GraphQL symbols need.
    """

    status_values = tuple(DataResourceEnumValueMetadata(symbol) for symbol in ("OPEN", "DONE"))
    fields = (
        *(
            DataResourceFieldMetadata(
                name=column,
                model_field_name=column,
                kind="scalar",
                scalar="ID" if column == "id" else "String",
                readable=True,
            )
            for column in ("id", "title", "body", "secret", "optional_secret")
        ),
        DataResourceFieldMetadata(
            name="status", model_field_name="status", kind="enum", scalar="ProbeStatus",
            values=status_values, readable=True,
        ),
    )
    return DataResourceMetadata(
        model=ResourceToolProbe,
        model_label=f"agents.{name.title()}",
        resource_type=f"tests/{name}",
        app_label="agents",
        model_name=name,
        query=DataResourceQuery(
            identity=DataQueryIdentity("id"),
            fields={
                **{
                    column: DataQueryField(
                        kind="scalar", scalar="String", filter=DataQueryFilter(column, ("iContains",), "String")
                    )
                    for column in ("title", "body")
                },
                "status": DataQueryField(
                    kind="enum",
                    scalar="ProbeStatus",
                    values=status_values,
                    filter=DataQueryFilter(
                        "status",
                        ("exact", "inList", "isNull"),
                        "String",
                        value_map=(DataQueryValueMap("OPEN", "open"), DataQueryValueMap("DONE", "done")),
                    ),
                ),
            },
        ),
        roots=DataResourceRoots(list_name=name, detail_name=f"{name}_by_pk"),
        type_names=DataResourceTypeNames(node="ResourceToolProbe"),
        capabilities=("list", "detail"),
        fields=fields,
        record_representation="title",
    )


def _probe_schema(resources: tuple[DataResourceMetadata, ...]) -> GraphQLSchema:
    """Return an introspectable query schema matching the resource declarations."""

    node = GraphQLObjectType(
        "ResourceToolProbe",
        {
            "id": GraphQLField(GraphQLNonNull(GraphQLID)),
            "title": GraphQLField(GraphQLNonNull(GraphQLString)),
            "body": GraphQLField(GraphQLNonNull(GraphQLString)),
            "secret": GraphQLField(GraphQLNonNull(GraphQLString)),
            "optional_secret": GraphQLField(GraphQLString),
            "status": GraphQLField(GraphQLNonNull(GraphQLEnumType("ProbeStatus", {"OPEN": "open", "DONE": "done"}))),
        },
    )
    string_filter = GraphQLInputObjectType(
        "ProbeStringFilter",
        {"_ilike": GraphQLInputField(GraphQLString)},
    )
    status_filter = GraphQLInputObjectType(
        "ProbeStatusFilter",
        {
            "_eq": GraphQLInputField(GraphQLString),
            "_in": GraphQLInputField(GraphQLList(GraphQLNonNull(GraphQLString))),
            "_is_null": GraphQLInputField(GraphQLBoolean),
        },
    )
    where = GraphQLInputObjectType(
        "ProbeWhere",
        {
            "title": GraphQLInputField(string_filter),
            "body": GraphQLInputField(string_filter),
            "status": GraphQLInputField(status_filter),
        },
    )
    fields: dict[str, GraphQLField] = {}
    for resource in resources:
        if resource.roots.list_name:
            fields[resource.roots.list_name] = GraphQLField(
                GraphQLNonNull(GraphQLList(GraphQLNonNull(node))),
                args={
                    "limit": GraphQLArgument(GraphQLInt),
                    "offset": GraphQLArgument(GraphQLInt),
                    "where": GraphQLArgument(where),
                },
            )
        if resource.roots.detail_name:
            fields[resource.roots.detail_name] = GraphQLField(
                node,
                args={"id": GraphQLArgument(GraphQLNonNull(GraphQLID))},
            )
    return GraphQLSchema(query=GraphQLObjectType("Query", fields))
