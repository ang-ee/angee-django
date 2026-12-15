"""Django validation at typed and JSON declaration boundaries."""

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import deepcopy
from functools import cache
from typing import Annotated, Any, TypeGuard, get_args

from django.core.exceptions import NON_FIELD_ERRORS, ImproperlyConfigured, ValidationError
from django.core.validators import RegexValidator
from django.db import models
from jsonschema import Draft202012Validator, FormatChecker, SchemaError, validators
from jsonschema import ValidationError as SchemaValidationError
from jsonschema._utils import find_additional_properties
from pydantic import AfterValidator, BaseModel, InstanceOf, TypeAdapter, ValidationInfo
from pydantic import ValidationError as PydanticValidationError
from referencing import Registry
from referencing.jsonschema import UnknownDialect

from angee.base.schemas.references import LocalSchemaReferences, schema_nodes
from angee.base.serialization import canonical_json, json_bound_violation

HEX_COLOR_VALIDATOR = RegexValidator(r"^#[0-9a-fA-F]{6}$", "Enter a colour as #rrggbb.")


def is_saved_row(row: object) -> TypeGuard[models.Model]:
    """Return whether Django marks a model with an identity as persisted."""
    return isinstance(row, models.Model) and not row._state.adding and row.pk is not None


def _require_saved_row(row: models.Model, info: ValidationInfo) -> models.Model:
    if not is_saved_row(row):
        raise ValueError(f"{info.field_name or 'Value'} must name a saved row.")
    return row


SavedRow = Annotated[InstanceOf[models.Model], AfterValidator(_require_saved_row)]


@cache
def get_type_adapter(type_: Any) -> TypeAdapter[Any]:
    """Reuse Pydantic's parsing and serialization for a declared type."""
    return TypeAdapter(Any if type_ is None else type_)


def _field_path(parts: Iterable[object]) -> str:
    return ".".join(map(str, parts))


def validate_value(type_: Any, value: Any, *, field: str, context: dict[str, Any] | None = None) -> Any:
    """Parse a typed value and expose Pydantic errors at Django field paths."""
    try:
        return get_type_adapter(type_).validate_python(value, context=context)
    except PydanticValidationError as error:
        messages: dict[str, list[str]] = {}
        for issue in error.errors(include_url=False, include_context=False, include_input=False):
            path = _field_path((field, *issue["loc"]))
            messages.setdefault(path, []).append(str(issue["msg"]))
        raise ValidationError(messages) from None


def _nested_models(annotation: Any) -> Iterator[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
    else:
        for argument in get_args(annotation):
            yield from _nested_models(argument)


def validate_config_aliases(
    model: type[BaseModel], *, owner: str, path: str = "config", seen: frozenset[type[BaseModel]] = frozenset(),
) -> None:
    """Require each Pydantic config field to have one input and output name."""
    if model in seen:
        return
    fields = model.model_fields
    names = Counter(field.alias or name for name, field in fields.items())
    if duplicates := ", ".join(sorted(name for name, count in names.items() if count > 1)):
        raise ImproperlyConfigured(f"{owner}.config_model field {path!r} has colliding wire names: {duplicates}.")
    for name, field in fields.items():
        location = f"{path}.{name}"
        alias = field.alias
        if (alias is not None and not isinstance(alias, str)) or (
            alias != field.validation_alias or alias != field.serialization_alias
        ):
            raise ImproperlyConfigured(
                f"{owner}.config_model field {location!r} must use one string alias for validation and serialization."
            )
        for nested in _nested_models(field.annotation):
            validate_config_aliases(nested, owner=owner, path=location, seen=seen | {model})


def check_schema(schema: dict[str, Any] | bool) -> None:
    """Validate a Draft 2020-12 schema and each root-local reference."""
    if violation := json_bound_violation(schema):
        raise ValidationError(f"The JSON Schema {violation}.")
    try:
        Draft202012Validator.check_schema(schema)
        resolver = LocalSchemaReferences(schema)
        pending = list(schema_nodes(schema))
        visited: set[int] = set()
        for node in pending:
            if id(node) in visited:
                continue
            visited.add(id(node))
            if "$schema" in node and node["$schema"].rstrip("#") != Draft202012Validator.META_SCHEMA["$id"]:
                raise ValidationError("JSON Schema declarations require Draft 2020-12.")
            if "$id" in node and node is not schema:
                raise ValidationError("JSON Schema declarations do not support nested resource scopes.")
            for keyword in ("$ref", "$dynamicRef"):
                if keyword not in node:
                    continue
                reference = node[keyword]
                target = resolver.resolve(reference)
                if target is None:
                    raise ValidationError(f"Unresolved or non-local JSON Schema reference {reference!r}.")
                if id(target) not in visited:
                    Draft202012Validator.check_schema(target)
                    pending.extend(schema_nodes(target))
    except SchemaError as error:
        raise ValidationError(f"Invalid JSON Schema: {error.message}") from error
    except UnknownDialect as error:
        raise ValidationError(f"Unsupported JSON Schema dialect {error.uri!r}.") from error


def validator(schema: dict[str, Any] | bool) -> Draft202012Validator:
    """Build the native validator with format checking and no remote retrieval."""
    check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker(), registry=Registry())


def validate(schema: dict[str, Any] | bool | Draft202012Validator, value: Any) -> None:
    """Raise Django validation errors with the native validator's JSON paths."""
    if violation := json_bound_violation(value):
        raise ValidationError([f"The value {violation}."])
    native = schema if isinstance(schema, Draft202012Validator) else validator(schema)
    errors = [f"{issue.json_path}: {issue.message}" for issue in native.iter_errors(value)]
    if errors:
        raise ValidationError(errors)


def _issue_paths(error: SchemaValidationError) -> Iterator[tuple[str | int, ...]]:
    location = tuple(error.absolute_path)
    if error.validator == "required":
        for name in error.validator_value:
            if name not in error.instance:
                yield (*location, name)
    elif error.validator == "additionalProperties" and isinstance(error.instance, dict):
        for name in find_additional_properties(error.instance, error.schema):
            yield (*location, name)
    else:
        yield location


def validation_issues(
    schema: dict[str, Any], value: Any, *, defaults: bool = False,
    keywords: Mapping[str, Callable[..., Any]] | None = None,
) -> dict[str, list[str]]:
    """Collect native validation messages by field. Filling defaults mutates the supplied value."""
    if violation := json_bound_violation(value):
        return {NON_FIELD_ERRORS: [f"The value {violation}."]}
    try:
        canonical_json(value)
    except (TypeError, ValueError):
        return {NON_FIELD_ERRORS: ["Values must contain finite JSON values."]}

    native = validator(schema)

    def properties(
        engine: Any, fields: dict[str, Any], instance: Any, parent: Any,
    ) -> Iterator[SchemaValidationError]:
        if defaults and isinstance(instance, dict):
            for name, field in fields.items():
                if name not in instance and isinstance(field, dict) and "default" in field:
                    instance[name] = deepcopy(field["default"])
        yield from native.VALIDATORS["properties"](engine, fields, instance, parent)

    extended_type = validators.create(
        meta_schema=native.META_SCHEMA,
        validators={**native.VALIDATORS, **(keywords or {}), "properties": properties},
        type_checker=native.TYPE_CHECKER,
        format_checker=native.FORMAT_CHECKER,
        id_of=native.ID_OF,
        applicable_validators=lambda node: sorted(node.items(), key=lambda entry: (entry[0] != "properties", entry[0])),
    )
    extended = extended_type(schema, format_checker=native.format_checker, registry=Registry())
    issues: dict[str, list[str]] = {}
    for error in extended.iter_errors(value):
        for path in _issue_paths(error):
            issues.setdefault(_field_path(path) or NON_FIELD_ERRORS, []).append(error.message)
    return issues
