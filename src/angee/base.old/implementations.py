"""Keyed implementation declarations, native config schemas and registry checks."""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from functools import cache
from typing import Any, ClassVar, NoReturn, Protocol, cast, get_args

from django.apps import apps
from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.utils.module_loading import import_string
from jsonschema import Draft202012Validator
from pydantic import BaseModel

from angee.base.form_spec import form_spec_schema, relation_positions
from angee.base.json_schema import LocalSchemaReferences, schema_nodes, validate, validation_issues, validator
from angee.base.serialization import canonical_json
from angee.base.validators import validate_value


@dataclass(frozen=True, slots=True)
class ImplChoice:
    """Pickable implementation metadata shared by GraphQL and form defaults."""

    key: str
    label: str
    icon: str
    category: str
    defaults: dict[str, Any]
    config_schema: dict[str, Any] | None
    summary: str = ""


class RegistryBase(Protocol):
    """The declared setting that owns a family of native implementation classes."""

    registry_setting: ClassVar[str]
    key: ClassVar[str]

    @classmethod
    def matches_registry_key(cls, key: str) -> bool: ...


class ImplBase:
    """Base for a keyed implementation selected by a field or rowless contract.

    Registry bases name their composed setting. Subclasses declare class-level
    ``key``/``label``/``icon``/``category`` and a ``defaults`` mapping of model-field
    values to seed. Behaviour lives on the
    domain subclass (e.g. ``IntegrationImpl``, ``OAuthProviderType``).
    """

    key: ClassVar[str] = ""
    registry_setting: ClassVar[str] = ""
    label: ClassVar[str] = ""
    summary: ClassVar[str] = ""
    """One reader-facing sentence on what choosing this implementation does."""
    icon: ClassVar[str] = ""
    category: ClassVar[str] = ""
    defaults: ClassVar[dict[str, Any]] = {}
    config_model: ClassVar[type[BaseModel] | None] = None
    config_form_spec_json_fields: ClassVar[bool] = False
    """Render unsupported non-root config shapes through the JSON control."""
    check_config_form_spec: ClassVar[bool] = True
    """False for rowless contracts whose typed config is never offered as a FormSpec."""

    @classmethod
    def matches_registry_key(cls, key: str) -> bool:
        """Keyed declarations must repeat their selected registry identity."""

        return cls.key == key

    @classmethod
    def effective_defaults(cls, *, config_schema: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return this impl's defaults merged along the MRO, with derived values winning.

        Dict-valued defaults merge one level deep, so a refinement adds keys to
        its base's dict default instead of replacing it; scalar values are
        overridden outright.
        """

        merged: dict[str, Any] = {}
        for base in reversed(cls.__mro__):
            own = base.__dict__.get("defaults")
            if not own:
                continue
            for field_name, value in own.items():
                current = merged.get(field_name)
                if isinstance(current, dict) and isinstance(value, dict):
                    merged[field_name] = {**current, **value}
                else:
                    merged[field_name] = value
        config_defaults = _config_defaults(config_schema if config_schema is not None else cls.config_json_schema())
        if config_defaults:
            inherited = merged.get("config")
            merged["config"] = {
                **(inherited if isinstance(inherited, dict) else {}),
                **config_defaults,
            }
        return merged

    @classmethod
    def config_defaults(cls) -> dict[str, Any]:
        """Return non-empty static input suggestions from Pydantic's JSON Schema.

        Pydantic's validation schema owns default encoding and omits factories;
        ``parse_config`` resolves those when validating runtime input.
        FormSpec support does not determine which backend defaults are available.
        """

        return _config_defaults(cls.config_json_schema())

    @classmethod
    def config_json_schema(cls) -> dict[str, Any] | None:
        """Read the one checked Pydantic wire contract for defaults and forms."""
        if cls.config_model is None:
            return None
        _validate_config_aliases(cls.config_model, owner=cls.__name__)
        return cls.config_model.model_json_schema(by_alias=True)

    @classmethod
    def display_label(cls) -> str:
        """Return this impl's own label, falling back to a title-cased key."""

        own_label = cls.__dict__.get("label")
        if own_label:
            return str(own_label)
        return cls.key.replace("_", " ").title() if cls.key else (cls.label or cls.__name__)

    @classmethod
    def addon_label(cls) -> str:
        """The contributing addon's name: a picker's group when the impl declares no ``category``."""

        config = apps.get_containing_app_config(cls.__module__)
        return str(config.verbose_name) if config is not None else ""

    @classmethod
    def choice(cls) -> ImplChoice:
        """Return this impl's pickable choice metadata for forms."""

        schema = cls.config_json_schema()
        return ImplChoice(
            key=cls.key,
            label=cls.display_label(),
            icon=cls.icon,
            category=cls.category or cls.addon_label(),
            defaults=cls.effective_defaults(config_schema=schema),
            config_schema=cls.config_form_spec(config_schema=schema),
            summary=cls.summary,
        )

    @classmethod
    def parse_config(cls, value: Any) -> BaseModel | None:
        """Return the declared config model, rejecting non-empty config without one."""

        if cls.config_model is None:
            if value:
                raise ValidationError({"config": f"{cls.__name__} does not accept configuration."})
            return None
        return cast(BaseModel, validate_value(cls.config_model, value, field="config"))

    @classmethod
    def normalize_config(cls, value: Any) -> dict[str, Any]:
        """Parse config once and serialize the model with its declared wire aliases."""

        validated = cls.parse_config(value)
        return validated.model_dump(mode="json", by_alias=True) if validated is not None else {}

    @classmethod
    def carried_config(cls, stored: Any) -> dict[str, Any]:
        """The config this implementation carries over from another implementation's ``stored`` config.

        Choosing an implementation chooses its config's shape, so the result is valid by construction,
        and nothing it changes is reported beyond the result itself (a repair read shows it before the
        save):

        - **kept:** a stored value under a key its wire contract names (by alias) that the config accepts;
        - **reset to the default:** a kept value the config refuses; and every value, the defaults alone,
          where a refusal names no key (a rule across several, such as one value smaller than another);
          the defaults also fill the keys it names that the stored config lacks;
        - **dropped:** every other key, an extra its config would allow included.

        The result is normalized as a save normalizes it. An implementation without a config model leaves
        a row's config untyped, so it carries the stored config whole.
        """

        given = dict(stored) if isinstance(stored, Mapping) else {}
        schema = cls.config_json_schema()
        if schema is None:
            return given
        readable = set(schema.get("properties", {}))
        kept = {key: value for key, value in given.items() if key in readable}
        defaults = cls.effective_defaults(config_schema=schema).get("config")
        base = defaults if isinstance(defaults, dict) else {}
        while True:
            try:
                return cls.normalize_config({**base, **kept})
            except ValidationError as error:
                if not kept:
                    # The implementation's own defaults are refused: its defect, never a record's.
                    raise
                named = {path.split(".", 2)[1] for path in error.message_dict if path.startswith("config.")}
                kept = {key: value for key, value in kept.items() if key not in named} if named & kept.keys() else {}

    @classmethod
    def config_form_spec(cls, *, config_schema: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Translate Pydantic's supported JSON Schema subset into FormSpec."""

        schema = cls.config_json_schema() if config_schema is None else config_schema
        return (
            config_form_spec(schema, owner=cls.__name__, json_fields=cls.config_form_spec_json_fields)
            if schema is not None
            else None
        )


    @classmethod
    def config_references(cls, value: Any) -> Iterator[tuple[tuple[str | int, ...], dict[str, Any], str]]:
        """Find relations in the raw configuration according to the declared model."""
        schema = cls.config_json_schema()
        return relation_positions(schema, value) if schema is not None else iter(())


def impl_registry(registry_setting: str) -> dict[str, str]:
    """Return the configured ``key -> dotted path`` mapping for ``registry_setting``."""

    mapping = getattr(settings, registry_setting) if registry_setting else {}
    if not isinstance(mapping, Mapping):
        raise ImproperlyConfigured(f"settings.{registry_setting} must be a mapping of key to dotted path.")
    return {str(key): str(value) for key, value in mapping.items()}


def resolve_impl_class[T: RegistryBase](base_class: type[T], key: str, *, owner: str = "") -> type[T]:
    """Return the impl class the base's named registry binds to ``key``.

    The dotted path comes from composed, trusted settings and is checked against
    ``base_class`` before returning. ``owner``, the selector holding ``key`` (an
    ``ImplClassField``'s ``app.Model.field``), leads every refusal.
    """

    lead = f"{owner}: " if owner else ""
    registry_setting = base_class.registry_setting
    registry = impl_registry(registry_setting)
    try:
        dotted = registry[key]
    except KeyError as error:
        known = ", ".join(sorted(registry)) or "none configured"
        raise ImproperlyConfigured(
            f"{lead}No impl for key {key!r} in settings.{registry_setting} (known: {known})."
        ) from error
    impl = import_string(dotted)
    if not (isinstance(impl, type) and issubclass(impl, base_class)):
        base_name = base_class.__name__
        raise ImproperlyConfigured(f"{lead}settings.{registry_setting}[{key!r}] = {dotted!r} is not a {base_name}.")
    if not impl.matches_registry_key(key):
        raise ImproperlyConfigured(
            f"{lead}settings.{registry_setting}[{key!r}] resolves {impl.__name__} with key {impl.key!r}."
        )
    return impl


def resolve_all_impl_classes[T: RegistryBase](
    base_class: type[T],
    *,
    on_error: Callable[[Exception], None] | None = None,
) -> tuple[type[T], ...]:
    """Resolve and validate every configured impl in deterministic key order.

    Implementations that declare class keys must agree with their registry keys.
    Native implementation classes without that contract use the registry key
    alone. System-check callers may supply ``on_error`` to collect every
    invalid declaration while ordinary callers retain fail-fast resolution.
    """

    return tuple(impl for _key, impl in _impl_classes(base_class, on_error=on_error))


def _impl_classes[T: RegistryBase](
    base_class: type[T],
    *,
    on_error: Callable[[Exception], None] | None = None,
) -> Iterator[tuple[str, type[T]]]:
    """Enumerate trusted keyed classes once for checks and metadata projections."""

    registry_setting = base_class.registry_setting
    for key in sorted(impl_registry(registry_setting)):
        try:
            impl = resolve_impl_class(base_class, key)
        except (ImportError, ImproperlyConfigured) as error:
            if on_error is None:
                raise
            on_error(error)
            continue
        yield key, impl


def check_impl_registry(
    base_class: type[object],
    *,
    obj: object | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Check registry declarations and offered config forms, including rowless registries.

    Empty registries are valid catalogues. Model fields and enum projections
    require entries, and consumers own any required selected-key policy.
    """

    del kwargs
    errors: list[checks.CheckMessage] = []
    try:
        classes = resolve_all_impl_classes(
            cast(type[RegistryBase], base_class),
            on_error=lambda error: errors.append(
                checks.Error(
                    str(error),
                    obj=obj,
                    id="angee.E003" if isinstance(error, ImportError) else "angee.E004",
                )
            ),
        )
    except ImproperlyConfigured as error:
        return [checks.Error(str(error), obj=obj, id="angee.E002")]
    for impl in classes:
        if issubclass(impl, ImplBase) and impl.check_config_form_spec:
            try:
                impl.config_form_spec()
            except ImproperlyConfigured as error:
                errors.append(checks.Error(str(error), obj=obj, id="angee.E005"))
    return errors


def impl_choices[T: RegistryBase](
    base_class: type[T],
    *,
    include: Callable[[type[object]], bool] | None = None,
) -> list[ImplChoice]:
    """Project pickable metadata in registry-key order, without requiring a column."""

    choices: list[ImplChoice] = []
    for key, impl in _impl_classes(base_class):
        if include is not None and not include(impl):
            continue
        if issubclass(impl, ImplBase):
            choices.append(replace(impl.choice(), key=key))
        else:
            choices.append(ImplChoice(key=key, label=key, icon="", category="", defaults={}, config_schema=None))
    return choices


def _pydantic_models_in(annotation: Any) -> tuple[type[BaseModel], ...]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return (annotation,)
    return tuple(model for argument in get_args(annotation) for model in _pydantic_models_in(argument))


def _validate_config_aliases(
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
            _validate_config_aliases(nested, owner=owner, path=field_path, seen=seen | {model})


def _config_defaults(schema: dict[str, Any] | None) -> dict[str, Any]:
    if schema is None:
        return {}
    return {
        name: copy.deepcopy(field["default"])
        for name, field in schema["properties"].items()
        if field.get("default") not in (None, "")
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
