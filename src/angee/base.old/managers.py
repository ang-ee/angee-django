"""Managers shared by Angee model primitives."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from django.db import models
from rebac.managers import RebacManager

from angee.base.locks import AdvisoryLock
from angee.base.models.trash import TrashQuerySet
from angee.base.querysets import AngeeQuerySet, AngeeUnscopedQuerySet

if TYPE_CHECKING:
    from angee.base.models.merge import MergeableUnscopedManager as MergeableUnscopedManager

_AngeeManagerBase = RebacManager.from_queryset(AngeeQuerySet)


class AngeeManager[T: models.Model](_AngeeManagerBase[T]):
    """Manager backed by :class:`AngeeQuerySet`."""

    model: type[T]
    _hints: dict[str, models.Model]

    def advisory_lock(self, pk: object, purpose: str) -> AdvisoryLock:
        """Name exclusive work for one primary key and purpose without querying the record."""

        return AdvisoryLock.for_record(self.model, pk, purpose)

    def get_queryset(self) -> Any:
        rows = super().get_queryset()
        return rows.untrashed() if isinstance(rows, TrashQuerySet) else rows

    def including_trashed(self) -> Any:
        """Explicit trash/restore selection, retaining the native actor scope."""

        return super().get_queryset()

    def trashed(self) -> Any:
        rows = self.including_trashed()
        if not isinstance(rows, TrashQuerySet):
            raise TypeError(f"{self.model._meta.label} does not support trash.")
        return rows.trashed()

    def admit_view_as(self, actor: Any, public_id: str) -> T | None:
        """Refuse a preview identity unless its manager declares an admission policy."""

        return None


_AngeeUnscopedManagerBase = models.Manager.from_queryset(AngeeUnscopedQuerySet)


class AngeeUnscopedManager[T: models.Model](_AngeeUnscopedManagerBase[T]):
    """Manager backed by :class:`AngeeUnscopedQuerySet`."""

    model: type[T]


def __getattr__(name: str) -> Any:
    """Resolve the historical manager without loading merge while AngeeModel is built."""

    if name == "MergeableUnscopedManager":
        return import_module("angee.base.models.merge").MergeableUnscopedManager
    raise AttributeError(name)
