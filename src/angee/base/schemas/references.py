"""Root-local native JSON Schema references and bounded structural equality."""
from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from django.core.exceptions import ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from angee.base.serialization import canonical_json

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


_STRUCTURE = frozenset({"$defs", "$schema", "$id", "$comment"})
_LOWER_BOUNDS = frozenset({"minLength", "minItems", "minProperties", "minimum", "exclusiveMinimum"})
_UPPER_BOUNDS = frozenset({"maxLength", "maxItems", "maxProperties", "maximum", "exclusiveMaximum"})
_SHAPE = frozenset({
    "type", "properties", "patternProperties", "required", "additionalProperties", "items", "prefixItems", "anyOf",
})


def schema_assignable(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """Prove that every value valid under ``source`` is valid under ``target``.

    Binding checks use this "fits into" relation; merge, union and composition
    keep ``schemas_match`` equality. The proof is bounded and conservative: an
    unconstrained target accepts anything; types must narrow (``integer`` fits
    ``number``); a source bound must be at least as tight as the target's;
    objects need every required target field, compatible shared fields, and a
    closed source when the target is closed; arrays compare each position, its
    ``prefixItems`` entry or else ``items``; an ``anyOf`` target needs one
    fitting branch and an ``anyOf`` source needs every branch to fit. A property
    the source does not list meets its matching ``patternProperties`` (``re.search``,
    as the validator matches them), else its ``additionalProperties``; a target
    pattern needs every source value it can name to fit. Any other target keyword
    must be equal in source, otherwise the relation is not proven.
    """
    if schemas_match(source, target):
        return True
    references = (LocalSchemaReferences(source), LocalSchemaReferences(target))

    def resolve(node: Any, side: int, depth: int) -> dict[str, Any] | None:
        while isinstance(node, dict) and "$ref" in node and depth < 32:
            siblings = {key for key in node if key not in SCHEMA_ANNOTATIONS | _STRUCTURE | {"$ref"}}
            if siblings:
                return None
            node = references[side].resolve(node["$ref"])
            depth += 1
        return node if isinstance(node, dict) else None

    def assertions(node: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in node.items() if key not in SCHEMA_ANNOTATIONS | _STRUCTURE}

    def types(node: dict[str, Any]) -> set[str] | None:
        value = node.get("type")
        return None if value is None else {value} if isinstance(value, str) else set(value)

    def fits(source_node: Any, target_node: Any, depth: int) -> bool:
        if depth > 32:
            return False
        source_node, target_node = resolve(source_node, 0, depth), resolve(target_node, 1, depth)
        if source_node is None or target_node is None:
            return False
        wanted, given = assertions(target_node), assertions(source_node)
        if not wanted:
            return True
        if set(wanted) == {"anyOf"}:
            return any(fits(source_node, branch, depth + 1) for branch in wanted["anyOf"])
        if set(given) == {"anyOf"}:
            return all(fits(branch, target_node, depth + 1) for branch in given["anyOf"])
        target_types, source_types = types(wanted), types(given)
        if target_types is not None:
            if source_types is None:
                return False
            widened = target_types | ({"integer"} if "number" in target_types else set())
            if not source_types <= widened:
                return False
        for key, value in wanted.items():
            if key in _SHAPE:
                continue
            if key in _LOWER_BOUNDS:
                if not isinstance(given.get(key), int | float) or given[key] < value:
                    return False
            elif key in _UPPER_BOUNDS:
                if not isinstance(given.get(key), int | float) or given[key] > value:
                    return False
            elif key == "enum":
                choices = given.get("enum", [given["const"]] if "const" in given else None)
                if choices is None or any(choice not in value for choice in choices):
                    return False
            elif canonical_json(given.get(key)) != canonical_json(value):
                return False
        if "anyOf" in wanted:
            return False
        return fits_object(given, wanted, depth) and fits_array(given, wanted, depth)

    def fits_object(given: dict[str, Any], wanted: dict[str, Any], depth: int) -> bool:
        source_properties = given.get("properties", {})
        source_patterns, target_patterns = given.get("patternProperties", {}), wanted.get("patternProperties", {})
        if not all(map(_compiles, [*source_patterns, *target_patterns])):
            return False
        extra = given.get("additionalProperties", True)
        # What a value under a property the source does not list meets: no value (None) when it cannot appear.
        unlisted = None if extra is False else {} if extra is True else extra

        def unlisted_meets(name: str) -> list[Any]:
            matched = [schema for pattern, schema in source_patterns.items() if re.search(pattern, name)]
            return matched or ([] if unlisted is None else [unlisted])

        if not set(wanted.get("required", [])) <= set(given.get("required", [])):
            return False
        for name, target_field in wanted.get("properties", {}).items():
            if name in source_properties:
                if not fits(source_properties[name], target_field, depth + 1):
                    return False
            elif not all(fits(schema, target_field, depth + 1) for schema in unlisted_meets(name)):
                return False
        for pattern, target_field in target_patterns.items():
            named = [field for name, field in source_properties.items() if re.search(pattern, name)]
            others = [*source_patterns.values(), *([] if unlisted is None else [unlisted])]
            if not all(fits(schema, target_field, depth + 1) for schema in [*named, *others]):
                return False
        closed = wanted.get("additionalProperties")
        if closed is False and (
            unlisted is not None
            or not set(source_patterns) <= set(target_patterns)
            or any(
                name not in wanted.get("properties", {})
                and not any(re.search(pattern, name) for pattern in target_patterns)
                for name in source_properties
            )
        ):
            return False
        return not (isinstance(closed, dict) and assertions(closed))

    def fits_array(given: dict[str, Any], wanted: dict[str, Any], depth: int) -> bool:
        if "items" not in wanted and "prefixItems" not in wanted:
            return True
        width = max(len(given.get("prefixItems", [])), len(wanted.get("prefixItems", [])))
        for index in range(width + 1):
            source_item, target_item = _position(given, index), _position(wanted, index)
            if source_item is False:
                return True
            if target_item is False or not fits(source_item, target_item, depth + 1):
                return False
        return True

    return fits(source, target, 0)


def _position(node: dict[str, Any], index: int) -> Any:
    """The schema an array element at ``index`` meets: its ``prefixItems`` entry, else ``items``.

    ``True`` (and an absent keyword) admits any value; ``False`` admits no element there or after.
    """
    prefix = node.get("prefixItems", [])
    schema = prefix[index] if index < len(prefix) else node.get("items", True)
    return {} if schema is True else schema


def _compiles(pattern: Any) -> bool:
    try:
        re.compile(pattern)
    except (re.error, TypeError):
        return False
    return True
