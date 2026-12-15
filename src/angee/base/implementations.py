"""Resolve selected classes from Django settings and project their native config."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, ClassVar, Protocol, cast

from django.apps import apps
from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.utils.module_loading import import_string
from pydantic import BaseModel

from angee.base.schemas.forms import config_form_spec
from angee.base.validators import validate_config_aliases, validate_value


@dataclass(frozen=True, slots=True)
class ImplChoice:
    """Metadata for choosing an implementation and preparing its config."""

    key: str
    label: str
    icon: str
    category: str
    defaults: dict[str, Any]
    config_schema: dict[str, Any] | None
    summary: str = ""


class RegistryBase(Protocol):
    """A class family selected by keys from one Django setting."""

    registry_setting: ClassVar[str]
    key: ClassVar[str]

    @classmethod
    def matches_registry_key(cls, key: str) -> bool: ...


def _schema_defaults(schema: dict[str, Any] | None) -> dict[str, Any]:
    if schema is None:
        return {}
    return {
        name: deepcopy(property_schema["default"])
        for name, property_schema in schema.get("properties", {}).items()
        if property_schema.get("default") not in (None, "")
    }


class ImplBase:
    """Shared configuration and picker behavior for addon-owned implementations."""

    key: ClassVar[str] = ""
    registry_setting: ClassVar[str] = ""
    label: ClassVar[str] = ""
    summary: ClassVar[str] = ""
    icon: ClassVar[str] = ""
    category: ClassVar[str] = ""
    defaults: ClassVar[dict[str, Any]] = {}
    config_model: ClassVar[type[BaseModel] | None] = None
    config_form_spec_json_fields: ClassVar[bool] = False
    check_config_form_spec: ClassVar[bool] = True

    @classmethod
    def matches_registry_key(cls, key: str) -> bool:
        return key == cls.key

    @classmethod
    def effective_defaults(cls, *, config_schema: dict[str, Any] | None = None) -> dict[str, Any]:
        """Merge declared row defaults across the MRO and overlay typed config defaults."""

        result: dict[str, Any] = {}
        for owner in reversed(cls.__mro__):
            for name, value in vars(owner).get("defaults", {}).items():
                existing = result.get(name)
                result[name] = existing | value if isinstance(existing, dict) and isinstance(value, dict) else value
        defaults = cls.config_defaults() if config_schema is None else _schema_defaults(config_schema)
        if defaults:
            configured = result.get("config")
            result["config"] = (configured if isinstance(configured, dict) else {}) | defaults
        return result

    @classmethod
    def config_defaults(cls) -> dict[str, Any]:
        """Return the Pydantic schema's nonempty static defaults by wire alias."""

        return _schema_defaults(cls.config_json_schema())

    @classmethod
    def config_json_schema(cls) -> dict[str, Any] | None:
        """Return the validated wire schema for the declared config model."""

        if cls.config_model is not None:
            validate_config_aliases(cls.config_model, owner=cls.__name__)
            return cls.config_model.model_json_schema(by_alias=True)
        return None

    @classmethod
    def display_label(cls) -> str:
        """Use a label declared by this class, or derive one from its key."""

        if label := vars(cls).get("label"):
            return str(label)
        return cls.key.replace("_", " ").title() if cls.key else cls.label or cls.__name__

    @classmethod
    def addon_label(cls) -> str:
        config = apps.get_containing_app_config(cls.__module__)
        return "" if config is None else str(config.verbose_name)

    @classmethod
    def choice(cls) -> ImplChoice:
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
        """Validate typed config and refuse input when the class declares no config."""

        if cls.config_model is not None:
            return cast(BaseModel, validate_value(cls.config_model, value, field="config"))
        if value:
            raise ValidationError({"config": f"{cls.__name__} does not accept configuration."})
        return None

    @classmethod
    def normalize_config(cls, value: Any) -> dict[str, Any]:
        config = cls.parse_config(value)
        return config.model_dump(mode="json", by_alias=True) if config is not None else {}

    @classmethod
    def carried_config(cls, stored: Any) -> dict[str, Any]:
        """Carry recognized config keys, replacing refused candidates with defaults."""

        values = dict(stored) if isinstance(stored, Mapping) else {}
        schema = cls.config_json_schema()
        if schema is None:
            return values
        candidates = {name: values[name] for name in schema.get("properties", ()) if name in values}
        defaults = cls.effective_defaults(config_schema=schema).get("config")
        base = defaults if isinstance(defaults, dict) else {}
        while candidates:
            try:
                return cls.normalize_config(base | candidates)
            except ValidationError as error:
                refused = {
                    path.split(".", 2)[1]
                    for path in error.message_dict
                    if path.startswith("config.")
                }
                named = candidates.keys() & refused
                if not named:
                    break
                for name in named:
                    del candidates[name]
        return cls.normalize_config(base)

    @classmethod
    def config_form_spec(cls, *, config_schema: dict[str, Any] | None = None) -> dict[str, Any] | None:
        schema = cls.config_json_schema() if config_schema is None else config_schema
        if schema is not None:
            return config_form_spec(schema, owner=cls.__name__, json_fields=cls.config_form_spec_json_fields)
        return None


def impl_registry(registry_setting: str) -> dict[str, str]:
    """Read a settings-owned mapping of string keys to dotted import paths."""

    if not registry_setting:
        return {}
    registry = getattr(settings, registry_setting, None)
    if not isinstance(registry, Mapping):
        raise ImproperlyConfigured(f"settings.{registry_setting} must be a mapping of key to dotted path.")
    result: dict[str, str] = {}
    for key, path in registry.items():
        if not isinstance(key, str) or not key or not isinstance(path, str) or not path:
            raise ImproperlyConfigured(f"settings.{registry_setting} must contain nonempty string keys and paths.")
        result[key] = path
    return result


def _load[T: RegistryBase](base: type[T], key: str, path: str, owner: str) -> type[T]:
    lead = f"{owner}: " if owner else ""
    source = f"{lead}settings.{base.registry_setting}[{key!r}]"
    implementation = import_string(path)
    if not isinstance(implementation, type) or not issubclass(implementation, base):
        raise ImproperlyConfigured(f"{source} = {path!r} is not a {base.__name__}.")
    if not implementation.matches_registry_key(key):
        raise ImproperlyConfigured(f"{source} resolves {implementation.__name__} with key {implementation.key!r}.")
    return implementation


def resolve_impl_class[T: RegistryBase](base_class: type[T], key: str, *, owner: str = "") -> type[T]:
    """Load the class selected by key in this family's trusted setting."""

    registry = impl_registry(base_class.registry_setting)
    if key not in registry:
        lead = f"{owner}: " if owner else ""
        known = ", ".join(sorted(registry)) or "none configured"
        raise ImproperlyConfigured(
            f"{lead}No impl for key {key!r} in settings.{base_class.registry_setting} (known: {known})."
        )
    return _load(base_class, key, registry[key], owner)


def iter_impl_classes[T: RegistryBase](
    base_class: type[T],
    *,
    owner: str = "",
    on_error: Callable[[Exception], None] | None = None,
) -> Iterator[tuple[str, type[T]]]:
    """Yield valid implementations in key order, optionally collecting entry errors."""

    for key, path in sorted(impl_registry(base_class.registry_setting).items()):
        try:
            implementation = _load(base_class, key, path, owner)
        except (ImproperlyConfigured, ImportError) as error:
            if on_error is None:
                raise
            on_error(error)
        else:
            yield key, implementation


def resolve_all_impl_classes[T: RegistryBase](
    base_class: type[T],
    *,
    on_error: Callable[[Exception], None] | None = None,
) -> tuple[type[T], ...]:
    return tuple(implementation for _, implementation in iter_impl_classes(base_class, on_error=on_error))


def check_impl_registry(
    base_class: type[object],
    *,
    obj: object | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Check configured implementation paths and the forms their classes expose."""

    errors: list[checks.CheckMessage] = []

    def invalid_entry(error: Exception) -> None:
        check_id = "angee.E003" if isinstance(error, ImportError) else "angee.E004"
        errors.append(checks.Error(str(error), obj=obj, id=check_id))

    try:
        configured = resolve_all_impl_classes(cast(type[RegistryBase], base_class), on_error=invalid_entry)
    except (AttributeError, ImproperlyConfigured) as error:
        return [checks.Error(str(error), obj=obj, id="angee.E002")]
    for cls in configured:
        if issubclass(cls, ImplBase) and cls.check_config_form_spec:
            try:
                cls.config_form_spec()
            except ImproperlyConfigured as error:
                errors.append(checks.Error(str(error), obj=obj, id="angee.E005"))
    return errors


def impl_choices[T: RegistryBase](
    base_class: type[T],
    *,
    include: Callable[[type[object]], bool] | None = None,
) -> list[ImplChoice]:
    """Return the picker choices for the selected registry."""

    return [
        replace(cls.choice(), key=key) if issubclass(cls, ImplBase) else ImplChoice(key, key, "", "", {}, None)
        for key, cls in iter_impl_classes(base_class)
        if include is None or include(cls)
    ]
