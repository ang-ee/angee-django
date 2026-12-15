"""Model-owned seeding, configuration and selector changes."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import nullcontext
from copy import deepcopy
from typing import TYPE_CHECKING, Any, ClassVar, Self

from django.core import checks
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models, transaction
from django.db.models.fields.reverse_related import ForeignObjectRel
from rebac import system_context

from angee.base.fields.held import HeldValueMixin
from angee.base.fields.implementation import ImplClassField, implementation_fields
from angee.base.implementations import ImplBase
from angee.base.models.identity import public_id_of
from angee.base.permissions import require_rebac_queryset
from angee.base.querysets import row_lock_queryset

if TYPE_CHECKING:
    from django.db.models.fetch_modes import FetchMode


class ImplDefaultsMixin(models.Model):
    """Seed absent fields on insert and normalize the selected implementation's config."""

    class Meta:
        abstract = True

    impl_config_field: ClassVar[str] = "config"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._loaded_values: dict[str, Any] = {}
        self._impl_provided_fields = set(kwargs)
        self._impl_provided_fields.update(field.attname for field in self._meta.concrete_fields[:len(args)])
        super().__init__(*args, **kwargs)

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        typed_fields: list[str] = []
        for field in implementation_fields(cls):
            try:
                typed = any(
                    issubclass(impl, ImplBase) and impl.config_model is not None
                    for _, impl in field.registered_classes()
                )
            except (ImportError, ImproperlyConfigured):
                continue
            if typed:
                typed_fields.append(field.name)
        if typed_fields:
            try:
                cls._config_field()
            except FieldDoesNotExist as error:
                errors.append(checks.Error(str(error), obj=cls, id="angee.E046"))
        if len(typed_fields) > 1:
            errors.append(checks.Error(
                f"{cls._meta.label} has multiple typed config selectors: {', '.join(typed_fields)}.",
                hint="One implementation selector owns the model's config JSON column.",
                obj=cls,
                id="angee.E047",
            ))
        return errors

    @classmethod
    def from_db(
        cls, db: str | None, field_names: Collection[str], values: Collection[Any],
        *, fetch_mode: FetchMode | None = None,
    ) -> Self:
        instance = super().from_db(db, field_names, values, fetch_mode=fetch_mode)
        instance._remember_values(dict(zip(field_names, values, strict=True)))
        return instance

    def refresh_from_db(
        self, using: str | None = None, fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet[Any] | None = None,
    ) -> None:
        names = None if fields is None else set(fields)
        selected = names
        if names is None and from_queryset is not None and not self.get_deferred_fields():
            mask = from_queryset.query.get_select_mask()
            if mask:
                selected = {field.attname for field in mask if isinstance(field, models.Field)}
        super().refresh_from_db(using=using, fields=names, from_queryset=from_queryset)
        self._remember_values(vars(self), selected)

    def loaded_value(self, field: models.Field) -> Any:
        """Give held fields their original value without a database read."""

        return self._loaded_values.get(field.attname)

    def _remember_values(self, values: Mapping[str, Any], fields: Collection[str] | None = None) -> None:
        for field in self._meta.concrete_fields:
            if (
                isinstance(field, HeldValueMixin)
                and field.attname in values
                and (fields is None or field.attname in fields or field.name in fields)
            ):
                self._loaded_values[field.attname] = values[field.attname]

    def mark_impl_provided_fields(self, field_names: Iterable[str]) -> None:
        """Record assignments made by a structured writer after construction."""

        self._impl_provided_fields.update(field_names)

    def prepare_impl_defaults(self) -> None:
        if not self._state.adding:
            return
        for field in implementation_fields(type(self)):
            selection = getattr(self, field.attname)
            if not selection:
                continue
            key = field.key_for(selection)
            setattr(self, field.attname, key)
            if field.has_key(key):
                impl = field.resolve_class(key)
                if issubclass(impl, ImplBase):
                    self.materialize_impl_defaults(impl, provided=frozenset(self._impl_provided_fields))

    def clean_fields(self, exclude: Collection[str] | None = None) -> None:
        """Report invalid selector inputs before validating fields they would default."""

        errors = {}
        for field in implementation_fields(type(self)):
            if exclude is not None and field.name in exclude:
                continue
            value = getattr(self, field.attname)
            if field.refuses(value) and not field.holds(self, value):
                errors[field.name] = field.invalid_key(value)
        if errors:
            raise ValidationError(errors)
        super().clean_fields(exclude)

    def save(
        self, *, force_insert: bool | tuple[type[models.Model], ...] = False, force_update: bool = False,
        using: str | None = None, update_fields: Iterable[str] | None = None,
    ) -> None:
        """Apply the selected implementation and persist through the native save path."""

        fields = None if update_fields is None else frozenset(update_fields)
        selected = tuple(implementation_fields(type(self)))
        if not selected or fields == frozenset():
            super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=fields)
            return

        self.prepare_impl_defaults()
        alias = using or self._state.db
        config_written = self._writes_config(fields)
        guard = self.pk is not None and not force_insert and any(
            field.refuses(self.loaded_value(field))
            or field.refuses(vars(self).get(field.attname))
            or field.create_only and field.attname not in self._loaded_values and self._writes(field, fields)
            or config_written and field.attname not in vars(self)
            for field in selected
        )
        with transaction.atomic(using=alias) if guard else nullcontext():
            if not force_insert:
                for field, old_key in self.validate_impl_keys(update_fields=fields, using=alias):
                    self._repair_config(field, old_key, fields=fields, using=alias)
            self.validate_impl_configs(update_fields=fields, using=alias)
            super().save(force_insert=force_insert, force_update=force_update, using=using, update_fields=fields)
        self._remember_values(vars(self), fields)

    def _writes(self, field: models.Field, fields: Collection[str] | None) -> bool:
        if fields is not None:
            return field.name in fields or field.attname in fields
        return field.attname in vars(self)

    def _writes_config(self, fields: Collection[str] | None) -> bool:
        if fields is not None:
            return self.impl_config_field in fields
        return self.impl_config_field in vars(self)

    def validate_impl_keys(
        self, *, update_fields: Collection[str] | None = None, using: str | None = None,
    ) -> list[tuple[ImplClassField[Any], Any]]:
        """Refuse changes to a create-only selection unless its loaded key was retired."""

        if self.pk is None:
            return []
        fields = [
            field for field in implementation_fields(type(self))
            if field.create_only and self._writes(field, update_fields)
        ]
        missing = [field.attname for field in fields if field.attname not in self._loaded_values]
        if missing:
            stored = self._stored(*missing, using=using)
            if stored is None:
                if self._state.adding:
                    return []
                raise ValidationError({"__all__": "Stored implementation selection could not be verified."})
            self._remember_values(dict(zip(missing, stored, strict=True)))

        repairs = []
        for field in fields:
            loaded = self.loaded_value(field)
            value = getattr(self, field.attname)
            if loaded == value:
                continue
            if not field.refuses(loaded):
                raise ValidationError({field.name: "Implementation selection is create-only."})
            if field.refuses(value) or not value:
                raise ValidationError({field.name: field.invalid_key(value)})
            repairs.append((field, loaded))
        return repairs

    @classmethod
    def _config_field(cls) -> models.JSONField:
        field = cls._meta.get_field(cls.impl_config_field)
        if not isinstance(field, models.JSONField) or not field.concrete:
            raise FieldDoesNotExist(f"{cls._meta.label}.{cls.impl_config_field} must be a concrete JSONField.")
        return field

    @classmethod
    def _optional_config_field(cls) -> models.JSONField | None:
        try:
            return cls._config_field()
        except FieldDoesNotExist:
            return None

    def impl_config_error(self, error: ValidationError) -> ValidationError:
        """Report config errors against the row's declared JSON column."""

        name = self.impl_config_field
        if name == "config":
            return error
        if not hasattr(error, "error_dict"):
            return ValidationError({name: error.error_list})
        return ValidationError({
            name + key.removeprefix("config") if key == "config" or key.startswith("config.") else key: issues
            for key, issues in error.error_dict.items()
        })

    def apply_config_patch(self, patch: object) -> set[str]:
        """Apply top-level config changes and return the changed column name."""

        field = self._config_field()
        if not isinstance(patch, Mapping):
            raise ValidationError({field.name: "Config patch must be an object."})
        current = field.value_from_object(self) or {}
        merged = {key: value for key, value in current.items() if key not in patch}
        merged.update((key, value) for key, value in patch.items() if value is not None)
        if merged == current:
            return set()
        field.save_form_data(self, merged)
        return {field.name}

    def validate_impl_configs(
        self, *, update_fields: Collection[str] | None = None, using: str | None = None,
    ) -> None:
        """Normalize config through the selected class while preserving untouched columns."""

        if not self._state.adding and not self._writes_config(update_fields):
            return
        for field in implementation_fields(type(self)):
            key = getattr(self, field.attname)
            if not key:
                continue
            if field.refuses(key):
                if not self._state.adding:
                    if not field.holds(self, key):
                        raise ValidationError({field.name: field.invalid_key(key)})
                    self._check_held_config(field, key, using=using)
                continue
            impl = field.resolve_class(key)
            if issubclass(impl, ImplBase) and impl.config_model is not None:
                config = self._config_field()
                try:
                    value = impl.normalize_config(config.value_from_object(self))
                except ValidationError as error:
                    raise self.impl_config_error(error) from None
                config.save_form_data(self, value)

    def _stored(self, *attnames: str, using: str | None = None, lock: bool = False) -> tuple[Any, ...] | None:
        rows = row_lock_queryset(type(self)) if lock else type(self)._base_manager.all()
        with system_context(reason="base.impl.stored_row"):
            return rows.using(using or self._state.db).filter(pk=self.pk).values_list(*attnames).first()

    def _check_held_config(self, field: ImplClassField[Any], key: Any, *, using: str | None) -> None:
        config = self._optional_config_field()
        if config is None:
            return
        connection = transaction.get_connection(using or self._state.db)
        row = self._stored(field.attname, config.attname, using=using, lock=connection.in_atomic_block)
        if row is None or row[1] == config.value_from_object(self):
            return
        if row[0] != key:
            raise ValidationError(
                "This record changed after it was loaded. Load it again, then make the change again.", code="stale",
            )
        raise ValidationError({
            config.name: f"The configuration cannot change while the {field.verbose_name} is not registered.",
        })

    def _repair_config(
        self, field: ImplClassField[Any], old_key: Any, *, fields: Collection[str] | None, using: str | None,
    ) -> None:
        config = self._optional_config_field()
        columns = (field.attname, config.attname) if config is not None else (field.attname,)
        stored = self._stored(*columns, lock=True, using=using)
        if stored is None or stored[0] != old_key:
            raise ValidationError({field.name: "Implementation selection is create-only."})
        impl = field.resolve_for(self)
        if config is None or not issubclass(impl, ImplBase):
            return
        if fields is not None and config.name not in fields:
            if impl.config_model is not None:
                raise ValidationError({config.name: (
                    f"A save that changes the {field.verbose_name} with update_fields must name {config.name} too."
                )})
            return
        if vars(self).get(config.attname, stored[1]) == stored[1]:
            config.save_form_data(self, impl.carried_config(stored[1]))

    def repair_impl_defaults(self, field_name: str) -> dict[str, dict[str, Any]]:
        """Return the configuration each registered repair would carry forward."""

        field = self._meta.get_field(field_name)
        if not isinstance(field, ImplClassField) or not field.create_only:
            raise ValidationError({field_name: f"{field_name} is not create-only, so it has no repair."})
        config = self._optional_config_field()
        columns = (field.attname, config.attname) if config is not None else (field.attname,)
        stored = self._stored(*columns)
        if stored is None or not field.refuses(stored[0]):
            raise ValidationError({field.name: "Implementation selection is create-only."})
        if config is None:
            return {key: {} for key in field.registered_keys()}
        return {
            key: {config.name: impl.carried_config(stored[1]) if issubclass(impl, ImplBase) else stored[1]}
            for key, impl in field.registered_classes()
        }

    def materialize_impl_defaults(
        self, impl: type[ImplBase], *, provided: frozenset[str] = frozenset(),
    ) -> set[str]:
        """Fill unsupplied fields, resolving foreign-key defaults against named catalogue rows."""

        changed: set[str] = set()
        for name, value in impl.effective_defaults().items():
            if name == "config":
                name = self.impl_config_field
            try:
                field = self._meta.get_field(name)
            except FieldDoesNotExist:
                continue
            if not isinstance(field, models.Field) or name in provided or field.attname in provided:
                continue
            previous = getattr(self, field.attname)
            targets = _relation_default_queryset(field, value, querysets=lambda model: model._base_manager.all())
            if targets is not None:
                with system_context(reason="base.impl.materialize_fk"):
                    target = targets.first()
                if target is None:
                    raise ImproperlyConfigured(
                        f"{self._meta.label}.{field.name} default references "
                        f"{targets.model._meta.label} slug {value!r}, but no row exists. Load the resource catalogue."
                    )
                setattr(self, name, target)
            else:
                setattr(self, name, deepcopy(value))
            if previous != getattr(self, field.attname):
                changed.add(field.attname)
        return changed


def _relation_default_queryset(
    field: models.Field[Any, Any] | ForeignObjectRel,
    value: Any,
    *,
    querysets: Callable[[type[models.Model]], models.QuerySet[Any]],
) -> models.QuerySet[Any] | None:
    if isinstance(field, models.ForeignKey) and isinstance(value, str):
        related = field.related_model
        related._meta.get_field("slug")
        return querysets(related).filter(slug=value)
    return None


def readable_impl_defaults(model: type[models.Model], defaults: Mapping[str, Any]) -> dict[str, Any]:
    """Project defaults through the actor's related-row visibility."""

    result = {}
    for name, value in defaults.items():
        try:
            field = model._meta.get_field(name)
        except FieldDoesNotExist:
            result[name] = value
            continue
        targets = _relation_default_queryset(field, value, querysets=lambda related: require_rebac_queryset(related).scoped())
        if targets is None:
            result[name] = value
        elif (target := targets.first()) is not None:
            result[name] = public_id_of(target)
    return result
