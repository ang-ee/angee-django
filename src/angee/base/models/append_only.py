"""Write admission for retained rows and their querysets."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, ClassVar, Self, TypeVar

from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models

from angee.base.managers import AngeeManager
from angee.base.querysets import AngeeQuerySet, AngeeUnscopedQuerySet, ClosedUpdateQuerySet, OwnerDeleteQuerySet

_ModelT = TypeVar("_ModelT", bound=models.Model)


class _AppendOnlyWritesMixin(ClosedUpdateQuerySet[_ModelT], OwnerDeleteQuerySet[_ModelT]):
    """Share collection-write guards between scoped and structural managers."""

    def validate_insert(self) -> None:
        """Allow a domain to reserve insert authority for its writer."""

    def bulk_create(
        self,
        objs: Iterable[_ModelT],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[_ModelT]:
        if update_conflicts or ignore_conflicts:
            raise self.immutable_error("bulk_create")
        self.validate_insert()
        return self._owner_bulk_create(objs, batch_size=batch_size)

    def _owner_bulk_create(self, objs: Iterable[_ModelT], *, batch_size: int | None = None) -> list[_ModelT]:
        """Insert a domain-admitted batch through the remaining ORM write hooks."""

        return super().bulk_create(objs, batch_size=batch_size)

    def delete(self) -> tuple[int, dict[str, int]]:
        raise self.immutable_error("delete")

    def raw_delete_error(self) -> ValidationError:
        return self.immutable_error("_raw_delete")


class AppendOnlyQuerySet(_AppendOnlyWritesMixin[_ModelT], AngeeQuerySet[_ModelT]):
    """Guard a retained model's scoped rows while composing REBAC writes."""


def _validate_model_insert(model: type[models.Model]) -> None:
    rows = model._default_manager.get_queryset()
    if not isinstance(rows, AppendOnlyQuerySet):
        raise ImproperlyConfigured(f"{model._meta.label}'s default manager must compose AppendOnlyQuerySet.")
    rows.validate_insert()


class AppendOnlyBaseQuerySet(_AppendOnlyWritesMixin[_ModelT], AngeeUnscopedQuerySet[_ModelT]):
    """Use the model's insert policy even through its unscoped base manager."""

    def validate_insert(self) -> None:
        _validate_model_insert(self.model)


class AppendOnlyBaseManager(models.Manager.from_queryset(AppendOnlyBaseQuerySet)):
    """Unfiltered reads with append-only write admission."""


class AppendOnlyModel(models.Model):
    """Reserve changes and removal of retained rows for their owning verb."""

    objects = AngeeManager.from_queryset(AppendOnlyQuerySet)()
    _angee_base: ClassVar[models.Manager[Self]] = AppendOnlyBaseManager()

    class Meta:
        abstract = True
        base_manager_name = "_angee_base"

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        if not cls._meta.abstract and not isinstance(cls._default_manager.get_queryset(), AppendOnlyQuerySet):
            errors.append(checks.Error(
                f"{cls._meta.label}'s default manager must compose AppendOnlyQuerySet.",
                hint="Declare a default manager whose queryset inherits AppendOnlyQuerySet.",
                obj=cls,
                id="angee.E034",
            ))
        return errors

    def save(self, *args: Any, **kwargs: Any) -> None:
        self._require_new_row()
        _validate_model_insert(type(self))
        kwargs["force_insert"] = (models.Model,)
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        raise ValidationError(f"{self._meta.label} rows cannot be deleted.")

    def _require_new_row(self) -> None:
        if not self._state.adding:
            raise ValidationError(f"{self._meta.label} rows cannot be edited.")

    def _owner_insert(self) -> None:
        """Save a new row whose domain owner has already admitted insertion."""

        self._require_new_row()
        super().save(force_insert=(models.Model,))

    def _owner_delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Delete a row whose domain owner has checked retention and locks."""

        with OwnerDeleteQuerySet._deletion_scope(type(self)):
            return super().delete(*args, **kwargs)


def refuse_retained_delete(sender: type[AppendOnlyModel], **kwargs: Any) -> None:
    """Django collects cascades without invoking the child's delete method."""
    if not OwnerDeleteQuerySet._deleting(sender):
        raise ValidationError(f"{sender._meta.label} rows require their owner's removal operation.")
