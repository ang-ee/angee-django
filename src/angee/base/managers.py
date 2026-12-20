"""The manager every Angee record shares, and the one trashable records use."""

from __future__ import annotations

from django.db import models
from rebac import RebacManager

from angee.base.querysets import AngeeQuerySet, ParentAccessQuerySet, TrashQuerySet


class AngeeManager[T: models.Model](RebacManager.from_queryset(AngeeQuerySet)[T]):
    """The default manager: every query is scoped to the acting user."""


class TrashManager[T: models.Model](RebacManager.from_queryset(TrashQuerySet)[T]):
    """The default manager of a trashable model: trashed rows are left out."""

    def get_queryset(self) -> TrashQuerySet[T]:
        return super().get_queryset().untrashed()

    def including_trashed(self) -> TrashQuerySet[T]:
        """Return rows in and out of the trash, still scoped to the acting user."""

        return super().get_queryset()

    def trashed(self) -> TrashQuerySet[T]:
        """Return only the rows in the trash."""

        return self.including_trashed().trashed()


class ParentAccessManager[T: models.Model](RebacManager.from_queryset(ParentAccessQuerySet)[T]):
    """Expose parent selections on models that opt into generic parent access."""
