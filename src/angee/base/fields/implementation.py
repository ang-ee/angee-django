"""A native choice column bound to one implementation setting."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from enum import Enum
from functools import cache
from typing import Any, Self

from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models
from django_choices_field import TextChoicesField

from angee.base.fields.held import HeldValueMixin
from angee.base.fields.state import enum_member_for
from angee.base.implementations import (
    RegistryBase,
    check_impl_registry,
    impl_registry,
    iter_impl_classes,
    resolve_impl_class,
)


def implementation_fields(model: type[models.Model]) -> Iterator[ImplClassField[Any]]:
    """Yield the implementation selectors Django installed on the model."""

    return (field for field in model._meta.concrete_fields if isinstance(field, ImplClassField))


def create_only_selectors(model: type[models.Model]) -> tuple[str, ...]:
    """Expose selectors whose value the model fixes at creation."""

    return tuple(field.name for field in implementation_fields(model) if field.create_only)


def _selector_keys(setting: str) -> tuple[str, ...]:
    return tuple(sorted(impl_registry(setting)))


class ImplClassField[T: RegistryBase = RegistryBase](HeldValueMixin, TextChoicesField):
    """Store a registry key and contribute a typed implementation accessor.

    Reads can load a key after its package is disabled. A row may retain that
    exact value until its owner repairs it. New values use the current keys.
    """

    refuses_unknown_keys = True

    def __init__(self, base_class: type[T], *, create_only: bool = False, **kwargs: Any) -> None:
        if not isinstance(base_class, type) or not base_class.registry_setting:
            raise ImproperlyConfigured("ImplClassField requires a base_class with a registry_setting.")
        self.base_class = base_class
        self.create_only = create_only
        kwargs.setdefault("max_length", 100)
        super().__init__(choices_enum=impl_choices_enum(base_class), **kwargs)

    @property
    def registry_setting(self) -> str:
        return self.base_class.registry_setting

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        """Serialize the stored column without runtime implementation declarations."""

        name, _, args, kwargs = super().deconstruct()
        kwargs.pop("choices", None)
        default = kwargs.get("default")
        if isinstance(default, self.choices_enum):
            kwargs["default"] = default.value
        return name, "django.db.models.CharField", args, kwargs

    def clone(self) -> Self:
        """Preserve the live selector when Django clones a bound field."""

        _, _, args, kwargs = self.deconstruct()
        return type(self)(self.base_class, *args, create_only=self.create_only, **kwargs)

    def check(self, **kwargs: Any) -> list[checks.CheckMessage]:
        return [*super().check(**kwargs), *check_impl_registry(self.base_class, obj=self)]

    def contribute_to_class(self, cls: type[models.Model], name: str, private_only: bool = False) -> None:
        super().contribute_to_class(cls, name, private_only=private_only)
        accessor = f"get_{name}_impl"
        if accessor in vars(cls):
            raise ImproperlyConfigured(f"{cls.__name__}.{accessor} collides with implementation field {name!r}.")

        def implementation(instance: models.Model, *, default: str | None = None) -> type[T]:
            return self.resolve_for(instance, default=default)

        setattr(cls, accessor, implementation)

    def key_for(self, value: Any) -> str:
        """Normalize a choice value, member name or raw value to its stored key."""

        if value is None:
            return ""
        raw = value.value if isinstance(value, Enum) else value
        key = str(raw).strip()
        member = enum_member_for(self.choices_enum, key)
        return str(member.value) if member is not None else key

    def has_key(self, value: Any) -> bool:
        return self.key_for(value) in self.choices_enum

    def refuses(self, value: Any) -> bool:
        raw = value.value if isinstance(value, Enum) else value
        return value not in self.empty_values and raw not in self.choices_enum

    def invalid_key(self, value: Any) -> ValidationError:
        return ValidationError(self.error_messages["invalid_choice"], code="invalid_choice", params={"value": value})

    def from_db_value(self, value: Any, expression: Any, connection: Any) -> Any:
        if value in self.empty_values:
            return None
        return self.choices_enum(value) if value in self.choices_enum else value

    def to_python(self, value: Any) -> Any:
        raw = value.value if isinstance(value, Enum) else value
        if self.refuses(raw):
            raise self.invalid_key(value)
        return super().to_python(raw)

    def get_prep_value(self, value: Any) -> Any:
        """Allow key and member-name lookups even when SQL stores raw strings."""

        raw = models.Field.get_prep_value(self, value)
        if raw in self.empty_values:
            return None
        key = self.key_for(raw)
        return self.choices_enum(key) if key in self.choices_enum else key

    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        literal = value.value if isinstance(value, models.Value) else value
        if not hasattr(literal, "as_sql") and self.refuses(literal):
            if self.refuses_unknown_keys or self.has_key(literal):
                raise ValidationError({self.name: self.invalid_key(literal)})
        return super().get_db_prep_save(value, connection)

    def registered_keys(self) -> tuple[str, ...]:
        return _selector_keys(self.registry_setting)

    def registered_classes(self) -> Iterator[tuple[str, type[T]]]:
        return iter_impl_classes(self.base_class, owner=str(self))

    def resolve_class(self, key: Any, *, default: str | None = None) -> type[T]:
        selected = self.key_for(key) or self.key_for(default)
        return resolve_impl_class(self.base_class, selected, owner=str(self))

    def resolve_for(self, instance: models.Model, *, default: str | None = None) -> type[T]:
        return self.resolve_class(getattr(instance, self.attname), default=default)


def impl_choices_enum(base_class: type[RegistryBase]) -> type[models.TextChoices]:
    """Project registry keys as one native enum for the current setting value."""

    setting = base_class.registry_setting
    keys = _selector_keys(setting)
    if not keys:
        raise ImproperlyConfigured(f"Implementation registry settings.{setting} needs at least one entry.")
    return _impl_choices_enum(setting, keys)


@cache
def _impl_choices_enum(setting: str, keys: tuple[str, ...]) -> type[models.TextChoices]:
    name = setting.removeprefix("ANGEE_").removesuffix("_CLASSES").title().replace("_", "") or "Impl"
    enum = models.TextChoices(f"{name}Impl", [(key.upper(), (key, key)) for key in keys])

    def reduce(member: models.TextChoices, protocol: int) -> tuple[Any, tuple[str, tuple[str, ...], str]]:
        return _impl_choice, (setting, keys, member.value)

    setattr(enum, "__reduce_ex__", reduce)
    return enum


def _impl_choice(registry_setting: str, keys: tuple[str, ...], value: str) -> models.TextChoices:
    """Restore an enum member from a cached row or query without consulting settings."""

    return _impl_choices_enum(registry_setting, keys)(value)
