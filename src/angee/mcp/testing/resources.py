"""Synthetic GraphQL data-resource contracts for MCP tool tests."""

from enum import Enum
from typing import Any

import strawberry
import strawberry_django
from django.db import models
from graphql import GraphQLSchema
from rebac.schema import parse_zed
from strawberry.schema.config import StrawberryConfig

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


class ResourceToolSchemas:
    """Small GraphQLSchemas duck type for registration-time generation."""

    def __init__(self, resources: tuple[DataResourceMetadata, ...]) -> None:
        self._resources = resources
        self._schema = _probe_schema(resources)

    def build(self, name: str) -> strawberry.Schema:
        assert name == "console"
        return self._schema

    def graphql_schema(self, name: str) -> GraphQLSchema:
        """Return the introspectable schema of :meth:`build`, as ``GraphQLSchemas.graphql_schema`` does."""

        return self.build(name)._schema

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


@strawberry.enum(name="ProbeStatus")
class ProbeStatusSymbol(Enum):
    """The probe status's GraphQL symbols over its stored values."""

    OPEN = ProbeStatus.OPEN.value
    DONE = ProbeStatus.DONE.value


@strawberry_django.type(ResourceToolProbe, name="ResourceToolProbe")
class ResourceToolProbeNode:
    """The probe's Django-backed node; each field reads its model column, as a generated resource node does."""

    id: strawberry.ID
    title: str
    body: str
    secret: str
    optional_secret: str | None
    status: ProbeStatusSymbol


@strawberry.input(name="ProbeStringFilter")
class ProbeStringFilter:
    ilike: str | None = strawberry.field(name="_ilike", default=None)


@strawberry.input(name="ProbeStatusFilter")
class ProbeStatusFilter:
    eq: str | None = strawberry.field(name="_eq", default=None)
    in_list: list[str] | None = strawberry.field(name="_in", default=None)
    is_null: bool | None = strawberry.field(name="_is_null", default=None)


@strawberry.input(name="ProbeWhere")
class ProbeWhere:
    title: ProbeStringFilter | None = None
    body: ProbeStringFilter | None = None
    status: ProbeStatusFilter | None = None


def _probe_rows(
    limit: int | None = None, offset: int | None = None, where: ProbeWhere | None = None,
) -> list[ResourceToolProbeNode]:
    return []


def _probe_row(id: strawberry.ID) -> ResourceToolProbeNode | None:
    return None


def _probe_schema(resources: tuple[DataResourceMetadata, ...]) -> strawberry.Schema:
    """Return the console bucket's Strawberry schema: each resource's list and detail roots over the probe node."""

    roots: dict[str, Any] = {}
    for index, resource in enumerate(resources):
        if resource.roots.list_name:
            roots[f"list_{index}"] = strawberry.field(resolver=_probe_rows, name=resource.roots.list_name)
        if resource.roots.detail_name:
            roots[f"detail_{index}"] = strawberry.field(resolver=_probe_row, name=resource.roots.detail_name)
    query = strawberry.type(type("Query", (), roots))
    return strawberry.Schema(query=query, config=StrawberryConfig(auto_camel_case=False))
