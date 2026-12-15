"""Composable query operations. REBAC owns SQL admission and field projection."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextvars import ContextVar, Token
from typing import Any, Self

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Coalesce, RowNumber
from rebac import RebacMixin, SubjectRef
from rebac.managers import RebacQuerySet, TrackedQuerySet
from rebac.relation_loading import relation_actor

from angee.base.batching import key_batches, query_batch_size
from angee.base.identity import primary_key
from angee.base.pagination import KeysetOrder, KeysetPage, clamp_page_size, keyset_signer
from angee.base.writes import PersistenceRulesQuerySet


def by_key[Rows: models.QuerySet[Any]](queryset: Rows, keys: Sequence[Any]) -> Iterator[Rows]:
    """Retain the caller's queryset type, predicate, and parameter budget."""
    size = query_batch_size(queryset) if keys else None
    for _, batch in key_batches(queryset, keys, size=size):
        yield batch


def row_lock_paths(model: type[models.Model], of: tuple[str, ...] = ("self",)) -> tuple[str, ...]:
    """Lock just the selected row and its concrete parent tables."""
    if "self" not in of:
        return of

    def paths(cls: type[models.Model], prefix: str) -> Iterator[str]:
        for parent, link in cls._meta.parents.items():
            if link is not None:
                name = prefix + link.name
                yield name
                yield from paths(parent, name + "__")

    return tuple(dict.fromkeys((*of, *paths(model._meta.concrete_model or model, ""))))


def row_lock_queryset[T: models.Model](model: type[T], *, no_key: bool = False) -> models.QuerySet[T]:
    return model._base_manager.select_for_update(of=row_lock_paths(model), no_key=no_key)


class ClosedUpdateQuerySet[T: models.Model](models.QuerySet[T]):
    """Close generic edits while retaining the complete downstream chain for owner verbs."""

    def immutable_error(self, operation: str) -> ValidationError:
        return ValidationError(f"{self.model._meta.label} does not admit {operation}.")

    def validate_collection_update(self, fields: Iterable[str], *, operation: str) -> None:
        raise self.immutable_error(operation)

    def _owner_update(self, **kwargs: Any) -> int:
        return super().update(**kwargs)

    def update(self, **kwargs: Any) -> int:
        self.validate_collection_update(kwargs, operation="update")
        return self._owner_update(**kwargs)

    def bulk_update(self, objs: Iterable[T], fields: Iterable[str], batch_size: int | None = None) -> int:
        names = tuple(fields)
        self.validate_collection_update(names, operation="bulk_update")
        return super().bulk_update(objs, names, batch_size=batch_size)

    def bulk_create(
        self, objs: Iterable[T], batch_size: int | None = None, ignore_conflicts: bool = False,
        update_conflicts: bool = False, update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[T]:
        fields = None if update_fields is None else tuple(update_fields)
        if update_conflicts:
            self.validate_collection_update(fields or (), operation="bulk_create")
        return super().bulk_create(objs, batch_size, ignore_conflicts, update_conflicts, fields, unique_fields)


_delete_owner: ContextVar[type[models.Model] | None] = ContextVar("delete_owner", default=None)


class OwnerDeleteQuerySet[T: models.Model](models.QuerySet[T]):
    """Admit the collector's fast delete only within the owner's delete operation."""

    @staticmethod
    def _deleting(model: type[models.Model]) -> bool:
        return _delete_owner.get() is model

    @staticmethod
    def _deletion_scope(model: type[models.Model]) -> Token[type[models.Model] | None]:
        """Authorize the collector only for the model whose owner invoked the delete."""
        return _delete_owner.set(model)

    def raw_delete_error(self) -> ValidationError:
        return ValidationError(f"{self.model._meta.label} rows cannot be deleted directly.")

    def _owner_delete(self) -> tuple[int, dict[str, int]]:
        with self._deletion_scope(self.model):
            return super().delete()

    def _raw_delete(self, using: str | None) -> int:
        if not self._deleting(self.model):
            raise self.raw_delete_error()
        return super()._raw_delete(using)


class CanonicalQuerySet[T: models.Model](models.QuerySet[T]):
    """Cooperative scope for the records participating in an operation."""

    def canonical(self) -> Self:
        return self


class MergeableQuerySet[T: models.Model](CanonicalQuerySet[T]):
    """Redirects remain readable when their survivor is outside the same selection."""

    def canonical(self) -> Self:
        visible = self.filter(pk=models.OuterRef("merged_into_id"))
        return super().canonical().filter(models.Q(merged_into_id=None) | ~models.Exists(visible))

    @staticmethod
    def survivor_id(through: str = "", *, ref: Callable[[str], Any] = models.F) -> Coalesce:
        return Coalesce(ref(through + "merged_into_id"), ref(through + "pk"))

    @staticmethod
    def survivor_field(through: str, name: str, *, ref: Callable[[str], Any] = models.F) -> Coalesce:
        return Coalesce(ref(through + "merged_into__" + name), ref(through + name))

    def survivor_ids(self) -> models.QuerySet[Any]:
        return self.order_by().values(survivor=self.survivor_id())

    def redirect_group(self, survivor: T) -> Self:
        return self.redirect_groups([survivor.pk])

    def redirect_groups(self, survivors: Any) -> Self:
        if isinstance(survivors, (models.QuerySet, models.Subquery)):
            # Let the planner use each index independently for a large uncorrelated set.
            table = self.model._base_manager.using(self.db).order_by()
            direct = table.filter(pk__in=survivors).values("pk")
            redirects = table.filter(merged_into_id__in=survivors).values("pk")
            return self.filter(pk__in=direct.union(redirects, all=True))
        keys = tuple(survivors)
        return self.filter(models.Q(pk__in=keys) | models.Q(merged_into_id__in=keys))


class AngeeQuerySetMixin[T: models.Model](PersistenceRulesQuerySet[T], CanonicalQuerySet[T]):
    """Operations common to a model's default and structural managers."""

    def from_public_id(self, value: str) -> T | None:
        key = primary_key(self.model, value)
        return None if key is None else self.filter(pk=key).first()

    def in_bulk_public_ids(self, values: Iterable[str]) -> dict[str, T]:
        """Keep this selection and let Django batch the primary-key lookup."""
        keys = {value: key for value in values if (key := primary_key(self.model, value)) is not None}
        found = self.in_bulk(set(keys.values()))
        return {value: found[key] for value, key in keys.items() if key in found}

    def lock_if_supported(
        self, *, of: tuple[str, ...] = ("self",), skip_locked: bool = False, no_key: bool = False,
    ) -> Self:
        return self.select_for_update(of=row_lock_paths(self.model, of), skip_locked=skip_locked, no_key=no_key)

    def locked_get(self, *args: Any, **kwargs: Any) -> T:
        return self.lock_if_supported().get(*args, **kwargs)

    def first_per_group(self, *partition_by: Any, order_by: Sequence[Any], limit: int) -> Self:
        if not partition_by or not order_by or limit < 1:
            raise ValueError("Provide grouping columns, a stable ordering and a positive limit.")
        rank = models.Window(RowNumber(), partition_by=partition_by, order_by=order_by)
        return self.order_by().annotate(_group_rank=rank).filter(_group_rank__lte=limit)


class AngeeQuerySet[T: models.Model](AngeeQuerySetMixin[T], RebacQuerySet[T]):
    """Use native read policy. Prevent Django's materialized cache crossing reader scopes."""

    _reader_scope: tuple[SubjectRef | None, bool] | None = None

    def _guard_cache(self) -> None:
        if self._result_cache is None:
            return
        scope = self.effective_actor(strict=True)
        if scope == self._reader_scope:
            return
        if self._reader_scope is None and self._prefetch_done:
            # Django assigns prefetched subsets to a fresh related queryset.
            reader, bypass = scope
            if self.is_sudo() or (
                reader is not None and not bypass and (self._result_cache or self.actor() is not None)
                and all(isinstance(row, RebacMixin) and row.actor() == reader for row in self._result_cache)
            ):
                self._reader_scope = scope
                return
        self._result_cache = None
        self._prefetch_done = False
        self._reader_scope = None

    def _fetch_all(self) -> None:
        self._guard_cache()
        super()._fetch_all()
        self._reader_scope = self.effective_actor(strict=True)

    def __getstate__(self) -> dict[str, Any]:
        state = super().__getstate__()
        state.pop("_reader_scope", None)
        return state

    def __getitem__(self, key: int | slice) -> Any:
        self._guard_cache()
        return super().__getitem__(key)

    def count(self) -> int:
        self._guard_cache()
        return super().count()

    def exists(self) -> bool:
        self._guard_cache()
        return super().exists()

    def contains(self, obj: models.Model) -> bool:
        self._guard_cache()
        return super().contains(obj)

    def readable_scalar_subquery(
        self, field: str, *, actor: Any = None, default: Any = None, output_field: models.Field | None = None,
        aggregate: bool = False,
    ) -> models.Expression | models.Subquery:
        """A correlated value evaluated for an explicit reader, even under an elevated outer query."""
        reader = actor if actor is not None else relation_actor(self)
        rows = self.with_actor(reader) if reader is not None else self.none()
        if reader is not None:
            rows = rows.scoped_for_aggregate() if aggregate else rows.scoped()
        scalar = models.Subquery(rows.values(field)[:1])
        if reader is None:
            return models.Value(default, output_field=output_field or scalar.output_field)
        if default is None:
            return scalar
        return Coalesce(scalar, models.Value(default), output_field=output_field or scalar.output_field)

    def readable_count_subquery(self, *, actor: Any = None, aggregate: bool = False) -> models.Expression | models.Subquery:
        rows = self.order_by().values(_group=models.Value(1)).annotate(_total=models.Count("pk", distinct=True))
        return rows.readable_scalar_subquery(
            "_total", actor=actor, aggregate=aggregate, default=0, output_field=models.IntegerField(),
        )

    def keyset_page(
        self, *, order: KeysetOrder, cursor_scope: tuple[Any, ...], cursor_salt: str = "angee.keyset.v1",
        before_cursor: str | None = None, after_cursor: str | None = None, through_cursor: str | None = None,
        around: models.Model | None = None, limit: int = 50,
    ) -> KeysetPage[T]:
        """Read one page using signed positions, retaining the reader and its filters."""
        if after_cursor is not None and (before_cursor is not None or through_cursor is not None):
            raise ValueError("A newer page cannot have an older cut.")
        size = clamp_page_size(limit)
        reader, bypass = self.effective_actor(strict=True)
        signer = keyset_signer(
            [self.db, self.model._meta.label_lower, str(reader), bypass, order.ordering(), *cursor_scope],
            salt=cursor_salt,
        )

        def decode(value: str | None) -> tuple[Any, ...] | None:
            return None if value is None else order.unsign(value, signer, self.model._meta.pk)

        newer = after_cursor is not None
        anchor = decode(after_cursor if newer else before_cursor)
        floor = decode(through_cursor)
        window = self
        if floor is not None:
            window = window.exclude(order.before(floor))
        if anchor is not None:
            window = window.filter(order.after(anchor) if newer else order.before(anchor))
        elif around is not None:
            position = order.position(around)
            neighbors = list(window.filter(order.after(position)).order_by(*order.ordering(oldest_first=True))[:size // 2])
            window = window.exclude(order.after(order.position(neighbors[-1]) if neighbors else position))

        page = list(window.order_by(*order.ordering(oldest_first=newer))[:size + 1])
        results = page[:size]
        if newer:
            results.reverse()
        first = order.position(results[0]) if results else None
        last = order.position(results[-1]) if results else None
        return KeysetPage(
            rows=results,
            count=self.count(),
            older_cursor=order.sign_position(last, signer) if last else None,
            newer_cursor=order.sign_position(first, signer) if first else None,
            has_older=bool(last and self.filter(order.before(last)).exists()),
            has_newer=bool(first and self.filter(order.after(first)).exists()),
            has_more_in_window=len(page) > size,
            has_older_than_through=bool(floor and self.filter(order.before(floor)).exists()),
            has_newer_than_before=bool(anchor and self.filter(order.after(anchor)).exists()),
        )


class AngeeUnscopedQuerySet[T: models.Model](AngeeQuerySetMixin[T], TrackedQuerySet[T]):
    """Structural reads still send writes through native relationship tracking."""

    def scoped_for_aggregate(self) -> Self:
        return self


class MergeableUnscopedQuerySet[T: models.Model](MergeableQuerySet[T], AngeeUnscopedQuerySet[T]):
    """A structural selection with explicit redirect operations."""
