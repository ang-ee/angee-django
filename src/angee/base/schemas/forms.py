"""Project form metadata and locate relation values in native schemas."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from copy import deepcopy
from functools import cache
from importlib.resources import files
from typing import Any, NoReturn

from django.core.exceptions import ImproperlyConfigured, ValidationError
from jsonschema import Draft202012Validator
from referencing.jsonschema import DRAFT202012

from angee.base.schemas.references import SCHEMA_ANNOTATIONS, LocalSchemaReferences, schema_intersection, schema_nodes
from angee.base.serialization import canonical_json
from angee.base.validators import check_schema, validate, validation_issues, validator

RAW_JSON_WIDGETS = frozenset({"json", "jsonSchemaFields"})
_METADATA = {
    "title": "label",
    "description": "description",
    "default": "defaultValue",
    "widget": "widget",
    "relation": "relation",
    "widgetOptions": "widgetOptions",
    "showWhen": "showWhen",
}
_ASSERTIONS = {
    "string": ("minLength", "maxLength"),
    "integer": ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"),
    "number": ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"),
    "boolean": (),
}


@cache
def form_spec_schema() -> dict[str, Any]:
    """Load the canonical form contract shared by Python and the browser."""
    contract = files(__package__).joinpath("form_spec.schema.json")
    return json.loads(contract.read_text(encoding="utf-8"))


@cache
def _form_validator(definition: str = "") -> Draft202012Validator:
    schema = form_spec_schema()
    if definition:
        schema = {"$defs": schema["$defs"], "$ref": f"#/$defs/{definition}"}
    return validator(schema)


def validate_form_spec(value: Any) -> None:
    """Validate a complete FormSpec against its authored contract."""
    try:
        canonical_json(value)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValidationError("FormSpec must contain finite JSON values.") from error
    validate(_form_validator(), value)


def _nullable_branch(schema: dict[str, Any]) -> dict[str, Any] | None:
    branches = schema.get("anyOf")
    if isinstance(branches, list) and len(branches) == 2 and all(isinstance(part, dict) for part in branches):
        substantive = [part for part in branches if part != {"type": "null"}]
        if len(substantive) == 1:
            return substantive[0]
    return None


def check_form_annotations(schema: dict[str, Any]) -> None:
    """Check authored presentation metadata and typed relation positions."""
    validate(_form_validator("Annotations"), {key: value for key, value in schema.items() if key != "relation"})
    if "relation" in schema:
        if (_nullable_branch(schema) or schema).get("type") != "string":
            raise ValidationError("relation on a non-string field")
        widget = schema.get("widget", "many2one")
        if widget != "many2one" and "." not in widget:
            raise ValidationError("relation with a non-relation widget")
        issue = next(_form_validator("Relation").iter_errors(schema["relation"]), None)
        if issue is not None:
            location = ".".join(map(str, issue.absolute_path))
            where = f" at {location}" if location else ""
            raise ValidationError(f"invalid relation{where}: {issue.message}")
    if any(validation_issues(schema, option["value"]) for option in schema.get("options", ())):
        raise ValidationError("Field options require valid values and labels.")


class _UnsupportedSchema(ImproperlyConfigured):
    """The declared assertion has no structured form representation."""


def _present(node: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    for native, form in _METADATA.items():
        if native in schema and (native not in ("title", "description") or schema[native]):
            node[form] = deepcopy(schema[native])
    return node


class _FormProjector:
    def __init__(self, schema: dict[str, Any], owner: str, json_fields: bool) -> None:
        self.owner = owner
        self.json_fields = json_fields
        self.references = LocalSchemaReferences(schema)

    def project(self, node: Any, path: str = "config", active: frozenset[str] = frozenset()) -> dict[str, Any]:
        try:
            if isinstance(node, dict) and node.get("widget") in RAW_JSON_WIDGETS:
                return self._raw(node)
            return self._structured(node, path, active)
        except _UnsupportedSchema:
            if not self.json_fields or path == "config":
                raise
            return self._raw(node if isinstance(node, dict) else {})

    def _raw(self, schema: dict[str, Any]) -> dict[str, Any]:
        kind = schema.get("type")
        widget = schema.get("widget")
        field = _present({"type": kind if kind in ("object", "array") else "any"}, schema)
        field["widget"] = widget if widget in RAW_JSON_WIDGETS else "json"
        return field

    def _structured(self, schema: Any, path: str, active: frozenset[str]) -> dict[str, Any]:
        if not isinstance(schema, dict):
            self._unsupported(path, "non-object schema")
        if "$ref" in schema:
            self._allow(schema, path, "$ref")
            reference = schema["$ref"]
            target = self.references.resolve(reference)
            if target is None or reference in active:
                self._unsupported(path, f"reference {reference!r}")
            field = self.project(target, path, active | {reference})
            field.pop("label", None)
        elif "anyOf" in schema:
            self._allow(schema, path, "anyOf")
            concrete = _nullable_branch(schema)
            if concrete is None:
                self._unsupported(path, "union")
            field = self.project(concrete, path, active)
            field["nullable"] = True
        else:
            kind = schema.get("type")
            if kind == "object":
                field = self._object(schema, path, active)
            elif kind == "array":
                self._allow(schema, path, "type", "items", "minItems", "maxItems")
                if "items" not in schema:
                    self._unsupported(path, "array without items")
                field = {
                    "type": "array",
                    "widget": "list",
                    "items": self.project(schema["items"], f"{path}[]", active),
                    **{key: schema[key] for key in ("minItems", "maxItems") if key in schema},
                }
            elif isinstance(kind, str) and kind in _ASSERTIONS:
                field = self._scalar(schema, path, kind)
            else:
                self._unsupported(path, f"type {kind!r}")
        return _present(field, schema)

    def _object(self, schema: dict[str, Any], path: str, active: frozenset[str]) -> dict[str, Any]:
        self._allow(schema, path, "type", "properties", "required", "additionalProperties")
        extra = schema.get("additionalProperties")
        if extra is not None and not isinstance(extra, bool):
            self._unsupported(path, "mapping/additionalProperties")
        if extra is True and path != "config":
            self._unsupported(path, "free-form mapping")
        declared = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(declared, dict) or not isinstance(required, list) or not all(
            isinstance(name, str) for name in required
        ):
            self._unsupported(path, "object properties")
        fields = {}
        for name, child in declared.items():
            field = self.project(child, f"{path}.{name}", active)
            field.setdefault("label", name.replace("_", " ").title())
            field["presenceRequired" if name in required else "omittable"] = True
            fields[name] = field
        return {"type": "object", "widget": "object", "properties": fields, "required": list(required)}

    def _scalar(self, schema: dict[str, Any], path: str, kind: str) -> dict[str, Any]:
        constraints = _ASSERTIONS[kind]
        self._allow(schema, path, "type", "enum", "const", "format", *constraints)
        field = {"type": kind, **{key: schema[key] for key in constraints if key in schema}}
        if "format" in schema:
            name = schema["format"]
            if kind != "string" or name not in ("date", "date-time"):
                self._unsupported(path, f"format {name!r}")
            field.update(format=name, widget="date" if name == "date" else "datetime")

        for exclusive, inclusive, round_bound, combine in (
            ("exclusiveMinimum", "minimum", math.floor, max),
            ("exclusiveMaximum", "maximum", math.ceil, min),
        ):
            if exclusive in field:
                if kind != "integer":
                    self._unsupported(path, "exclusive numeric bound")
                bound = round_bound(field.pop(exclusive)) + (1 if inclusive == "minimum" else -1)
                field[inclusive] = combine(field.get(inclusive, bound), bound)

        choices = schema.get("enum")
        if "const" in schema:
            field["const"] = deepcopy(schema["const"])
            choices = [schema["const"]]
        if choices is not None:
            if not isinstance(choices, list) or not choices or not all(isinstance(item, str) for item in choices):
                self._unsupported(path, "non-string enum")
            field["enum"] = list(choices)
        return field

    def _allow(self, schema: dict[str, Any], path: str, *keys: str) -> None:
        if extra := sorted(set(schema).difference(_METADATA, keys)):
            self._unsupported(path, f"keywords {', '.join(extra)}")

    def _unsupported(self, path: str, detail: str) -> NoReturn:
        raise _UnsupportedSchema(f"{self.owner}.config_model field {path!r} uses unsupported schema: {detail}.")


def config_form_spec(schema: dict[str, Any], *, owner: str, json_fields: bool = False) -> dict[str, Any]:
    """Project a typed config into structured fields, leaving typed parsing with the config owner."""
    if not isinstance(schema.get("$defs", {}), dict):
        raise ImproperlyConfigured(f"{owner}.config_model field 'config' uses unsupported schema: $defs.")
    projector = _FormProjector(schema, owner, json_fields)
    for child in schema_nodes(schema):
        node = child
        if "relation" in child and "$ref" in child:
            resolved = projector.references.resolve(child["$ref"])
            if isinstance(resolved, dict):
                node = {**resolved, **child}
        try:
            check_form_annotations(node)
        except ValidationError as error:
            raise ImproperlyConfigured(f"{owner}: invalid form annotation: {error}") from error
    field = projector.project({key: value for key, value in schema.items() if key != "$defs"})
    if field.get("type") != "object":
        projector._unsupported("config", "root type")
    for metadata in ("label", "description", "defaultValue", "widget"):
        field.pop(metadata, None)
    validate_form_spec(field)
    return field


def materialize_schema(
    schema: dict[str, Any], *, annotations: frozenset[str] = SCHEMA_ANNOTATIONS,
) -> dict[str, Any]:
    """Inline finite local references, keeping assertion siblings and annotation precedence."""
    check_schema(schema)
    if any("$dynamicRef" in node or "$dynamicAnchor" in node for node in schema_nodes(schema)):
        raise ValidationError("Materialized schemas do not support dynamic scope.")
    references = LocalSchemaReferences(schema)

    def expand(node: Any, active: frozenset[str]) -> Any:
        if not isinstance(node, dict):
            return node
        siblings = {key: value for key, value in node.items() if key not in ("$ref", "$defs")}
        replacements = {
            id(child.contents): expand(child.contents, active)
            for child in DRAFT202012.create_resource(siblings).subresources()
            if isinstance(child.contents, dict)
        }
        result = deepcopy(siblings, replacements)
        if "$ref" not in node:
            return result
        reference = node["$ref"]
        if reference in active:
            raise ValidationError("Materialized schemas require finite local references.")
        target = expand(references.resolve(reference), active | {reference})
        if target is False:
            return False
        if isinstance(target, dict):
            metadata = {key: result.pop(key) for key in result.copy() if key in annotations}
            result = schema_intersection([target, result])
            result.update(metadata)
        return result

    expanded = expand(schema, frozenset())
    return expanded if isinstance(expanded, dict) else {"not": {}}


def relation_positions(
    schema: dict[str, Any], value: Any,
) -> Iterator[tuple[tuple[str | int, ...], dict[str, Any], str]]:
    """Yield the value paths, declarations and strings of applicable relation fields."""
    if not any(node.get("relation") for node in schema_nodes(schema)):
        return
    root = materialize_schema(schema, annotations=SCHEMA_ANNOTATIONS | {"relation"})
    branches: dict[int, Draft202012Validator] = {}

    def visit(
        node: Any, item: Any, path: tuple[str | int, ...],
    ) -> Iterator[tuple[tuple[str | int, ...], dict[str, Any], str]]:
        if not isinstance(node, dict) or item is None:
            return
        if isinstance(item, str) and (relation := node.get("relation")):
            yield path, relation, item
        if isinstance(item, dict):
            for name, child in node.get("properties", {}).items():
                if name in item:
                    yield from visit(child, item[name], (*path, name))
        if isinstance(item, list):
            prefix = node.get("prefixItems", ())
            for index, element in enumerate(item):
                child = prefix[index] if index < len(prefix) else node.get("items")
                yield from visit(child, element, (*path, index))
        for child in node.get("allOf", ()):
            yield from visit(child, item, path)
        for keyword in ("anyOf", "oneOf"):
            for child in node.get(keyword, ()):
                key = id(child)
                if key not in branches:
                    branches[key] = validator(child)
                if branches[key].is_valid(item):
                    yield from visit(child, item, path)

    yield from visit(root, value, ())
