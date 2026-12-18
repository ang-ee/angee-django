"""The queryset every Angee record shares, and the scopes of its opt-in mixins."""

from __future__ import annotations

from typing import Self

from django.db import models
from rebac import RebacQuerySet


class AngeeQuerySet[T: models.Model](RebacQuerySet[T]):
    """A permission-scoped queryset: it returns only rows its actor may read."""

    def with_public_id(self, public_id: str) -> Self:
        """Narrow to the row a public id names. An unknown id matches no row."""

        return self.filter(sqid=public_id)


class ArchiveQuerySet[T: models.Model](AngeeQuerySet[T]):
    """Scopes for ``ArchiveMixin`` models."""

    def archived(self) -> Self:
        return self.filter(is_archived=True)

    def unarchived(self) -> Self:
        return self.filter(is_archived=False)


class TrashQuerySet[T: models.Model](AngeeQuerySet[T]):
    """Scopes for ``TrashMixin`` models."""

    def trashed(self) -> Self:
        return self.filter(is_trashed=True)

    def untrashed(self) -> Self:
        return self.filter(is_trashed=False)
