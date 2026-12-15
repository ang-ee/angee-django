"""Translate typed declaration validation into Django's field error contract."""

import copy
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from typing import Annotated, Any, TypeGuard, get_args

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import RegexValidator
from django.db import models
from jsonschema import Draft202012Validator, FormatChecker, SchemaError, validators
from jsonschema._utils import find_additional_properties
from pydantic import AfterValidator, BaseModel, InstanceOf, TypeAdapter, ValidationInfo
from pydantic import ValidationError as PydanticValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012, UnknownDialect

from angee.base.serialization import canonical_json, json_bound_violation

HEX_COLOR_VALIDATOR = RegexValidator(r"^#[0-9a-fA-F]{6}$", "Enter a colour as #rrggbb.")
"""The one colour form a colour column stores and the colour chooser writes."""


def is_saved_row(row: object) -> TypeGuard[models.Model]:
    """Whether Django marks this row persisted, with an identity still attached."""

    return isinstance(row, models.Model) and not row._state.adding and row.pk is not None


def _saved_row(row: models.Model, info: ValidationInfo) -> models.Model:
    """Require the identity of a row named by a typed field."""

    if not is_saved_row(row):
        raise ValueError(f"{info.field_name or 'Value'} must name a saved row.")
    return row


SavedRow = Annotated[InstanceOf[models.Model], AfterValidator(_saved_row)]
"""A persisted Django row; validation errors name the containing field."""


@cache
def get_type_adapter(type_: Any) -> TypeAdapter[Any]:
    """Reuse native parsing, schema and serialization for each declared type."""

    return TypeAdapter(Any if type_ is None else type_)


def validate_value(type_: Any, value: Any, *, field: str, context: dict[str, Any] | None = None) -> Any:
    """Validate a typed value with error paths rooted at the owning field.

    ``context`` reaches Pydantic validators as ``ValidationInfo.context``.
    """

    try:
        return get_type_adapter(type_).validate_python(value, context=context)
    except PydanticValidationError as error:
        messages: dict[str, list[str]] = {}
        for issue in error.errors(include_url=False, include_context=False, include_input=False):
            location = ".".join(str(part) for part in issue["loc"])
            path = f"{field}.{location}" if location else field
            messages.setdefault(path, []).append(str(issue["msg"]))
        raise ValidationError(messages) from None


def _pydantic_models_in(annotation: Any) -> tuple[type[BaseModel], ...]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return (annotation,)
    return tuple(model for argument in get_args(annotation) for model in _pydantic_models_in(argument))


def validate_config_aliases(
    model: type[BaseModel], *, owner: str, path: str = "config", seen: frozenset[type[BaseModel]] = frozenset()
) -> None:
    """Keep one unambiguous input/output identity for every declared config field."""

    if model in seen:
        return
    wire_names = [field.alias or name for name, field in model.model_fields.items()]
    duplicates = sorted({name for name in wire_names if wire_names.count(name) > 1})
    if duplicates:
        raise ImproperlyConfigured(
            f"{owner}.config_model field {path!r} has colliding wire names: {', '.join(duplicates)}."
        )
    for name, field in model.model_fields.items():
        field_path = f"{path}.{name}"
        alias = field.alias
        if (alias is None and (field.validation_alias is not None or field.serialization_alias is not None)) or (
            alias is not None
            and (not isinstance(alias, str) or field.validation_alias != alias or field.serialization_alias != alias)
        ):
            raise ImproperlyConfigured(
                f"{owner}.config_model field {field_path!r} must use one string alias for validation and serialization."
            )
        for nested in _pydantic_models_in(field.annotation):
            validate_config_aliases(nested, owner=owner, path=field_path, seen=seen | {model})


SCHEMA_ANNOTATIONS = frozenset({"title", "description", "default", "examples"})

class LocalSchemaReferences:
    """Resolve root pointers and anchors; remote and nested resource scopes are unsupported."""

    def __init__(self, root: Any) -> None:
        self.root = root
        self.resolver = Registry().resolver_with_root(DRAFT202012.create_resource(root))

    def resolve(self, reference: Any) -> Any:
        """Return a root-local target, or None for unresolved/unsupported pointers.

        Native pointer traversal can raise ValueError for a nonnumeric array
        index and TypeError for traversal into a scalar, besides Unresolvable.
        These are malformed declarations, not value-validation failures.
        """
        if isinstance(reference, str) and reference.startswith("#"):
            try:
                resolved = self.resolver.lookup(reference)
                if resolved.resolver.lookup("#").contents is self.root:
                    return resolved.contents
            except (Unresolvable, ValueError, TypeError):
                pass
        return None


def schema_nodes(schema: Any) -> Iterator[dict[str, Any]]:
    """Visit native schema locations, leaving literal and extension data intact."""
    if isinstance(schema, dict):
        yield schema
        children = DRAFT202012.create_resource(schema).subresources()
        for resource in sorted(children, key=lambda child: canonical_json(child.contents)):
            yield from schema_nodes(resource.contents)


def schema_intersection(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine compatible keys, retaining conflicting assertions through allOf."""
    combined: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            if key in combined and key in SCHEMA_ANNOTATIONS:
                continue
            if key in combined and canonical_json(combined[key]) != canonical_json(value):
                if key == "properties" and schemas_match(
                    {"properties": combined[key]}, {"properties": value},
                ):
                    continue
                return {"allOf": parts}
            combined[key] = value
    return combined


def schemas_match(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """Prove structural equality, ignoring presentation/default annotations.

    Native schema locations distinguish annotations from literal object keys.
    Assertion siblings of references remain constraints. Dynamic scope and
    references into literal data are not proven by this bounded algebra, even
    when two declarations look alike.
    """
    def normalize(root: dict[str, Any]) -> Any:
        nodes = list(schema_nodes(root))
        if any("$dynamicRef" in node or "$dynamicAnchor" in node for node in nodes):
            return None
        identities = {id(node) for node in nodes}
        references = LocalSchemaReferences(root)
        if any(
            "$ref" in node and isinstance(resolved := references.resolve(node["$ref"]), dict)
            and id(resolved) not in identities
            for node in nodes
        ):
            return None

        def visit(value: Any, active: frozenset[str]) -> Any:
            if isinstance(value, list):
                return [visit(item, active) for item in value]
            if not isinstance(value, dict):
                return value
            is_schema = id(value) in identities
            result = {
                key: visit(item, active)
                for key, item in value.items()
                if not is_schema or key not in SCHEMA_ANNOTATIONS | {"$defs", "$ref"}
            }
            if is_schema and "$ref" in value:
                reference = value["$ref"]
                resolved = references.resolve(reference)
                if resolved is None:
                    raise ValidationError(f"Unresolved or non-local JSON Schema reference {reference!r}.")
                target = {"$ref": reference} if reference in active else visit(resolved, active | {reference})
                return {"allOf": [target, result]} if result else target
            return result

        return visit(root, frozenset())

    left, right = normalize(source), normalize(target)
    return left is not None and right is not None and canonical_json(left) == canonical_json(right)

def check_schema(schema: dict[str, Any] | bool) -> None:
    """Check a declaration and every local reference, including unused definitions.

    Root pointers and anchors are supported. Remote references, nested resource
    scopes and other schema dialects are rejected before validating any value.
    Native dynamic references are checked too; structural helpers remain more
    conservative than the validator.
    """
    try:
        Draft202012Validator.check_schema(schema)
        references = LocalSchemaReferences(schema)
        pending = list(schema_nodes(schema))
        visited: set[int] = set()
        for node in pending:
            if id(node) in visited:
                continue
            visited.add(id(node))
            if "$schema" in node and node["$schema"].rstrip("#") != Draft202012Validator.META_SCHEMA["$id"]:
                raise ValidationError("JSON Schema declarations require Draft 2020-12.")
            if node is not schema and "$id" in node:
                raise ValidationError("JSON Schema declarations do not support nested resource scopes.")
            for keyword in ("$ref", "$dynamicRef"):
                if keyword in node:
                    target = references.resolve(node[keyword])
                    if target is None:
                        raise ValidationError(f"Unresolved or non-local JSON Schema reference {node[keyword]!r}.")
                    Draft202012Validator.check_schema(target)
                    pending.extend(schema_nodes(target))
    except SchemaError as error:
        raise ValidationError(f"Invalid JSON Schema: {error.message}") from error
    except UnknownDialect as error:
        raise ValidationError(f"Unsupported JSON Schema dialect {error.uri!r}.") from error


def validator(schema: dict[str, Any] | bool) -> Draft202012Validator:
    """Construct a checked, format-asserting native validator without retrieval."""
    check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker(), registry=Registry())


def validate(schema: dict[str, Any] | bool | Draft202012Validator, value: Any) -> None:
    """Raise one Django validation error containing the native ordered messages.

    A value past a JSON bound (``json_bound_violation``) is refused before the
    validator walks it, as ``validation_issues`` refuses it.
    """
    violation = json_bound_violation(value)
    if violation:
        raise ValidationError([f"The value {violation}."])
    checked = schema if isinstance(schema, Draft202012Validator) else validator(schema)
    errors = [f"{error.json_path}: {error.message}" for error in checked.iter_errors(value)]
    if errors:
        raise ValidationError(errors)


def validation_issues(
    schema: dict[str, Any], value: Any, *, defaults: bool = False,
    keywords: Mapping[str, Callable[..., Any]] | None = None,
) -> dict[str, list[str]]:
    """Return Django field errors through native keyword hooks and format checks.

    With defaults enabled, missing object properties receive copied defaults
    before assertions at every node, independent of serialized keyword order.
    The supplied value is mutated; callers retaining raw input must copy it.
    A value past a JSON bound (``json_bound_violation``) is refused before any
    validator walks it.
    """
    violation = json_bound_violation(value)
    if violation:
        return {"__all__": [f"The value {violation}."]}
    try:
        canonical_json(value)
    except (ValueError, TypeError):
        return {"__all__": ["Values must contain finite JSON values."]}
    checked = validator(schema)

    def properties(native: Any, fields: dict[str, Any], instance: Any, parent: Any) -> Any:
        if defaults and isinstance(instance, dict):
            for name, field in fields.items():
                if name not in instance and isinstance(field, dict) and "default" in field:
                    instance[name] = copy.deepcopy(field["default"])
        yield from Draft202012Validator.VALIDATORS["properties"](native, fields, instance, parent)

    native_class = validators.create(
        meta_schema=checked.META_SCHEMA,
        validators={**checked.VALIDATORS, **(keywords or {}), "properties": properties},
        type_checker=checked.TYPE_CHECKER, format_checker=checked.FORMAT_CHECKER, id_of=checked.ID_OF,
        applicable_validators=lambda node: sorted(node.items(), key=lambda item: (item[0] != "properties", item[0])),
    )
    issues: dict[str, list[str]] = {}
    for error in native_class(schema, format_checker=checked.format_checker, registry=Registry()).iter_errors(value):
        path = list(error.absolute_path)
        fields = [path]
        if error.validator == "required":
            fields = [path + [name] for name in error.validator_value if name not in error.instance]
        elif error.validator == "additionalProperties" and isinstance(error.instance, dict):
            fields = [path + [name] for name in find_additional_properties(error.instance, error.schema)]
        for parts in fields:
            issues.setdefault(".".join(map(str, parts)) or "__all__", []).append(error.message)
    return issues


def materialize_schema(
    schema: dict[str, Any], *, annotations: frozenset[str] = SCHEMA_ANNOTATIONS,
) -> dict[str, Any]:
    """Copy a finite schema with local references inlined and unused definitions removed.

    Assertions beside a reference remain constraints; local annotations take
    precedence for presentation. Recursive references cannot be materialized.
    Literal JSON values and extension metadata remain untouched.
    """
    check_schema(schema)
    if any("$dynamicRef" in node or "$dynamicAnchor" in node for node in schema_nodes(schema)):
        raise ValidationError("Materialized schemas do not support dynamic scope.")
    references = LocalSchemaReferences(schema)

    def expand(current: Any, active: frozenset[str]) -> Any:
        if not isinstance(current, dict):
            return current
        result = copy.deepcopy(current)
        if "$ref" in result:
            reference = result.pop("$ref")
            if reference in active:
                raise ValidationError("Materialized schemas require finite local references.")
            target = expand(references.resolve(reference), active | {reference})
            if target is False:
                return False
            metadata = {key: result.pop(key) for key in list(result) if key in annotations}
            result = schema_intersection([target, result]) if isinstance(target, dict) else result
            result.update(metadata)
        result.pop("$defs", None)
        for child in DRAFT202012.create_resource(result).subresources():
            if isinstance(child.contents, dict):
                expanded = expand(child.contents, active)
                child.contents.clear()
                child.contents.update(expanded if isinstance(expanded, dict) else {"not": {}})
        return result

    materialized = expand(schema, frozenset())
    return materialized if isinstance(materialized, dict) else {"not": {}}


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
