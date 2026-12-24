"""Managers shared by Angee model primitives."""

from __future__ import annotations

from typing import Any

from django.db import models
from rebac.managers import RebacManager

from angee.base.models.trash import TRASH_FLAG_FIELD, TrashQuerySet
from angee.base.querysets import AngeeQuerySet, AngeeUnscopedQuerySet, MergeableUnscopedQuerySet

_AngeeManagerBase = RebacManager.from_queryset(AngeeQuerySet)


class AngeeManager[T: models.Model](_AngeeManagerBase[T]):
    """Manager backed by :class:`AngeeQuerySet`."""

    model: type[T]
    _hints: dict[str, models.Model]

    def get_queryset(self) -> Any:
        rows = super().get_queryset()
        return rows.untrashed() if isinstance(rows, TrashQuerySet) else rows

    def filtered_fields(self) -> frozenset[str]:
        """The columns :meth:`get_queryset` filters every read on: a :class:`TrashQuerySet`'s trash flag.

        A query built on this manager filters them, a caller's to-one prefetch level
        among them, so a model declaring REBAC display fields declares these too
        (``angee.E066``). A subclass whose ``get_queryset`` filters more names those
        columns here as well.
        """

        return frozenset((TRASH_FLAG_FIELD,)) if isinstance(super().get_queryset(), TrashQuerySet) else frozenset()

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


_MergeableUnscopedManagerBase = AngeeUnscopedManager.from_queryset(MergeableUnscopedQuerySet)


class MergeableUnscopedManager[T: models.Model](_MergeableUnscopedManagerBase[T]):
    """Unfiltered manager for a model's declared merge identity capability."""

    model: type[T]
