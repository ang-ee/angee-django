"""Root-local lookup and conservative structural proofs for JSON Schema."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from django.core.exceptions import ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from angee.base.serialization import canonical_json, json_equal

SCHEMA_ANNOTATIONS = frozenset({"title", "description", "default", "examples"})
_SCOPE = frozenset({"$defs", "$schema", "$id", "$comment"})
_MINIMUMS = frozenset({"minLength", "minItems", "minProperties", "minimum", "exclusiveMinimum"})
_MAXIMUMS = frozenset({"maxLength", "maxItems", "maxProperties", "maximum", "exclusiveMaximum"})
_SHAPES = frozenset({
    "type", "anyOf", "properties", "patternProperties", "required", "additionalProperties", "items", "prefixItems",
})
_MAX_PROOF_DEPTH = 32


class LocalSchemaReferences:
    """Resolve pointers and anchors in one native Draft 2020-12 resource."""

    def __init__(self, root: Any) -> None:
        self.root = root
        self.resolver = Registry().resolver_with_root(DRAFT202012.create_resource(root))

    def resolve(self, reference: Any) -> Any:
        """Return a root-local schema target, with None for unavailable references."""
        if not isinstance(reference, str) or not reference.startswith("#"):
            return None
        try:
            resolved = self.resolver.lookup(reference)
            if resolved.resolver.lookup("#").contents is self.root:
                return resolved.contents
        except (Unresolvable, TypeError, ValueError):
            pass
        return None


def schema_nodes(schema: Any) -> Iterator[dict[str, Any]]:
    """Walk the draft's schema positions without treating literal objects as schemas."""
    if not isinstance(schema, dict):
        return
    yield schema
    children = DRAFT202012.create_resource(schema).subresources()
    for child in sorted(children, key=lambda resource: canonical_json(resource.contents)):
        yield from schema_nodes(child.contents)


def schema_intersection(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge compatible assertions, keeping allOf when a keyword needs both forms."""
    merged: dict[str, Any] = {}
    for part in parts:
        for name, value in part.items():
            if name not in merged:
                merged[name] = value
            elif name in SCHEMA_ANNOTATIONS or canonical_json(merged[name]) == canonical_json(value):
                continue
            elif name != "properties" or not schemas_match({name: merged[name]}, {name: value}):
                return {"allOf": parts}
    return merged


def _assertion_form(root: dict[str, Any]) -> Any:
    nodes = list(schema_nodes(root))
    if any("$dynamicRef" in node or "$dynamicAnchor" in node for node in nodes):
        return None

    identities = {id(node) for node in nodes}
    resolver = LocalSchemaReferences(root)
    targets = {}
    for node in nodes:
        if "$ref" not in node:
            continue
        reference = node["$ref"]
        target = resolver.resolve(reference)
        if isinstance(target, dict) and id(target) not in identities:
            return None
        targets[reference] = target

    def visit(value: Any, active: frozenset[str]) -> Any:
        if isinstance(value, list):
            return [visit(item, active) for item in value]
        if not isinstance(value, dict):
            return value
        is_schema = id(value) in identities
        siblings = {
            key: visit(item, active)
            for key, item in value.items()
            if not is_schema or key not in SCHEMA_ANNOTATIONS | {"$defs", "$ref"}
        }
        if not is_schema or "$ref" not in value:
            return siblings
        reference = value["$ref"]
        target = targets[reference]
        if target is None:
            raise ValidationError(f"Unresolved or non-local JSON Schema reference {reference!r}.")
        expanded = {"$ref": reference} if reference in active else visit(target, active | {reference})
        return {"allOf": [expanded, siblings]} if siblings else expanded

    return visit(root, frozenset())


def schemas_match(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """Prove equality of assertions while ignoring ordinary presentation metadata."""
    left, right = _assertion_form(source), _assertion_form(target)
    return left is not None and right is not None and canonical_json(left) == canonical_json(right)


def _assertions(node: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in node.items() if key not in SCHEMA_ANNOTATIONS | _SCOPE}


def _types(schema: dict[str, Any]) -> set[str]:
    members = schema.get("type", [])
    return {members} if isinstance(members, str) else set(members)


def _resolve(node: Any, resolver: LocalSchemaReferences) -> Any:
    seen: set[str] = set()
    while isinstance(node, dict) and "$ref" in node:
        reference = node["$ref"]
        if set(_assertions(node)) != {"$ref"} or reference in seen:
            return None
        if len(seen) >= _MAX_PROOF_DEPTH:
            return None
        seen.add(reference)
        node = resolver.resolve(reference)
    return node


def _covers_keyword(keyword: str, wanted: Any, given: dict[str, Any]) -> bool:
    if keyword in _MINIMUMS | _MAXIMUMS:
        bound = given.get(keyword)
        if not isinstance(bound, (int, float)):
            return False
        return bound >= wanted if keyword in _MINIMUMS else bound <= wanted
    if keyword == "enum":
        choices = given.get("enum")
        if choices is None and "const" in given:
            choices = [given["const"]]
        return choices is not None and all(any(json_equal(value, item) for item in wanted) for value in choices)
    return keyword in given and canonical_json(given[keyword]) == canonical_json(wanted)


def _array_position(schema: dict[str, Any], index: int) -> Any:
    prefix = schema.get("prefixItems", ())
    return prefix[index] if index < len(prefix) else schema.get("items", True)


def schema_assignable(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """Conservatively prove that every source value satisfies the target schema.

    Covers exact assertions, subtypes and tighter bounds, known object and
    tuple shapes, and unions. An unsupported assertion must match exactly.
    """
    if schemas_match(source, target):
        return True
    source_refs, target_refs = LocalSchemaReferences(source), LocalSchemaReferences(target)

    def fits(left: Any, right: Any, depth: int) -> bool:
        if depth > _MAX_PROOF_DEPTH:
            return False
        left, right = _resolve(left, source_refs), _resolve(right, target_refs)
        if left is None or right is None:
            return False
        if right is True or left is False:
            return True
        if right is False:
            return False
        given = {} if left is True else _assertions(left)
        wanted = _assertions(right)
        if any(key in given or key in wanted for key in ("$dynamicRef", "$dynamicAnchor")):
            return False
        if not wanted:
            return True
        if set(given) == {"anyOf"}:
            return all(fits(branch, right, depth + 1) for branch in given["anyOf"])
        if set(wanted) == {"anyOf"}:
            return any(fits(left, branch, depth + 1) for branch in wanted["anyOf"])
        if "anyOf" in wanted:
            return False
        permitted = _types(wanted)
        if "number" in permitted:
            permitted.add("integer")
        if permitted and (not (available := _types(given)) or not available <= permitted):
            return False
        if not all(_covers_keyword(key, value, given) for key, value in wanted.items() if key not in _SHAPES):
            return False
        return fits_object(given, wanted, depth + 1) and fits_array(given, wanted, depth + 1)

    def fits_object(given: dict[str, Any], wanted: dict[str, Any], depth: int) -> bool:
        named = given.get("properties", {})
        required = wanted.get("properties", {})
        extra = given.get("additionalProperties", True)
        try:
            patterns = {re.compile(key): field for key, field in given.get("patternProperties", {}).items()}
            restrictions = {re.compile(key): field for key, field in wanted.get("patternProperties", {}).items()}
        except (re.error, TypeError):
            return False

        if not set(wanted.get("required", ())) <= set(given.get("required", ())):
            return False
        for name, restriction in required.items():
            candidates = [field for pattern, field in patterns.items() if pattern.search(name)]
            if name in named:
                candidates = [named[name]]
            if not all(fits(candidate, restriction, depth) for candidate in candidates or [extra]):
                return False
        for pattern, restriction in restrictions.items():
            candidates = [field for name, field in named.items() if pattern.search(name)]
            if not all(fits(candidate, restriction, depth) for candidate in [*candidates, *patterns.values(), extra]):
                return False
        target_extra = wanted.get("additionalProperties", True)
        if target_extra is False:
            return extra is False and patterns.keys() <= restrictions.keys() and all(
                name in required or any(pattern.search(name) for pattern in restrictions) for name in named
            )
        return not isinstance(target_extra, dict) or not _assertions(target_extra)

    def fits_array(given: dict[str, Any], wanted: dict[str, Any], depth: int) -> bool:
        if "prefixItems" not in wanted and "items" not in wanted:
            return True
        width = max(len(given.get("prefixItems", ())), len(wanted.get("prefixItems", ())))
        for index in range(width + 1):
            item = _array_position(given, index)
            if item is False:
                # Later tuple positions cannot exist after a forbidden position.
                return True
            if not fits(item, _array_position(wanted, index), depth):
                return False
        return True

    return fits(source, target, 0)
