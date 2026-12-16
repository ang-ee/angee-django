"""Draft 2020-12 validation, Django field errors and root-local references."""

import copy
from collections.abc import Iterator
from typing import Any

from django.core.exceptions import ValidationError
from jsonschema import Draft202012Validator, FormatChecker, SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012, UnknownDialect

from angee.base.serialization import canonical_json, json_bound_violation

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
        checked = set(map(id, pending))
        for node in pending:
            if "$schema" in node and node["$schema"].rstrip("#") != Draft202012Validator.META_SCHEMA["$id"]:
                raise ValidationError("JSON Schema declarations require Draft 2020-12.")
            if node is not schema and "$id" in node:
                raise ValidationError("JSON Schema declarations do not support nested resource scopes.")
            for keyword in ("$ref", "$dynamicRef"):
                if keyword in node:
                    target = references.resolve(node[keyword])
                    if target is None:
                        raise ValidationError(f"Unresolved or non-local JSON Schema reference {node[keyword]!r}.")
                    # Native validation covers every subschema, but a pointer can also target literal data.
                    if id(target) not in checked:
                        Draft202012Validator.check_schema(target)
                        extra = list(schema_nodes(target))
                        checked.update(map(id, extra))
                        pending.extend(extra)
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


def validation_issues(schema: dict[str, Any], value: Any) -> dict[str, list[str]]:
    """Report native errors by field path without modifying the submitted value."""
    violation = json_bound_violation(value)
    if violation:
        return {"__all__": [f"The value {violation}."]}
    try:
        canonical_json(value)
    except (ValueError, TypeError):
        return {"__all__": ["Values must contain finite JSON values."]}
    checked = validator(schema)
    issues: dict[str, list[str]] = {}
    for error in checked.iter_errors(value):
        path = list(error.absolute_path)
        fields = [path]
        if error.validator == "required":
            fields = [path + [name] for name in error.validator_value if name not in error.instance]
        elif error.validator == "additionalProperties" and isinstance(error.instance, dict):
            # The native error groups all extra keys. Ask the same keyword which ones failed.
            additional = checked.VALIDATORS["additionalProperties"]
            fields = [
                path + [name] for name, item in error.instance.items()
                if any(additional(checked, False, {name: item}, error.schema))
            ]
        for parts in fields:
            issues.setdefault(".".join(map(str, parts)) or "__all__", []).append(error.message)
    return issues


def inline_reference(target: dict[str, Any], siblings: dict[str, Any]) -> dict[str, Any]:
    """Retain the target's keyword scope and expose its evaluated properties to siblings."""
    if not siblings:
        return target
    return {**siblings, "allOf": [target, *siblings.get("allOf", ())]}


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
        result.pop("$defs", None)
        for child in DRAFT202012.create_resource(result).subresources():
            if isinstance(child.contents, dict):
                expanded = expand(child.contents, active)
                child.contents.clear()
                child.contents.update(expanded if isinstance(expanded, dict) else {"not": {}})
        if "$ref" in result:
            reference = result.pop("$ref")
            if reference in active:
                raise ValidationError("Materialized schemas require finite local references.")
            target = expand(references.resolve(reference), active | {reference})
            if target is False:
                return False
            metadata = {key: result.pop(key) for key in list(result) if key in annotations}
            result = inline_reference(target, result) if isinstance(target, dict) else result
            result.update(metadata)
        return result

    materialized = expand(schema, frozenset())
    return materialized if isinstance(materialized, dict) else {"not": {}}
