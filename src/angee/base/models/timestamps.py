from __future__ import annotations

from datetime import datetime
from typing import Any, Self

from django.db import models

from angee.base.fields import CreatedAtField


class TimestampMixin(models.Model):
    """Record when a row was created and when it was last saved."""

    created_at = CreatedAtField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        abstract = True

    def stamp_created_at(self, at: datetime | None) -> Self:
        """Use a source date for the next insert only, capped at the insertion time."""

        if not self._state.adding:
            raise ValueError("A creation time is stated for a row's insert, before the row is saved.")
        if at is None:
            self.__dict__.pop("_stated_created_at", None)
        else:
            self._stated_created_at = at
        return self

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Stamp partial writes and consume a stated creation date even if the insert fails."""

        if kwargs.get("update_fields"):
            kwargs["update_fields"] = {*kwargs["update_fields"], "updated_at"}
        stated = self.__dict__.pop("_stated_created_at", None)
        if stated is None:
            super().save(*args, **kwargs)
            return

        # Django may call pre_save more than once during a single insert.
        self._saving_created_at = stated
        try:
            super().save(*args, **kwargs)
        finally:
            del self._saving_created_at

    def __getstate__(self) -> dict[str, Any]:
        """Copies and pickled instances must receive their own insertion time."""

        state = super().__getstate__()
        state.pop("_stated_created_at", None)
        state.pop("_saving_created_at", None)
        return state
