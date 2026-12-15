"""Fit key selections within Django's database parameter limits."""

from collections.abc import Iterator, Sequence
from itertools import batched
from typing import Any

from django.core.exceptions import EmptyResultSet
from django.db import connections, models
from rebac.managers import RebacQuerySet

_DEFAULT_BATCH_SIZE = 1000


def query_batch_size(rows: models.QuerySet[Any], *, width: int = 1) -> int:
    """Return the number of keys that fit alongside the current predicate."""
    if width < 1:
        raise ValueError("A batch key must use at least one parameter.")
    limit = connections[rows.db].features.max_query_params
    if limit is None:
        return _DEFAULT_BATCH_SIZE
    selection = rows.scoped() if isinstance(rows, RebacQuerySet) else rows
    try:
        _, parameters = selection.query.get_compiler(using=rows.db).as_sql()
    except EmptyResultSet:
        return _DEFAULT_BATCH_SIZE
    capacity = (limit - len(parameters)) // width
    if capacity < 1:
        raise ValueError("The selection has no room for a batch key.")
    return min(_DEFAULT_BATCH_SIZE, capacity)


def key_batches[Rows: models.QuerySet[Any]](
    rows: Rows, keys: Sequence[Any], *, size: int | None = None,
) -> Iterator[tuple[Sequence[Any], Rows]]:
    """Pair each batch with the original selection restricted to its keys."""
    if not keys:
        yield keys, rows.none()
        return
    for batch in batched(keys, query_batch_size(rows) if size is None else size):
        yield batch, rows.filter(pk__in=batch)
