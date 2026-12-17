"""The queryset every Angee record shares."""

from __future__ import annotations

from typing import Self

from django.db import models
from rebac import RebacQuerySet


class AngeeQuerySet[T: models.Model](RebacQuerySet[T]):
    """A permission-scoped queryset: it returns only rows its actor may read."""

    def with_public_id(self, public_id: str) -> Self:
        """Narrow to the row a public id names. An unknown id matches no row."""

        return self.filter(sqid=public_id)
