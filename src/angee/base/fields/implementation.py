"""Django field owning trusted implementation-key selection and row accessors."""

from __future__ import annotations

import copyreg
from collections.abc import Sequence
from enum import Enum
from functools import cache, partialmethod
from typing import Any, cast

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
    resolve_impl_class,
)


def create_only_selectors(model: type[models.Model]) -> tuple[str, ...]:
    """The names of ``model``'s implementation columns declared ``create_only``, in field order.

    The resource layer reads them once: it adds them to an update input and publishes them in the
    resource's metadata, while the field decides on a save when one may change (a repair,
    :meth:`ImplClassField.refuses_change`).
    """

    return tuple(
        field.name for field in model._meta.concrete_fields if isinstance(field, ImplClassField) and field.create_only
    )


class ImplClassField[T: RegistryBase = RegistryBase](HeldValueMixin, TextChoicesField):
    """A column naming a non-model implementation class by a short key.

    The base names the Django setting that maps keys to dotted import paths.
    Addons contribute impls into that setting through autoconfig, making
    the key set closed at composition time. The field renders as a
    ``TextChoices`` enum and resolves only configured, trusted paths.

    A stored key its choices do not name (one a later release retired, or one
    another process's registry holds) still loads, lists and filters, as its
    text, and resolving it raises. Its GraphQL read is null, so the row's list
    and record still answer. An update does not validate such a key it is not
    changing (``HeldValueMixin.holds``): the row saves its other fields, a whole-row save
    and ``full_clean`` included, and keeps the key, so a person, a sync job, a
    lifecycle change or a rolling deploy's other release goes on with it.
    Nothing writes such a key the row does not already hold: choosing another
    is validated as any write is, and an insert, ``bulk_update`` or
    ``QuerySet.update`` has no stored row to keep, so each refuses it.

    A ``create_only`` selector is chosen when its row is created: a save that
    would write another key over the one its stored row holds is refused
    (:meth:`refuses_change`, enforced by :meth:`pre_save` on every model that
    declares the field), except, once, off a key the choices no longer name: a
    repair. ``QuerySet.update`` and ``bulk_update`` save no row, so the rule is
    a save's. On a model composing ``ImplDefaultsMixin`` the repair also
    carries over the config its implementations own
    (``ImplBase.carried_config``), and the new key is written only while the row
    still holds the old one; afterwards the selector is create-only again. A
    repair's config is what the chosen implementation
    carries over, valid by construction (a kept value it refuses takes its
    default; a key it does not read is dropped), which the repair read shows
    before the save; a config sent with the selector is validated as sent. A
    repair saved with ``update_fields`` names the config too, or is refused. A stale row
    (loaded before its stored key moved) that would write another config is
    refused as stale. Every update input of an Angee resource carries its
    model's create-only selectors (:func:`create_only_selectors`), and its
    metadata publishes them, so only the field decides when one may change.
    ``check --database`` (``angee.E052``) names such rows.

    Reads forgive and writes do not: a lookup matches what a person or a URL
    may spell (``" local "``, the member's name ``"LOCAL"``), while a write
    stores only the registry's key as the registry spells it, so a typo in
    code keeps failing loudly, except where a model or the GraphQL input
    normalises the key first: an ``ImplDefaultsMixin`` insert
    (``prepare_impl_defaults``) and a GraphQL input, which maps the enum's
    name to its key, both store ``"STUB"`` as ``stub``.
    """

    def __init__(
        self,
        base_class: type[T] | None = None,
        *,
        registry_setting: str = "",
        create_only: bool = False,
        **kwargs: Any,
    ) -> None:
        """Bind the implementation base and build the enum from the registry keys."""

        if base_class is not None and not isinstance(base_class, type):
            raise ImproperlyConfigured("ImplClassField base_class must be a type.")
        if base_class is not None and registry_setting:
            raise ImproperlyConfigured("ImplClassField registry_setting is only for historical migration fields.")
        self.base_class = base_class
        self.registry_setting = base_class.registry_setting if base_class is not None else registry_setting
        self.create_only = create_only
        self._historical_default = kwargs.get("default")
        kwargs.setdefault("max_length", 100)
        super().__init__(choices_enum=self._build_enum(), **kwargs)

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        """Emit a plain varchar column and rebuild the enum from settings on reconstruct."""

        name, path, args, kwargs = super().deconstruct()
        kwargs.pop("choices", None)
        kwargs["registry_setting"] = self.registry_setting
        if self.create_only:
            kwargs["create_only"] = True
        return name, path, args, kwargs

    def check(self, **kwargs: Any) -> list[checks.CheckMessage]:
        """Validate this selector and every entry of its bound implementation mapping."""

        errors = super().check(**kwargs)
        if not isinstance(self.base_class, type):
            errors.append(
                checks.Error(
                    "ImplClassField requires a base_class type.",
                    hint="Pass the implementation base as the first argument.",
                    obj=self,
                    id="angee.E001",
                )
            )
        if not self.registry_setting:
            errors.append(
                checks.Error(
                    "ImplClassField requires registry_setting naming the key->path mapping.",
                    obj=self,
                    id="angee.E002",
                )
            )
        elif isinstance(self.base_class, type):
            errors.extend(check_impl_registry(self.base_class, obj=self))
        return errors

    def contribute_to_class(
        self,
        cls: type[models.Model],
        name: str,
        private_only: bool = False,
    ) -> None:
        """Bind a native get_<field>_impl accessor while Django builds the model."""
        super().contribute_to_class(cls, name, private_only=private_only)
        accessor = f"get_{self.name}_impl"
        if accessor in cls.__dict__:
            raise ImproperlyConfigured(f"{cls.__name__}.{accessor} collides with implementation field {name!r}.")
        setattr(cls, accessor, partialmethod(_resolve_bound_implementation, field=self))

    refuses_unknown_keys = True
    """Whether writing the column refuses a key outside this field's choices.

    A history copy records the key its live row saved, so its owner turns this off.
    """

    def has_key(self, value: Any) -> bool:
        """Whether ``value`` names one of this field's choices."""

        return self.key_for(value) in {member.value for member in self.choices_enum}

    def refuses(self, value: Any) -> bool:
        """Whether writing ``value`` is refused: a key the choices do not name (``HeldValueMixin``).

        A row that stores such a key keeps it through an update that leaves it
        (``HeldValueMixin.holds``), answered from the key the row was loaded with
        where the row remembers it (``ImplDefaultsMixin.loaded_value``).
        """

        return value not in self.empty_values and not self.has_key(value)

    def invalid_key(self, value: Any) -> ValidationError:
        """The field's plain refusal of ``value``, naming the key and nothing internal."""

        return ValidationError(self.error_messages["invalid_choice"], code="invalid_choice", params={"value": value})

    def refuses_change(self, value: Any, held: Any) -> bool:
        """Whether an update writing ``value`` over ``held``, the key its stored row holds, is refused.

        Only a ``create_only`` selector refuses, and only a change off a key its
        choices name: a key they no longer name (or none) may move, once, to
        another (a repair), which the write itself still refuses unless the
        choices name the new key (:meth:`get_db_prep_save`).
        """

        return self.create_only and value != held and self.has_key(held)

    def create_only_refusal(self) -> ValidationError:
        """The field's refusal of a change :meth:`refuses_change` refuses."""

        return ValidationError("Implementation selection is create-only.", code="create_only")

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Refuse an update writing a ``create_only`` selector off the key its stored row holds.

        The held key is the one the row was loaded with where it remembers it
        (``ImplDefaultsMixin``), else the stored column, read once for the save
        (``HeldValueMixin.held_value``); a row no update finds (an insert through
        Django's update path) holds none. A key the row holds and keeps writes as
        the column itself (``HeldValueMixin.pre_save``), changing nothing.
        """

        value = super().pre_save(model_instance, add)
        if (
            self.create_only and not add and model_instance.pk is not None and not hasattr(value, "as_sql")
            and self.refuses_change(value, self.held_value(model_instance))
        ):
            raise ValidationError({self.name: self.create_only_refusal()})
        return value

    def to_python(self, value: Any) -> Any:
        """Convert an input value as the enum field does, refusing a key outside the choices with the plain message.

        Input reaches the field here: ``full_clean``, a model form, a
        deserialized fixture, a source statement's members. Loading and lookups
        do not (:meth:`from_db_value`, :meth:`get_prep_value`).
        """

        if value not in self.empty_values and not self.has_key(value):
            raise self.invalid_key(value)
        return super().to_python(value)

    def from_db_value(self, value: Any, expression: Any, connection: Any) -> Any:
        """Load a stored key as its member, or as the stored text once the choices no longer name it."""

        if value in self.empty_values:
            return None
        try:
            return self.choices_enum(value)
        except ValueError:
            return value

    def get_prep_value(self, value: Any) -> Any:
        """Prepare a value as its canonical key (:meth:`key_for`): the member where the choices name it, else its text.

        ``" base "`` and the member's name ``"BASE"`` both prepare as ``base``,
        so a filter finds the rows that store a key whichever spelling it is
        given, and one on a key the choices no longer name finds those rows too;
        :meth:`get_db_prep_save` refuses to write either such a key or a
        spelling other than the registry's. Input keeps :meth:`to_python`'s
        stricter conversion.
        """

        if value in self.empty_values:
            return super().get_prep_value(value)
        key = self.key_for(models.Field.get_prep_value(self, value))
        return self.choices_enum(key) if self.has_key(key) else key

    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        """Refuse writing anything but a key the choices name, spelled as the registry spells it.

        That holds for every value the field prepares: a plain value in an
        insert, an update, ``QuerySet.update`` or ``bulk_update``, and a
        ``Value``'s literal, top-level or typed as this field. ``" local "`` and
        the member's name ``"LOCAL"`` are refused as any unknown key is, though
        a lookup reads them as ``local`` (:meth:`get_prep_value`). Any other
        expression (``F``, ``Subquery``, ``Cast``, ``Case``, or a ``Value``
        inside one) is not checked: it writes what it computes. The write runs
        after the save's REBAC gates, so a caller who may not save the row gets
        that refusal. A stored row saves a key its choices name, even once the
        registry dropped it; a save that leaves the column out writes nothing
        here, and an update writes back the key its row holds as the column itself
        (``HeldValueMixin.pre_save``). A history copy and a historical migration field write a key
        the choices no longer name (the one their row stored), but they refuse
        another spelling of a key the choices name as every field does.
        """

        written = value.value if isinstance(value, models.Value) else value
        spelled = written.value if isinstance(written, Enum) else written
        if (
            not hasattr(written, "as_sql")
            and written not in self.empty_values
            and spelled not in tuple(member.value for member in self.choices_enum)
            and (self.has_key(spelled) or (self.refuses_unknown_keys and self.base_class is not None))
        ):
            raise ValidationError({self.name: self.invalid_key(written)})
        return super().get_db_prep_save(value, connection)

    def resolve_class(self, key: Any, *, default: str | None = None) -> type[T]:
        """Return the impl class the configured mapping binds to ``key``.

        A key the mapping does not bind raises ``ImproperlyConfigured`` naming
        this field, the key and the registry's setting, where the class is
        needed: never at load.
        """

        if self.base_class is None:
            raise ImproperlyConfigured("Historical implementation fields do not resolve runtime classes.")
        selected = self.key_for(key if key is not None else default)
        if not selected and default is not None:
            selected = self.key_for(default)
        return resolve_impl_class(self.base_class, selected, owner=str(self))

    def registered_keys(self) -> tuple[str, ...]:
        """Return this field's configured implementation keys in deterministic order."""

        return tuple(sorted(impl_registry(self.registry_setting)))

    def resolve_for(self, instance: models.Model, *, default: str | None = None) -> type[T]:
        """Return the impl class selected by this field on ``instance``."""

        return self.resolve_class(getattr(instance, self.attname), default=default)

    def key_for(self, value: Any) -> str:
        """Return the canonical registry key for a stored/input enum-ish value."""

        if value in (None, ""):
            return ""
        member = enum_member_for(cast(Any, self.choices_enum), value)
        if member is not None:
            return str(member.value)
        return str(value.value if isinstance(value, Enum) else value).strip()

    def _build_enum(self) -> type[models.TextChoices]:
        """Return a ``TextChoices`` enum over the registered keys, in deterministic order."""

        if self.base_class is None:
            # Migration-state fields retain their serialized setting, even after
            # the active base and its setting have changed or been retired.
            try:
                keys = tuple(sorted(impl_registry(self.registry_setting)))
            except AttributeError:
                # Django's retained migration state outlives retired addon settings.
                keys = ()
            if not keys:
                default = self._historical_default
                keys = (default if isinstance(default, str) and default else "historical",)
            return _impl_choices_enum(self.registry_setting, keys)
        return impl_choices_enum(self.base_class)


def _resolve_bound_implementation[T: RegistryBase](
    instance: models.Model,
    *,
    field: ImplClassField[T],
    default: str | None = None,
) -> type[T]:
    return field.resolve_for(instance, default=default)


def impl_choices_enum(base_class: type[RegistryBase]) -> type[models.TextChoices]:
    """Return the shared native enum for the current non-empty registry key set."""

    registry_setting = base_class.registry_setting
    keys = tuple(sorted(impl_registry(registry_setting)))
    if not keys:
        raise ImproperlyConfigured(
            f"Implementation registry settings.{registry_setting} is empty; "
            "at least one implementation is required to build its enum."
        )
    return _impl_choices_enum(registry_setting, keys)


@cache
def _impl_choices_enum(registry_setting: str, keys: tuple[str, ...]) -> type[models.TextChoices]:
    """Share enum identity across projections while settings changes select new keys.

    The enum is built at runtime, so no module holds it by name, as one holds a
    ``TextChoices`` whose members pickle by reference. Each member pickles
    instead, through :func:`copyreg.pickle`, as its registry, key set and value
    (:func:`_impl_choice`), and unpickles without reading settings, as that very
    member in any process with the same key set. A queryset, a loaded row, or a
    compiled permission statement holding an implementation key then pickles too.

    A process whose registry holds other keys unpickles a member of an enum over
    the pickling process's keys: it equals and hashes as its key, and the field
    takes it as that key's text. A key its choices name becomes the current
    member; any other filters as its text and is refused as input or as a write.
    A pickler with a private ``dispatch_table`` that leaves out copyreg's does
    not see the reduction and refuses the member.
    """

    core = registry_setting.removeprefix("ANGEE_").removesuffix("_CLASSES")
    camel = "".join(part.capitalize() for part in core.split("_") if part)
    members = [(key.upper(), (key, key)) for key in keys]
    enum = models.TextChoices(f"{camel or 'Impl'}Impl", members)
    copyreg.pickle(enum, lambda member: (_impl_choice, (registry_setting, keys, member.value)))
    return enum


def _impl_choice(registry_setting: str, keys: tuple[str, ...], value: str) -> models.TextChoices:
    """Return the member ``value`` of the enum over ``keys``: how an implementation key unpickles.

    Every stored pickle of a key names this function by its dotted path, and
    cache entries outlive a deploy: keep the name, or leave an alias when it moves.
    """

    return _impl_choices_enum(registry_setting, keys)(value)
