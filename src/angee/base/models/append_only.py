"""Retained history admits inserts and reserves cleanup for its domain owner."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from contextvars import ContextVar
from typing import Any, ClassVar, Self

from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models
from django.db.models.signals import class_prepared, pre_delete
from django.dispatch import receiver

from angee.base.managers import AngeeManager
from angee.base.models.locks import ImmutableFieldsMixin, system_reason
from angee.base.querysets import AngeeQuerySet, UnscopedGuardedQuerySet

_cleanup = ContextVar[type[models.Model] | None]("retained_cleanup", default=None)
_admitted = ContextVar[models.Model | None]("retained_insert", default=None)


class _AppendWrites[T: models.Model](models.QuerySet[T]):
    """Owner operations skip only the retention guard, preserving downstream permissions."""

    def update(self, **kwargs: Any) -> int:
        raise ValidationError(f"{self.model._meta.label} rows cannot be edited.")

    def bulk_update(self, objs: Iterable[T], fields: Iterable[str], batch_size: int | None = None) -> int:
        raise ValidationError(f"{self.model._meta.label} rows cannot be edited.")

    def owner_update(self, **kwargs: Any) -> int:
        return super().update(**kwargs)

    def validate_insert(self) -> None:
        """The domain may close generic admission."""

    def bulk_create(
        self, objs: Iterable[T], batch_size: int | None = None, ignore_conflicts: bool = False,
        update_conflicts: bool = False, update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[T]:
        if ignore_conflicts or update_conflicts:
            raise ValidationError(f"{self.model._meta.label} requires plain inserts.")
        self.validate_insert()
        return self.owner_bulk_create(objs, batch_size=batch_size)

    def owner_bulk_create(self, objs: Iterable[T], *, batch_size: int | None = None) -> list[T]:
        return super().bulk_create(objs, batch_size=batch_size)

    def delete(self) -> tuple[int, dict[str, int]]:
        raise ValidationError(f"{self.model._meta.label} rows cannot be deleted.")

    def _raw_delete(self, using: str) -> int:
        raise ValidationError(f"{self.model._meta.label} rows require owner cleanup.")

    def owner_delete(self) -> tuple[int, dict[str, int]]:
        with _cleanup.set(self.model):
            return super().delete()


class AppendOnlyQuerySet[T: models.Model](_AppendWrites[T], AngeeQuerySet[T]):
    """Permission-scoped collection of retained results."""


class AppendOnlyBaseQuerySet[T: models.Model](_AppendWrites[T], UnscopedGuardedQuerySet[T]):
    """Keep admission on unfiltered inserts, including Django's base manager."""

    def validate_insert(self) -> None:
        _admit(self.model, self.db)


def _admit(model: type[models.Model], using: str | None) -> None:
    rows = model._default_manager.db_manager(using).get_queryset()
    if not isinstance(rows, AppendOnlyQuerySet):
        raise ImproperlyConfigured(f"{model._meta.label} requires AppendOnlyQuerySet.")
    rows.validate_insert()


class AppendOnlyModel(ImmutableFieldsMixin):
    """Owner verbs are responsible for validating the admitted row or cleanup selection."""

    objects: ClassVar[models.Manager[Self]] = AngeeManager.from_queryset(AppendOnlyQuerySet)()
    _angee_base: ClassVar[models.Manager[Self]] = AppendOnlyBaseQuerySet.as_manager()

    class Meta:
        abstract = True
        base_manager_name = "_angee_base"

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        if not cls._meta.abstract and (
            not isinstance(cls._default_manager.get_queryset(), AppendOnlyQuerySet)
            or not isinstance(cls._base_manager.get_queryset(), AppendOnlyBaseQuerySet)
        ):
            errors.append(checks.Error(
                f"{cls._meta.label} requires append-only default and base managers.", obj=cls, id="angee.E034",
            ))
        return errors

    def save(self, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(f"{self._meta.label} rows cannot be edited.")
        kwargs["force_insert"] = True
        super().save(**kwargs)

    def _owner_insert(self, **kwargs: Any) -> None:
        with _admitted.set(self):
            kwargs["force_insert"] = True
            super().save(**kwargs)

    def save_base(
        self, raw: bool = False, force_insert: bool | tuple = False, force_update: bool = False,
        using: str | None = None, update_fields: Iterable[str] | None = None,
    ) -> None:
        """Keep native saves insert-only, including for elevated recording verbs."""

        if not self._state.adding or force_update or update_fields is not None:
            fields = None if update_fields is None else set(update_fields)
            protected = self.protected_fields(fields, system_reason(self))
            raise ValidationError(protected or f"{self._meta.label} rows cannot be edited.")
        if _admitted.get() is not self:
            _admit(type(self), using)
        super().save_base(raw=raw, force_insert=True, using=using)

    def delete(self, **kwargs: Any) -> tuple[int, dict[str, int]]:
        raise ValidationError(f"{self._meta.label} rows cannot be deleted.")

    def _owner_delete(self, **kwargs: Any) -> tuple[int, dict[str, int]]:
        with _cleanup.set(type(self)):
            return super().delete(**kwargs)


def _retain(sender: type[models.Model], origin: Any, **kwargs: Any) -> None:
    root = origin.model if isinstance(origin, models.QuerySet) else type(origin)
    if root is not sender or _cleanup.get() is not sender:
        raise ValidationError(f"{sender._meta.label} rows require owner cleanup.")


@receiver(class_prepared)
def _connect_retention(sender: type[models.Model], **kwargs: Any) -> None:
    if issubclass(sender, AppendOnlyModel):
        pre_delete.connect(_retain, sender=sender)
