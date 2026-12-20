"""The shared FormSpec contract and projection from typed configuration."""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Iterator
from functools import cache
from typing import Annotated, Any, Literal, NoReturn, Required, TypedDict

from django.core.exceptions import ImproperlyConfigured, ValidationError
from jsonschema import Draft202012Validator
from pydantic import Field as SchemaField
from pydantic import TypeAdapter, with_config
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue
from pydantic_core import core_schema

from angee.base.json import canonical_json
from angee.base.json_schema import (
    SCHEMA_ANNOTATIONS,
    LocalSchemaReferences,
    materialize_schema,
    schema_nodes,
    validate,
    validation_issues,
    validator,
)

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


_SCHEMA_COMMON_KEYS = frozenset({"title", "description", "default", "widget", "relation", "widgetOptions", "showWhen"})


@cache
def _form_validator(definition: str = "") -> Draft202012Validator:
    schema = form_spec_schema()
    if definition:
        schema = {"$defs": schema["$defs"], "$ref": f"#/$defs/{definition}"}
    return validator(schema)


def validate_form_spec(value: Any) -> None:
    """Validate the complete emitted vocabulary through the canonical contract."""
    try:
        canonical_json(value)
    except (TypeError, ValueError) as error:
        raise ValidationError("FormSpec must contain finite JSON values.") from error
    validate(_form_validator(), value)


def _nullable_form_schema(schema: dict[str, Any]) -> dict[str, Any] | None:
    """The one concrete branch of the bounded nullable FormSpec union."""
    choices = schema.get("anyOf")
    if isinstance(choices, list) and len(choices) == 2 and all(isinstance(choice, dict) for choice in choices):
        concrete = [choice for choice in choices if choice != {"type": "null"}]
        if len(concrete) == 1:
            return concrete[0]
    return None


def check_form_annotations(schema: dict[str, Any]) -> None:
    """Validate schema annotations with their canonical FormSpec declarations."""
    validate(_form_validator("Annotations"), {key: value for key, value in schema.items() if key != "relation"})
    if "relation" in schema:
        if (_nullable_form_schema(schema) or schema).get("type") != "string":
            raise ValidationError("relation on a non-string field")
        widget = schema.get("widget", "many2one")
        if widget != "many2one" and "." not in widget:
            raise ValidationError("relation with a non-relation widget")
        error = next(_form_validator("Relation").iter_errors(schema["relation"]), None)
        if error is not None:
            location = ".".join(str(part) for part in error.absolute_path)
            raise ValidationError(f"invalid relation{f' at {location}' if location else ''}: {error.message}")
    if "options" in schema:
        if any(validation_issues(schema, option["value"]) for option in schema["options"]):
            raise ValidationError("Field options require valid values and labels.")


class _UnsupportedConfigSchema(ImproperlyConfigured):
    """The projector rejected a shape outside the bounded form vocabulary."""


class _ConfigFormSpecProjector:
    """Project bounded FormSpec shapes, resolving root-local refs through referencing."""

    def __init__(self, schema: dict[str, Any], *, owner: str, json_fields: bool = False) -> None:
        self.owner = owner
        self.json_fields = json_fields
        self.references = LocalSchemaReferences(schema)
        for node in schema_nodes(schema):
            if "relation" in node and "$ref" in node:
                target = self.references.resolve(node["$ref"])
                if isinstance(target, dict):
                    node = {**target, **node}
            try:
                check_form_annotations(node)
            except ValidationError as error:
                raise ImproperlyConfigured(f"{owner}: invalid form annotation: {error}") from error
        if not isinstance(schema.get("$defs", {}), dict):
            self._unsupported("config", "$defs")
        self.schema = {key: value for key, value in schema.items() if key != "$defs"}

    def form_spec(self) -> dict[str, Any]:
        projected = self._project(self.schema, path="config", refs=())
        if projected.get("type") != "object":
            self._unsupported("config", "root type")
        for key in ("label", "description", "defaultValue", "widget"):
            projected.pop(key, None)
        validate_form_spec(projected)
        return projected

    def _project(self, schema: Any, *, path: str, refs: tuple[str, ...]) -> dict[str, Any]:
        try:
            if isinstance(schema, dict) and schema.get("widget") in RAW_JSON_WIDGETS:
                return self._json_field(schema)
            return self._project_supported(schema, path=path, refs=refs)
        except _UnsupportedConfigSchema:
            if not self.json_fields or path == "config":
                raise
            return self._json_field(schema if isinstance(schema, dict) else {})

    def _json_field(self, schema: dict[str, Any]) -> dict[str, Any]:
        projected = {"type": schema.get("type") if schema.get("type") in {"object", "array"} else "any"}
        widget = schema.get("widget")
        return {**self._metadata(projected, schema), "widget": widget if widget in RAW_JSON_WIDGETS else "json"}

    def _project_supported(self, schema: Any, *, path: str, refs: tuple[str, ...]) -> dict[str, Any]:
        if not isinstance(schema, dict):
            self._unsupported(path, "non-object schema")
        if "$ref" in schema:
            self._reject_keywords(schema, _SCHEMA_COMMON_KEYS | {"$ref"}, path)
            reference = schema["$ref"]
            target = self.references.resolve(reference)
            if target is None:
                self._unsupported(path, f"reference {reference!r}")
            if reference in refs:
                self._unsupported(path, f"recursive reference {reference!r}")
            projected = self._project(target, path=path, refs=(*refs, reference))
            projected.pop("label", None)
            return self._metadata(projected, schema)

        if "anyOf" in schema:
            self._reject_keywords(schema, _SCHEMA_COMMON_KEYS | {"anyOf"}, path)
            concrete = _nullable_form_schema(schema)
            if concrete is None:
                self._unsupported(path, "union")
            projected = self._project(concrete, path=path, refs=refs)
            projected["nullable"] = True
            return self._metadata(projected, schema)

        schema_type = schema.get("type")
        if schema_type in {"string", "integer", "number", "boolean"}:
            # A tuple, not a set: the projection keeps the constraints in this order in every process.
            constraints: tuple[str, ...] = (
                ("minLength", "maxLength")
                if schema_type == "string"
                else ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
                if schema_type in {"integer", "number"}
                else ()
            )
            self._reject_keywords(
                schema,
                _SCHEMA_COMMON_KEYS | {"type", "enum", "const", "format"} | set(constraints),
                path,
            )
            scalar_projection: dict[str, Any] = {"type": schema_type}
            if "format" in schema:
                if schema_type != "string" or schema["format"] not in {"date", "date-time"}:
                    self._unsupported(path, f"format {schema['format']!r}")
                # The declared format is kept as the value's type; the widget presents it, this one or its author's.
                scalar_projection["format"] = schema["format"]
                scalar_projection["widget"] = "date" if schema["format"] == "date" else "datetime"
            for constraint in constraints:
                if constraint in schema:
                    scalar_projection[constraint] = schema[constraint]
            if schema_type == "integer":
                if "exclusiveMinimum" in scalar_projection:
                    exclusive_minimum = math.floor(scalar_projection.pop("exclusiveMinimum")) + 1
                    scalar_projection["minimum"] = max(
                        scalar_projection.get("minimum", exclusive_minimum), exclusive_minimum
                    )
                if "exclusiveMaximum" in scalar_projection:
                    exclusive_maximum = math.ceil(scalar_projection.pop("exclusiveMaximum")) - 1
                    scalar_projection["maximum"] = min(
                        scalar_projection.get("maximum", exclusive_maximum), exclusive_maximum
                    )
            elif "exclusiveMinimum" in scalar_projection or "exclusiveMaximum" in scalar_projection:
                self._unsupported(path, "exclusive numeric bound")
            enum = schema.get("enum")
            if "const" in schema:
                enum = [schema["const"]]
                scalar_projection["const"] = copy.deepcopy(schema["const"])
            if enum is not None:
                if not isinstance(enum, list) or not enum or not all(isinstance(value, str) for value in enum):
                    self._unsupported(path, "non-string enum")
                scalar_projection["enum"] = copy.deepcopy(enum)
            return self._metadata(scalar_projection, schema)

        if schema_type == "object":
            self._reject_keywords(
                schema,
                _SCHEMA_COMMON_KEYS | {"type", "properties", "required", "additionalProperties"},
                path,
            )
            if schema.get("additionalProperties", False) not in (False, True, None):
                self._unsupported(path, "mapping/additionalProperties")
            properties = schema.get("properties", {})
            required = schema.get("required", [])
            if (
                not isinstance(properties, dict)
                or not isinstance(required, list)
                or not all(isinstance(name, str) for name in required)
            ):
                self._unsupported(path, "object properties")
            if schema.get("additionalProperties") is True and path != "config":
                self._unsupported(path, "free-form mapping")
            projected_properties = {}
            for name, field in properties.items():
                projected = self._project(field, path=f"{path}.{name}", refs=refs)
                projected.setdefault("label", name.replace("_", " ").title())
                if name not in required:
                    projected["omittable"] = True
                else:
                    projected["presenceRequired"] = True
                projected_properties[name] = projected
            return self._metadata(
                {
                    "type": "object",
                    "widget": "object",
                    "properties": projected_properties,
                    "required": list(required),
                },
                schema,
            )

        if schema_type == "array":
            self._reject_keywords(schema, _SCHEMA_COMMON_KEYS | {"type", "items", "minItems", "maxItems"}, path)
            if "items" not in schema:
                self._unsupported(path, "array without items")
            return self._metadata(
                {
                    "type": "array",
                    "widget": "list",
                    "items": self._project(schema["items"], path=f"{path}[]", refs=refs),
                    **({"minItems": schema["minItems"]} if "minItems" in schema else {}),
                    **({"maxItems": schema["maxItems"]} if "maxItems" in schema else {}),
                },
                schema,
            )

        self._unsupported(path, f"type {schema_type!r}")

    def _metadata(self, projected: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
        result = dict(projected)
        if title := schema.get("title"):
            result["label"] = title
        if description := schema.get("description"):
            result["description"] = description
        if "default" in schema:
            result["defaultValue"] = copy.deepcopy(schema["default"])
        if "widget" in schema:
            result["widget"] = schema["widget"]
        if "relation" in schema:
            result["relation"] = copy.deepcopy(schema["relation"])
        if "widgetOptions" in schema:
            result["widgetOptions"] = copy.deepcopy(schema["widgetOptions"])
        if "showWhen" in schema:
            result["showWhen"] = copy.deepcopy(schema["showWhen"])
        return result

    def _reject_keywords(self, schema: dict[str, Any], allowed: set[str] | frozenset[str], path: str) -> None:
        unsupported = sorted(set(schema) - set(allowed))
        if unsupported:
            self._unsupported(path, f"keywords {', '.join(unsupported)}")

    def _unsupported(self, path: str, detail: str) -> NoReturn:
        raise _UnsupportedConfigSchema(f"{self.owner}.config_model field {path!r} uses unsupported schema: {detail}.")


RAW_JSON_WIDGETS = frozenset({"json", "jsonSchemaFields"})
"""Authored widgets whose member carries raw JSON: ``jsonSchemaFields`` edits an object JSON schema as a field list."""


def config_form_spec(schema: dict[str, Any], *, owner: str, json_fields: bool = False) -> dict[str, Any]:
    """Project a Pydantic model through the shared bounded FormSpec owner.

    Declared properties become structured fields. Extra root properties are not
    projected; callers that allow them must retain their existing raw JSON owner.
    A ``date`` or ``date-time`` string keeps its ``format`` beside the control that
    presents it: the date control the projection selects, or the widget its author
    declared (an authored ``json`` widget renders the member as raw JSON, with no
    ``format``). The ``format`` states the value's declared type. Nothing asserts
    it on this projection, which no validator is handed: typed parsing validates
    the value, and may accept what the format's own grammar refuses (a date and
    time with no offset); a validator handed the projection as a schema would
    assert it. Any other format is unsupported, and ``json_fields`` renders every
    shape the projection does not support below the root through the existing
    JSON widget, with no ``format``. Typed parsing remains the validation owner;
    bounded objects still expose structured fields.
    """

    return _ConfigFormSpecProjector(schema, owner=owner, json_fields=json_fields).form_spec()


if __name__ == "__main__":
    print(json.dumps(form_spec_schema(), allow_nan=False))
