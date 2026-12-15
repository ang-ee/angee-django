"""Python declarations for the FormSpec shared by producers and the UI."""

from __future__ import annotations

import json
from collections.abc import Iterator
from functools import cache
from typing import Annotated, Any, Literal, Required, TypedDict

from pydantic import Field as SchemaField
from pydantic import TypeAdapter, with_config
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue
from pydantic_core import core_schema

from angee.base.json_schema import SCHEMA_ANNOTATIONS, materialize_schema, schema_nodes, validator

type JsonValue = None | str | float | bool | list[JsonValue] | dict[str, JsonValue]
type NonEmptyText = Annotated[str, SchemaField(min_length=1)]
type NonNegativeInt = Annotated[int, SchemaField(ge=0)]
type FieldType = Literal["string", "integer", "number", "boolean", "object", "array", "null"]


@with_config(extra="forbid")
class FilterGroup(TypedDict, total=False):
    operator: Required[Literal["and", "or"]]
    key: str
    value: Required[list[Filter]]


@with_config(extra="forbid")
class FilterClause(TypedDict, total=False):
    operator: Required[Literal[
        "eq", "ne", "eqs", "nes", "lt", "gt", "lte", "gte", "in", "nin", "ina", "nina",
        "contains", "ncontains", "containss", "ncontainss", "between", "nbetween", "null", "nnull",
        "startswith", "nstartswith", "startswiths", "nstartswiths", "endswith", "nendswith", "endswiths", "nendswiths",
    ]]
    field: Required[NonEmptyText]
    value: JsonValue


type Filter = Annotated[FilterGroup | FilterClause, SchemaField(discriminator="operator")]


@with_config(extra="forbid")
class RelationCreate(TypedDict, total=False):
    resource: Required[NonEmptyText]
    defaultValues: dict[str, JsonValue]
    actionLabel: NonEmptyText
    title: NonEmptyText


@with_config(extra="forbid")
class Relation(TypedDict, total=False):
    resource: Required[NonEmptyText]
    permission: Annotated[str, SchemaField(pattern="^[a-z][a-z0-9_]*$")]
    labelField: NonEmptyText
    filters: list[Filter]
    create: RelationCreate


def relation_positions(
    schema: dict[str, Any], value: Any,
) -> Iterator[tuple[tuple[str | int, ...], dict[str, Any], str]]:
    """Locate string values at declared relation positions in a finite schema.

    Local references and allOf contribute together; anyOf/oneOf contribute only
    branches valid for the original value. Literal strings outside those
    positions carry no relation intent.
    """
    if not any(node.get("relation") for node in schema_nodes(schema)):
        return
    schema = materialize_schema(schema, annotations=SCHEMA_ANNOTATIONS | {"relation"})

    def visit(
        node: Any, item: Any, path: tuple[str | int, ...],
    ) -> Iterator[tuple[tuple[str | int, ...], dict[str, Any], str]]:
        if not isinstance(node, dict) or item is None:
            return
        if (relation := node.get("relation")) and isinstance(item, str):
            yield path, relation, item
        if isinstance(item, dict):
            for name, child in node.get("properties", {}).items():
                if name in item:
                    yield from visit(child, item[name], (*path, name))
        elif isinstance(item, list):
            prefix = node.get("prefixItems", ())
            for index, element in enumerate(item):
                yield from visit(prefix[index] if index < len(prefix) else node.get("items"), element, (*path, index))
        for child in node.get("allOf", ()):
            yield from visit(child, item, path)
        for choice in ("anyOf", "oneOf"):
            for child in node.get(choice, ()):
                if validator(child).is_valid(item):
                    yield from visit(child, item, path)

    yield from visit(schema, value, ())


@with_config(extra="forbid")
class ShowWhen(TypedDict):
    """Show the field only while the sibling field holds one of the listed values."""

    field: NonEmptyText
    values: Annotated[list[JsonValue], SchemaField(alias="in", min_length=1)]


@with_config(json_schema_extra={"additionalProperties": {"$ref": "#/$defs/JsonValue"}})
class Option(TypedDict, total=False):
    """An option whose additional attributes carry JSON extension values."""

    value: Required[JsonValue]
    label: Required[NonEmptyText]
    disabled: bool


class Annotations(TypedDict, total=False):
    title: str
    description: NonEmptyText
    readOnly: bool
    propertyOrder: list[NonEmptyText]
    widget: NonEmptyText
    label: NonEmptyText
    addLabel: NonEmptyText
    removeLabel: NonEmptyText
    placeholder: NonEmptyText
    hidden: bool
    showWhen: ShowWhen
    layout: Literal["context", "input"]
    omittable: bool
    presenceRequired: bool
    defaultValue: JsonValue
    options: list[Option]
    relation: Relation
    widgetOptions: dict[str, JsonValue]


@with_config(extra="forbid")
class Discriminator(TypedDict):
    propertyName: NonEmptyText


@with_config(extra="forbid", title="FormSpecWire")
class Field(Annotations, total=False):
    type: FieldType | Literal["any"] | list[FieldType]
    required: list[str]
    nullable: bool
    minimum: float
    maximum: float
    default: JsonValue
    const: JsonValue
    format: NonEmptyText
    pattern: str
    enum: list[JsonValue]
    discriminator: Discriminator
    minLength: NonNegativeInt
    maxLength: NonNegativeInt
    minItems: NonNegativeInt
    maxItems: NonNegativeInt
    properties: dict[str, Field]
    defs: Annotated[dict[str, Field], SchemaField(alias="$defs")]
    definitions: dict[str, Field]
    items: Field
    if_: Annotated[Field, SchemaField(alias="if")]
    then: Field
    else_: Annotated[Field, SchemaField(alias="else")]
    not_: Annotated[Field, SchemaField(alias="not")]
    oneOf: list[Field]
    anyOf: list[Field]
    allOf: list[Field]
    ref: Annotated[str, SchemaField(alias="$ref")]
    additionalProperties: bool | Field
    prefixItems: list[Field]


class FormSpecJsonSchema(GenerateJsonSchema):
    """Emit titles only for definitions and Ajv-compatible union discriminators."""

    def field_title_should_be_set(self, schema: object) -> bool:
        return False

    def tagged_union_schema(self, schema: core_schema.TaggedUnionSchema) -> JsonSchemaValue:
        result = super().tagged_union_schema(schema)
        if "discriminator" in result:
            del result["discriminator"]["mapping"]
            result["type"] = "object"
        return result


@cache
def form_spec_schema() -> dict[str, Any]:
    """Derive the wire contract for Python and the standalone browser validator."""
    roots, definitions = TypeAdapter.json_schemas(
        [("field", "validation", TypeAdapter(Field)), ("annotations", "validation", TypeAdapter(Annotations))],
        schema_generator=FormSpecJsonSchema,
    )
    schemas = definitions["$defs"]
    field = schemas["Field"]
    annotations = schemas["Annotations"]["properties"]
    for name in annotations:
        field["properties"][name] = {"$ref": f"#/$defs/Annotations/properties/{name}"}
    return {
        "$schema": FormSpecJsonSchema.schema_dialect,
        "title": "FormSpecDocument",
        "type": "object",
        "allOf": [roots["field", "validation"]],
        "properties": {"type": {"const": "object"}},
        **definitions,
    }


if __name__ == "__main__":
    print(json.dumps(form_spec_schema(), allow_nan=False))
