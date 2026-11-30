"""Synthetic GraphQL data-resource contracts for MCP tool tests."""

from django.db import models
from graphql import (
    GraphQLArgument,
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

from angee.graphql.data.contracts import (
    DataQueryField,
    DataQueryFilter,
    DataQueryIdentity,
    DataResourceFieldMetadata,
    DataResourceMetadata,
    DataResourceQuery,
    DataResourceRoots,
    DataResourceTypeNames,
)


class ResourceToolProbe(models.Model):
    """Field shapes used to test bounded projections without a database table."""

    title = models.CharField(max_length=100)
    body = models.TextField()
    secret = models.CharField(max_length=100)
    optional_secret = models.CharField(max_length=100, null=True)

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


class ResourceToolSchemas:
    """Small GraphQLSchemas duck type for registration-time generation."""

    def __init__(self, resources: tuple[DataResourceMetadata, ...]) -> None:
        self._resources = resources
        self._schema = _probe_schema(resources)

    def graphql_schema(self, name: str) -> GraphQLSchema:
        assert name == "console"
        return self._schema

    def resources(self, name: str) -> tuple[DataResourceMetadata, ...]:
        assert name == "console"
        return self._resources


def probe_resource(name: str) -> DataResourceMetadata:
    """Return one resource declaration whose roots are named by ``name``."""

    fields = tuple(
        DataResourceFieldMetadata(
            name=column,
            model_field_name=column,
            kind="scalar",
            scalar="ID" if column == "id" else "String",
            readable=True,
        )
        for column in ("id", "title", "body", "secret", "optional_secret")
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
                name: DataQueryField(
                    kind="scalar", scalar="String", filter=DataQueryFilter(name, ("iContains",), "String")
                )
                for name in ("title", "body")
            },
        ),
        roots=DataResourceRoots(list_name=name, detail_name=f"{name}_by_pk"),
        type_names=DataResourceTypeNames(node="ResourceToolProbe"),
        capabilities=("list", "detail"),
        fields=fields,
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
        },
    )
    string_filter = GraphQLInputObjectType(
        "ProbeStringFilter",
        {"_ilike": GraphQLInputField(GraphQLString)},
    )
    where = GraphQLInputObjectType(
        "ProbeWhere",
        {
            "title": GraphQLInputField(string_filter),
            "body": GraphQLInputField(string_filter),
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
