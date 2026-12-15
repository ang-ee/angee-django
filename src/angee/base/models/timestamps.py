"""Creation and modification times for models that record them."""

from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any, Self

from django.db import models
from django.utils import timezone


class TimestampMixin(models.Model):
    """Creation time is an explicit source fact. Django stamps later full saves."""

    created_at = models.DateTimeField(default=timezone.now, editable=False, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        abstract = True

    def stamp_created_at(self, at: datetime | None) -> Self:
        """Date a new record from a source, capped at the time it was received."""
        if not self._state.adding:
            raise ValueError("Only a new record can be given a creation time.")
        now = timezone.now()
        self.created_at = now if at is None else min(at, now)
        return self


def _auto_now_fields(model: type[models.Model]) -> Iterator[str]:
    return (
        field.name for field in model._meta.concrete_fields
        if isinstance(field, (models.DateField, models.TimeField)) and field.auto_now
    )


def auto_now_stamps(model: type[models.Model], now: datetime) -> dict[str, Any]:
    """Values for a queryset update that intentionally touches modification times."""
    return dict.fromkeys(_auto_now_fields(model), now)


def update_fields_with_auto_now(instance: models.Model, update_fields: Iterable[str]) -> set[str]:
    """Opt into modification stamps on a partial save. An empty update stays empty."""
    fields = set(update_fields)
    if fields:
        fields.update(_auto_now_fields(type(instance)))
    return fields
