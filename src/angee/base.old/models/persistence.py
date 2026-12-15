"""The common persistence ancestor composed by foundation model capabilities."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, ClassVar, Self, TypeVar

from django.core.exceptions import ValidationError
from django.db import models
from rebac.managers import RebacQuerySet

from angee.base.models.rules import PersistenceRulesMixin
from angee.base.querysets import row_lock_paths, row_lock_queryset

_ModelT = TypeVar("_ModelT", bound=models.Model)


class ClosedUpdateQuerySet(models.QuerySet[_ModelT]):
    """Close generic collection edits while retaining validated owner updates.

    Compose this policy before other queryset capabilities. ``owner_update``
    skips this sole closed-edit guard and preserves downstream guards, native
    capture, database routing and tracked writes. Insertion and deletion remain
    separate policy owners; ``immutable_error`` is their shared error hook.
    """

    def immutable_error(self, operation: str) -> ValidationError:
        """Identify the model whose generic collection mutation is forbidden."""

        action = "deleted" if operation in {"delete", "_raw_delete"} else "edited"
        return ValidationError(f"{self.model._meta.label} rows cannot be {action}.")

    def owner_update(self, **kwargs: Any) -> int:
        """Protected API: apply an owner-validated write through downstream guards."""

        return super().update(**kwargs)

    def validate_collection_update(self, fields: Iterable[str], *, operation: str) -> None:
        """Reject a collection edit unless the model allows the named fields."""

        raise self.immutable_error(operation)

    def update(self, **kwargs: Any) -> int:
        """Check field admission before the native update."""

        self.validate_collection_update(kwargs, operation="update")
        return self.owner_update(**kwargs)

    def bulk_update(
        self, objs: Iterable[_ModelT], fields: Iterable[str], batch_size: int | None = None,
    ) -> int:
        """Check field admission before native batched edits."""

        field_names = tuple(fields)
        self.validate_collection_update(field_names, operation="bulk_update")
        return super().bulk_update(objs, field_names, batch_size)

    def bulk_create(
        self,
        objs: Iterable[_ModelT],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[_ModelT]:
        """Check field admission on the conflict-update path before native inserts."""

        fields = tuple(update_fields) if update_fields is not None else None
        unique = tuple(unique_fields) if unique_fields is not None else None
        if update_conflicts:
            self.validate_collection_update(fields or (), operation="bulk_create")
        return super().bulk_create(objs, batch_size, ignore_conflicts, update_conflicts, fields, unique)


_owner_deletes: ContextVar[frozenset[type[models.Model]]] = ContextVar("angee_owner_deletes", default=frozenset())
"""The models whose owner delete is running in this context."""


class OwnerDeleteQuerySet(models.QuerySet[_ModelT]):
    """Refuse Django's raw deletion path except inside the model's own owner delete.

    Django deletes rows that have no delete receivers or dependent relations
    through ``QuerySet._raw_delete`` instead of its collector. ``owner_delete``
    admits that path for its own model only, while it deletes rows the owner
    already validated; a direct call or another model's cascade stays refused.
    ``owner_delete`` otherwise runs the native ``delete()`` of the querysets
    composed after this one, so their authorization, receivers and collector
    cascades all apply. Compose this policy before them.
    """

    def raw_delete_error(self) -> ValidationError:
        """Identify the model whose raw deletion is refused."""

        return ValidationError(f"{self.model._meta.label} rows cannot be deleted directly.")

    def owner_delete(self) -> tuple[int, dict[str, int]]:
        """Protected API: delete owner-validated rows through downstream guards and the collector."""

        token = _owner_deletes.set(_owner_deletes.get() | {self.model})
        try:
            return super().delete()
        finally:
            _owner_deletes.reset(token)

    def _raw_delete(self, using: str | None) -> int:
        if self.model not in _owner_deletes.get():
            raise self.raw_delete_error()
        return super()._raw_delete(using)


class PersistenceMixin(PersistenceRulesMixin):
    """Model-owned persistence reads and shared cooperative lifecycle terminals."""

    owned_relations: ClassVar[tuple[str, ...]] = ()
    """Reverse foreign-key collections whose rows are parts of this record."""

    class Meta:
        abstract = True

    @classmethod
    @contextmanager
    def initialize_rows(cls, rows: Sequence[models.Model]) -> Iterator[bool]:
        """Bracket final derived creation values; observers may defer intermediate writes.

        The terminal lifecycle has no observer. A cooperative capability yields
        true while it owns one final observation after successful initialization.
        """

        del rows
        yield False

    def save_update(self, write: Callable[[], int]) -> int:
        """Run an owner-expanded UPDATE within a native save.

        Observers may defer this instance's snapshot to post_save while capturing
        the other rows. The boundary covers only this write, never signal dispatch.
        """

        return write()

    @classmethod
    def retained_reference_exists(cls, lookup: Mapping[str, Any]) -> bool:
        """Whether an owned retained representation still names this target."""

        del lookup
        return False

    def prepare_lock_subject(self, values: Mapping[str, Any]) -> Self:
        """Hydrate pending concrete values solely for this model's lock selection.

        Native construction permits guarded state hydration without invoking a
        transition or mutating the saved row. Deferred fields stay deferred;
        relation names use Django's object descriptor and attnames carry IDs.
        Callers must reload and authorize the persisted row after locking.
        """

        columns = {}
        for field in self._meta.concrete_fields:
            if field.name in values:
                columns[field.name] = values[field.name]
            elif field.attname in values:
                columns[field.attname] = values[field.attname]
            else:
                columns[field.attname] = self.__dict__.get(field.attname, models.DEFERRED)
        candidate = type(self)(**columns)
        candidate._state.adding = self._state.adding
        return candidate

    def lock_subject(self, members: Mapping[str, Any] | None = None) -> Self:
        """Lock and reload this subject through its base manager."""

        del members
        return row_lock_queryset(type(self)).get(pk=self.pk)

    @classmethod
    def system_queryset(
        cls,
        *,
        lock: tuple[str, ...] | None = None,
    ) -> models.QuerySet[Self]:
        """Return an elevated unscoped queryset with the shared lock contract."""

        model = cls
        # Native manager construction retains the declared queryset class and
        # routing, without default listing filters such as the trash mask.
        queryset = models.Manager.get_queryset(model._default_manager)
        if isinstance(queryset, RebacQuerySet):
            queryset = queryset.system_context(reason=f"{model._meta.label_lower}.system_queryset")
        if lock is None:
            return queryset
        return queryset.select_for_update(of=row_lock_paths(model, lock))


def lock_subject_of[RecordT: models.Model](record: RecordT) -> RecordT:
    """Lock and reload ``record`` through its own lock owner, or its row when it has none.

    A model whose ``lock_subject`` locks a parent first keeps that order for
    every caller, so writers that lock through here cannot deadlock with it.
    The lock is the owner's: an Angee model's default takes its row
    ``FOR UPDATE``, which also holds back inserts of rows that reference it
    until the caller's transaction ends. A model with no lock owner is locked
    ``FOR NO KEY UPDATE``.
    """

    if isinstance(record, PersistenceMixin):
        return record.lock_subject()
    return row_lock_queryset(type(record), no_key=True).get(pk=record.pk)
