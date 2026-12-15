"""The shared model contract for a persisted subject and its native querysets."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, ClassVar, Self

from django.db import models
from rebac.managers import RebacQuerySet

from angee.base.querysets import row_lock_paths, row_lock_queryset
from angee.base.writes import PersistenceRulesMixin


class PersistenceMixin(PersistenceRulesMixin):
    """Expose structural reads and lifecycle hooks for optional capabilities."""

    owned_relations: ClassVar[tuple[str, ...]] = ()

    class Meta:
        abstract = True

    @classmethod
    @contextmanager
    def initialize_rows(cls, rows: Sequence[models.Model]) -> Iterator[bool]:
        """Allow observers to defer creation until derivations finish."""
        yield False

    def save_update(self, write: Callable[[], int]) -> int:
        """Allow observers to bracket an owner-expanded update."""
        return write()

    @classmethod
    def retained_reference_exists(cls, lookup: Mapping[str, Any]) -> bool:
        return False

    def prepare_lock_subject(self, values: Mapping[str, Any]) -> Self:
        """Construct pending lock-selection values through Django's field descriptors."""
        columns = {}
        for field in self._meta.concrete_fields:
            if field.name in values:
                columns[field.name] = values[field.name]
            else:
                columns[field.attname] = values.get(field.attname, vars(self).get(field.attname, models.DEFERRED))
        candidate = type(self)(**columns)
        candidate._state.adding = self._state.adding
        candidate._state.db = self._state.db
        return candidate

    def lock_subject(self, members: Mapping[str, Any] | None = None) -> Self:
        """Lock the subject inside the caller's write transaction."""
        return row_lock_queryset(type(self)).using(self._state.db).get(pk=self.pk)

    @classmethod
    def system_queryset(cls, *, lock: tuple[str, ...] | None = None) -> models.QuerySet[Self]:
        """Read structurally through Django's declared base manager."""
        rows = cls._base_manager.all()
        if isinstance(rows, RebacQuerySet):
            rows = rows.system_context(reason=f"{cls._meta.label_lower}.system_queryset")
        return rows if lock is None else rows.select_for_update(of=row_lock_paths(cls, lock))


def lock_subject_of[Record: models.Model](record: Record) -> Record:
    if isinstance(record, PersistenceMixin):
        return record.lock_subject()
    return row_lock_queryset(type(record), no_key=True).using(record._state.db).get(pk=record.pk)
