"""Write-once identities and system-owned rows."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from copy import copy
from typing import Any, ClassVar, Self

from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from django.db.models.expressions import Combinable
from django.db.models.signals import class_prepared, pre_delete
from django.dispatch import receiver
from rebac import RebacMixin
from rebac.actors import current_sudo_reason, is_sudo
from rebac.managers import RebacQuerySet

from angee.base.querysets import GuardedWrites, UnscopedGuardedQuerySet


def system_reason(writer: Any) -> str | None:
    """Pinned actors take precedence over ambient elevation."""

    if isinstance(writer, (RebacMixin, RebacQuerySet)):
        if not writer.effective_actor()[1]:
            return None
        if writer.is_sudo():
            return writer._rebac_sudo_reason
    return current_sudo_reason() if is_sudo() else None


class _GuardedModel(models.Model):
    _angee_base: ClassVar[models.Manager[Self]] = UnscopedGuardedQuerySet.as_manager()

    class Meta:
        abstract = True
        base_manager_name = "_angee_base"

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        for manager in (cls._default_manager, cls._base_manager):
            if not cls._meta.abstract and not isinstance(manager.get_queryset(), GuardedWrites):
                errors.append(checks.Error(
                    f"{manager} must preserve guarded writes.", obj=cls, id="angee.E048",
                ))
        return errors

    def save(self, **kwargs: Any) -> None:
        """Check the committed state on the writer's database, including explicit-key inserts."""

        allowed = self.__dict__.pop("_allowed_immutable_fields", ())
        fields = kwargs.get("update_fields")
        if fields is not None:
            fields = kwargs["update_fields"] = set(fields)
        reason = system_reason(self)
        locked = isinstance(self, RowLockMixin) and reason is None
        protected = self.protected_fields(fields, reason, allowed) if isinstance(self, ImmutableFieldsMixin) else {}
        if not (protected or locked) or (fields is not None and not fields):
            return super().save(**kwargs)

        using = kwargs["using"] = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            previous = None
            if self.pk is not None and not kwargs.get("force_insert"):
                previous = type(self)._base_manager.using(using).select_for_update().filter(pk=self.pk).first()
            if previous is None and not kwargs.get("force_insert") and self._state.adding:
                kwargs["force_insert"] = True
            if previous is not None and protected:
                self.validate_immutable(previous, protected)
            if locked:
                candidate = self
                if previous is not None and fields is not None:
                    candidate = copy(previous)
                    for name in fields:
                        field = self._meta.get_field(name)
                        setattr(candidate, field.attname, field.value_from_object(self))
                candidate.validate_row_lock(previous.row_lock() if previous is not None else None)
            expressions = locked and any(isinstance(value, Combinable) for value in vars(self).values())
            super().save(**kwargs)
            if expressions:
                saved = type(self)._base_manager.using(using).get(pk=self.pk)
                saved.validate_row_lock(previous.row_lock() if previous is not None else None)


class ImmutableFieldsMixin(_GuardedModel):
    """Reserve write-once fields for one named save. Binding moves require their own verb."""

    immutable_fields: ClassVar[tuple[str, ...]] = ()
    binding_fields: ClassVar[tuple[str, ...]] = ()
    binding_move_reasons: ClassVar[tuple[str, ...]] = ()
    _allowed_immutable_fields: frozenset[str] = frozenset()

    class Meta:
        abstract = True

    def allow_immutable_save(self, *field_names: str) -> None:
        names = (self._meta.get_field(name).attname for name in field_names)
        self._allowed_immutable_fields = self._allowed_immutable_fields.union(names)

    @classmethod
    def protected_fields(
        cls, fields: Collection[str] | None, reason: str | None, allowed: Collection[str] = (),
    ) -> dict[str, str]:
        errors = {}
        for base in cls.__mro__:
            for name in vars(base).get("immutable_fields", ()):
                field = cls._meta.get_field(name)
                if field.attname not in allowed:
                    errors[field.name] = "This identity or receipt is immutable."
            if reason not in cls.binding_move_reasons:
                for name in vars(base).get("binding_fields", ()):
                    field = cls._meta.get_field(name)
                    errors[field.name] = "This binding changes only through its declared move verb."
        if fields is None:
            return errors
        return {
            name: msg for name, msg in errors.items()
            if name in fields or cls._meta.get_field(name).attname in fields
        }

    def validate_immutable(self, previous: Self, protected: Mapping[str, str]) -> None:
        errors = {}
        for name, message in protected.items():
            field = self._meta.get_field(name)
            if field.value_from_object(self) != field.value_from_object(previous):
                errors[name] = message
        if errors:
            raise ValidationError(errors)


class RowLockMixin(_GuardedModel):
    """Declare system-owned fields and validate proposed changes against persisted values."""

    row_lock_cascade_parent: ClassVar[str | None] = None
    locked_rows_label: ClassVar[str | None] = None

    class Meta:
        abstract = True

    def locked_fields(self) -> tuple[str, ...]:
        """Return the fields this row's loaded state locks; empty when the row is unlocked."""

        return ()

    def row_lock(self) -> dict[str, Any]:
        """Return this row's locked fields with their current values."""

        return {name: self._lock_field(name).value_from_object(self) for name in self.locked_fields()}

    def _lock_field(self, name: str) -> models.Field[Any, Any]:
        field = self._meta.get_field(name)
        if not isinstance(field, models.Field):
            raise ImproperlyConfigured(f"{self._meta.label}.{name} must be a stored field to be locked.")
        return field

    def validate_row_lock(self, previous: Mapping[str, Any] | None) -> None:
        """Refuse this state as a user write over ``previous``, the row's persisted :meth:`row_lock`.

        ``previous`` is ``None`` (or empty) for a new or unlocked row, which a
        user write must not turn into a system row.
        """

        label = self._locked_rows_label()
        if previous:
            changed = {}
            for name, value in previous.items():
                field = self._lock_field(name)
                if field.value_from_object(self) != value:
                    changed[name] = f"The {field.verbose_name} of {label.lower()} cannot change."
            if changed:
                raise ValidationError(changed)
            return
        if locked := self.locked_fields():
            raise ValidationError(dict.fromkeys(locked, f"{label} are system-provisioned."))

    def validate_row_delete(self) -> None:
        """Refuse deleting this system row as a user write."""

        if self.locked_fields():
            raise ValidationError(f"{self._locked_rows_label()} cannot be deleted.")

    def _locked_rows_label(self) -> str:
        """Return the plural phrase naming this model's system rows."""

        return self.locked_rows_label or f"System {self._meta.verbose_name_plural}"


def _guard_delete(sender: type[RowLockMixin], instance: RowLockMixin, origin: Any, using: str, **kwargs: Any) -> None:
    """Check persisted values even when a caller changed its local copy before deletion."""

    if system_reason(origin) is not None:
        return
    row = sender._base_manager.using(using).select_for_update().filter(pk=instance.pk).first()
    if row is None:
        return
    if row.row_lock_cascade_parent:
        field = row._meta.get_field(row.row_lock_cascade_parent)
        if not isinstance(field, models.ForeignKey):
            raise ImproperlyConfigured("The row-lock cascade owner must be a foreign key.")
        parent = field.related_model
        key = field.value_from_object(row)
        if isinstance(origin, parent) and field.target_field.value_from_object(origin) == key:
            return
        if isinstance(origin, models.QuerySet) and origin.model is parent:
            if origin.using(using).filter(**{field.target_field.name: key}).exists():
                return
    row.validate_row_delete()


@receiver(class_prepared)
def _connect_row_lock(sender: type[models.Model], **kwargs: Any) -> None:
    if issubclass(sender, RowLockMixin):
        pre_delete.connect(_guard_delete, sender=sender)
