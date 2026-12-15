"""Workflow-owned bounded path, schema composition and compatibility algebra."""
from __future__ import annotations

import copy
import re
from collections.abc import Iterable, Iterator, Sequence
from typing import Annotated, Any, ClassVar

from django.core.exceptions import ValidationError
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator
from pydantic.json_schema import JsonDict

from angee.base.json_schema import (
    SCHEMA_ANNOTATIONS,
    LocalSchemaReferences,
    check_schema,
    inline_reference,
    schema_nodes,
)
from angee.base.serialization import canonical_json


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
                if isinstance(target, bool):
                    return result if target else False
                return inline_reference(target, result)
            return result

        return visit(root, frozenset())

    left, right = normalize(source), normalize(target)
    return left is not None and right is not None and canonical_json(left) == canonical_json(right)


def _prefix_references(schema: dict[str, Any], prefix: str) -> None:
    """Relocate proved root pointers at native schema locations in a copied schema."""
    for node in {id(node): node for node in schema_nodes(schema)}.values():
        if "$ref" in node:
            node["$ref"] = prefix + node["$ref"][1:]


def schema_at(
    schema: dict[str, Any], path: Sequence[str | int], *, required: bool = False,
) -> dict[str, Any] | None:
    """Follow an object/list path, optionally proving every part exists.

    Local references and allOf constraints contribute structural facts; dynamic
    references and unproven paths return None. This is not schema entailment.
    The returned contract retains the original root scope for references that
    remain inside the selected contract.
    """
    references = LocalSchemaReferences(schema)

    def follow(
        current: Any, remaining: Sequence[str | int], active: frozenset[str], prove_required: bool,
    ) -> dict[str, Any] | None:
        if not isinstance(current, dict) or "$dynamicRef" in current:
            return None
        if "$ref" in current:
            reference = current["$ref"]
            if reference in active:
                return None
            target = references.resolve(reference)
            if not isinstance(target, dict):
                return None
            siblings = {
                key: value for key, value in current.items() if key not in SCHEMA_ANNOTATIONS | {"$ref", "$defs"}
            }
            current = inline_reference(target, siblings)
            return follow(current, remaining, active | {reference}, prove_required)
        if not remaining:
            return current
        part, *rest = remaining
        if isinstance(part, bool) or isinstance(part, int) and part < 0:
            return None
        guaranteed = part in current.get("required", []) if isinstance(part, str) else part < current.get("minItems", 0)
        if isinstance(part, str):
            child = current.get("properties", {}).get(part)
        else:
            positional = current.get("prefixItems", [])
            child = positional[part] if part < len(positional) else current.get("items")
        found = follow(child, rest, frozenset(), prove_required) if not prove_required or guaranteed else None
        contributions = [found] if found is not None else []
        for constraint in current.get("allOf", []):
            actual = follow(constraint, remaining, active, prove_required)
            if actual is not None:
                contributions.append(actual)
        if not contributions:
            return None
        return contributions[0] if len(contributions) == 1 else {"allOf": contributions}

    if required and follow(schema, path, frozenset(), True) is None:
        return None
    actual = follow(schema, path, frozenset(), False)
    if actual is None:
        return None
    projected = copy.deepcopy(actual)
    nodes = list(schema_nodes(projected))
    if any("$dynamicRef" in node for node in nodes):
        return None
    if any("$ref" in node for node in nodes):
        definitions: dict[str, Any] = {}
        try:
            # Fragment-only references keep their scope when its root URI is removed.
            root = embed_schema({key: value for key, value in schema.items() if key != "$id"}, definitions)
        except ValidationError:
            return None
        _prefix_references(projected, root["$ref"])
        projected["$defs"] = definitions
    return projected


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


def unmatched_properties(source: dict[str, Any], target: dict[str, Any]) -> Iterator[str]:
    """Yield target fields whose declared contract cannot be supplied by source.

    Missing optional fields are permitted. Present fields must fit the target's
    contract; this does not prove that source values contain required fields.
    Names follow target declaration order, retaining local reference scope.
    """
    target = schema_at(target, []) or {}
    for name in target.get("properties", {}):
        source_field = schema_at(source, [name])
        target_field = schema_at(target, [name])
        if source_field is None and name not in target.get("required", []):
            continue
        if source_field is None or target_field is None or not schema_assignable(source_field, target_field):
            yield name


def embed_schema(
    schema: dict[str, Any], definitions: dict[str, Any], *, path: Sequence[str | int] = (), required: bool = False,
    into: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Embed a contract in definitions and constrain an object/array path to it.

    Definitions and an optional destination are mutated. The destination keeps
    its existing assertions, permits new top-level fields, and refuses additions
    beneath closed nested objects. Composition supports root-pointer references;
    anchors, explicit resource identities and dynamic scope are not relocated.
    References into literal data raise ValidationError: relocating that target
    could change its meaning as a literal. Other literal dictionaries are copied
    without interpreting their keys as schema.
    """
    check_schema(schema)
    embedded = copy.deepcopy(schema)
    name = f"schema_{len(definitions)}"
    while name in definitions:
        name += "_"
    prefix = f"#/$defs/{name}"
    nodes = list(schema_nodes(embedded))
    identities = {id(node) for node in nodes}
    references = LocalSchemaReferences(embedded)
    for node in nodes:
        if {"$id", "$dynamicRef", "$dynamicAnchor"} & node.keys():
            raise ValidationError("Composed schemas do not support resource identities or dynamic scope.")
        if "$ref" in node:
            reference = node["$ref"]
            if reference != "#" and not reference.startswith("#/"):
                raise ValidationError("Composed schemas require root-local JSON Pointer references.")
            target = references.resolve(reference)
            if isinstance(target, dict) and id(target) not in identities:
                raise ValidationError("Composed schemas cannot relocate references into literal data.")
    _prefix_references(embedded, prefix)
    constraint: dict[str, Any] = {"$ref": prefix}
    for part in reversed(path):
        if isinstance(part, str):
            constraint = {
                "type": "object", "properties": {part: constraint}, **({"required": [part]} if required else {}),
            }
        elif isinstance(part, int) and not isinstance(part, bool) and part >= 0:
            constraint = {
                "type": "array", "prefixItems": [{} for _ in range(part)] + [constraint],
                **({"minItems": part + 1} if required else {}),
            }
        else:
            raise ValidationError("Schema paths require string keys or nonnegative integer indexes.")
    if into is not None:
        for index in range(1, len(path)):
            parent = schema_at(into, path[:index])
            if (
                parent and parent.get("additionalProperties") is False
                and isinstance(path[index], str) and path[index] not in parent.get("properties", {})
            ):
                raise ValidationError("A schema cannot extend a closed nested field.")
        root = schema_at(into, []) or {}
        if root.get("type") == "object":
            expected = schema_at(schema, []) or {}
            additions = [path[0]] if path else expected.get("properties", {})
            for field in additions:
                if isinstance(field, str) and field not in root.get("properties", {}):
                    # allOf carries the actual constraint; this permits the field
                    # through the destination's additionalProperties boundary.
                    into.setdefault("properties", {})[field] = {}
        into.setdefault("allOf", []).append(constraint)
    definitions[name] = embedded
    return constraint


def union_schema(*schemas: dict[str, Any]) -> dict[str, Any]:
    """Combine alternatives, preserving local references and removing equal branches."""
    choices: list[dict[str, Any]] = []
    for schema in schemas:
        check_schema(schema)
        if not any(schemas_match(schema, existing) for existing in choices):
            choices.append(schema)
    if not choices:
        return {"not": {}}
    if len(choices) == 1:
        return copy.deepcopy(choices[0])
    definitions: dict[str, Any] = {}
    return {"anyOf": [embed_schema(schema, definitions) for schema in choices], "$defs": definitions}


def compose_schema(
    schema: dict[str, Any],
    constraints: Iterable[tuple[Sequence[str | int], dict[str, Any], bool, bool]],
) -> dict[str, Any]:
    """Constrain paths to compatible contracts, preserving their local references.

    Each constraint supplies a path, schema, requiredness and projection flag.
    Projection permits additional object properties. Other repeated paths require
    structural equality; this deliberately does not attempt schema implication.
    """
    result = copy.deepcopy(schema)
    definitions = result.setdefault("$defs", {})
    seen: dict[tuple[str | int, ...], dict[str, Any]] = {}
    for path, expected, required, project in constraints:
        identity = tuple(path)
        if not path and not schema and not seen and not project:
            # The first whole-root contract on an empty schema is the result itself, not a constraint on it.
            result = copy.deepcopy(expected)
            definitions = result.setdefault("$defs", {})
            seen[identity] = expected
            continue
        known = seen.get(identity) or schema_at(result, path)
        if known and expected and not schemas_match(known, expected) and not project:
            raise ValidationError("Consumers declare incompatible schemas for the same path.")
        seen[identity] = expected or known or {}
        expected = copy.deepcopy(expected)
        if project:
            expected.pop("additionalProperties", None)
        embed_schema(expected, definitions, path=path, required=required, into=result)
    if not definitions:
        result.pop("$defs")
    return result


InputName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
RESERVED_INPUT_NAMES = frozenset({"data", "session", "label"})


def unique_input_names(names: list[str]) -> list[str]:
    """Refuse repeated names and the input fields the step already owns."""
    if len(set(names)) != len(names):
        raise ValueError("Input names must be unique.")
    if reserved := RESERVED_INPUT_NAMES.intersection(names):
        raise ValueError(f"Input names cannot be {', '.join(sorted(reserved))}.")
    return names


def named_input_schema(base: dict[str, Any], names: list[str], *, keep_data: bool = False) -> dict[str, Any]:
    """Add one required field per configured input name, replacing ``data`` unless ``keep_data``."""
    properties = {key: value for key, value in base.get("properties", {}).items() if keep_data or key != "data"}
    properties.update({name: {"title": name.replace("_", " ").capitalize()} for name in names})
    required = [name for name in base.get("required", []) if keep_data or name != "data"] + names
    return {**base, "properties": properties, "required": required, "additionalProperties": False}


TEMPLATE_WIDGET: JsonDict = {"widget": "textarea", "widgetOptions": {"template": {"inputs": "inputs"}}}
LINE_WIDGET: JsonDict = {"widget": "textarea", "widgetOptions": {"template": {"inputs": "inputs", "singleLine": True}}}

TemplateText = Annotated[str, Field(json_schema_extra=TEMPLATE_WIDGET)]
"""Format text that reads ``{input[name]}``, edited with its placeholders highlighted."""
TemplateLine = Annotated[str, Field(json_schema_extra=LINE_WIDGET)]
"""One line of format text that reads ``{input[name]}``: a URL, a path, a title."""


def _embeddable(schema: dict[str, Any]) -> dict[str, Any]:
    try:
        embed_schema(schema, {})
    except ValidationError as error:
        raise ValueError("; ".join(error.messages)) from None
    return schema


def _object_schema(schema: dict[str, Any]) -> dict[str, Any]:
    if schema.get("type") != "object":
        raise ValueError("The schema must have type object.")
    return _embeddable(schema)


JsonSchema = Annotated[
    dict[str, Any], AfterValidator(_embeddable), Field(json_schema_extra={"widget": "jsonSchemaFields"}),
]
"""A checked JSON schema a step's output schema can embed, edited field by field."""
ObjectSchema = Annotated[
    dict[str, Any], AfterValidator(_object_schema), Field(json_schema_extra={"widget": "jsonSchemaFields"}),
]
"""A :data:`JsonSchema` of type object: the fields of an answer or of each item."""
InputNames = Annotated[
    list[InputName], AfterValidator(unique_input_names), Field(json_schema_extra={"widget": "tagInput"}),
]
"""Unique named inputs, none of the fields a step already owns (``RESERVED_INPUT_NAMES``)."""


class NamedInputsConfig(BaseModel):
    """A step config whose ``inputs`` name the fields bound on their own beside the step's base input.

    A step's ``input_schema`` hook passes its base input contract to :meth:`input_schema`,
    which adds one required field per name. ``owned_input_names`` are more fields the
    step's own input keeps (an HTTP request's ``context``); ``keep_base_data`` keeps its
    ``data`` beside the named inputs.
    """

    model_config = ConfigDict(extra="forbid")
    inputs: InputNames = []
    """Named inputs, each bound on its own; templates and settings read them as ``input[name]``."""

    owned_input_names: ClassVar[frozenset[str]] = frozenset()
    keep_base_data: ClassVar[bool] = False

    @field_validator("inputs")
    @classmethod
    def not_owned(cls, names: list[str]) -> list[str]:
        """Refuse a name the step's own input already holds."""
        if owned := cls.owned_input_names.intersection(names):
            raise ValueError(f"Input names cannot be {', '.join(sorted(owned))}.")
        return names

    def input_schema(self, base: dict[str, Any]) -> dict[str, Any]:
        """The step's input contract: ``base`` closed, with one required field per named input."""
        closed = {**base, "additionalProperties": False}
        return named_input_schema(closed, self.inputs, keep_data=self.keep_base_data) if self.inputs else closed
