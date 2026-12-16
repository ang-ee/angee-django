"""Query conveniences shared by scoped and explicitly unscoped managers."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from importlib import import_module
from itertools import batched
from typing import TYPE_CHECKING, Any, Self, TypeVar, cast, overload

from django.core.exceptions import EmptyResultSet, ImproperlyConfigured
from django.db import connection, models
from django.db.models.expressions import BaseExpression
from django.db.models.functions import Coalesce, RowNumber
from rebac import SubjectRef, current_actor, current_evaluator, evaluator_scope
from django.db.models.query import EmptyQuerySet
from rebac.managers import RebacQuerySet, TrackedQuerySet
from rebac.relation_loading import relation_actor
from rebac.watch import KEY_CHUNK
from rebac.watch import by_key as native_by_key

from angee.base.models.identity import instance_from_public_id
from angee.base.models.parent_access import ParentAccessQuerySet
from angee.base.models.rules import PersistenceRulesQuerySet
from angee.base.pagination import KeysetQuerySet

if TYPE_CHECKING:
    from angee.base.models.merge import MergeableQuerySet as MergeableQuerySet
    from angee.base.models.merge import MergeableUnscopedQuerySet as MergeableUnscopedQuerySet
    from angee.base.models.persistence import ClosedUpdateQuerySet as ClosedUpdateQuerySet
    from angee.base.models.persistence import OwnerDeleteQuerySet as OwnerDeleteQuerySet

_ModelT = TypeVar("_ModelT", bound=models.Model)
_QuerySetT = TypeVar("_QuerySetT", bound=models.QuerySet[Any])


_AMBIENT: Any = object()


def require_rebac_queryset[M: models.Model](model: type[M], *, actor: Any = _AMBIENT) -> RebacQuerySet[M]:
    """Preserve the default manager's filters and require its native REBAC query contract.

    A given ``actor`` is pinned, and an explicit ``None`` fails closed: it reads
    nothing, whatever the ambient actor or system context. Without the argument,
    REBAC's ambient scope answers: system context reads unscoped and an actorless
    read fails closed.
    """

    queryset = model._default_manager.get_queryset()
    if not isinstance(queryset, RebacQuerySet):
        raise ImproperlyConfigured(f"{model._meta.label} requires a RebacQuerySet default manager.")
    if actor is _AMBIENT:
        return queryset
    return queryset.with_actor(actor) if actor is not None else queryset.none()


@overload
def reader_queryset[Q: RebacQuerySet[Any]](source: Q, actor: Any) -> Q: ...


@overload
def reader_queryset[M: models.Model](source: type[M], actor: Any) -> RebacQuerySet[M]: ...


def reader_queryset(source: type[models.Model] | RebacQuerySet[Any], actor: Any) -> RebacQuerySet[Any]:
    """Read as a pinned actor when given, otherwise through REBAC's ambient scope.

    An existing queryset retains its subtype and filters. Unlike
    ``require_rebac_queryset(..., actor=None)``, an absent reader permits ambient
    system work; without an ambient actor or system scope, reads fail closed.
    """

    rows = source if isinstance(source, RebacQuerySet) else require_rebac_queryset(source)
    return (rows.with_actor(actor) if actor is not None else rows).with_action("read")


def relation_read_queryset[M: models.Model](
    model: type[M] | RebacQuerySet[M], source: models.QuerySet[Any],
) -> RebacQuerySet[M]:
    """``model``'s ``read`` queryset for the rows ``source`` relates to, read as ``source`` reads.

    This is the one rule for an actorless relation read. The reader is REBAC's
    ``relation_actor(source)``: the source's pinned actor, else the ambient one.
    With neither, REBAC's ambient scope answers, as it does for ``source``
    itself: system context reads unscoped and an actorless read fails closed.
    An emptied ``source`` reads nothing, as it does itself. A read that names no
    reader on purpose (``require_rebac_queryset(..., actor=None)``) is policy
    only where its owner's docstring says so, as message pointers and permission
    projections do.
    """

    if isinstance(source, EmptyQuerySet):
        rows = model if isinstance(model, RebacQuerySet) else require_rebac_queryset(model)
        return rows.none()
    return reader_queryset(model, relation_actor(source))


def scoped_relation_read[M: models.Model](
    model: type[M] | RebacQuerySet[M], source: models.QuerySet[Any],
) -> RebacQuerySet[M]:
    """:func:`relation_read_queryset`, eagerly scoped for SQL subquery consumers.

    An emptied ``source`` stays an empty, unscoped queryset: there is no reader to
    resolve and no bypass to audit, so declaration-time expression probes compose
    without a database.
    """

    related = relation_read_queryset(model, source)
    return related if isinstance(source, EmptyQuerySet) else related.scoped()


@contextmanager
def ensure_evaluator_scope() -> Iterator[None]:
    """Give work that continues its caller's the evaluator scope its permission reads share.

    A scope the caller holds is kept; without one a fresh scope lasts for the
    block. A request opens one. A task, a receiver that runs after commit and
    code re-entered through an empty ``contextvars.Context`` have none, and
    REBAC then compiles each read from the whole policy. A scope keeps what it
    decided until it ends, so it serves one unit of work: a unit that reads as
    another actor than its caller, one item of a loop over records or readers
    above all, opens REBAC's own fresh ``evaluator_scope()`` instead.
    """

    if current_evaluator() is not None:
        yield
        return
    with evaluator_scope():
        yield


def query_batch_size(queryset: models.QuerySet[Any], *, width: int = 1) -> int:
    """Bound native key batches by this query's remaining database parameters."""

    limit = connection.features.max_query_params
    if limit is None:
        return KEY_CHUNK
    try:
        scoped = queryset.scoped() if isinstance(queryset, RebacQuerySet) else queryset
        _, params = scoped.query.get_compiler(connection=connection).as_sql()
    except EmptyResultSet:
        params = ()
    size = min(KEY_CHUNK, (limit - len(params)) // width)
    if size < 1:
        raise ValueError("The query leaves no database parameters for its keys.")
    return size


def by_key(queryset: _QuerySetT, keys: Sequence[Any]) -> Iterator[_QuerySetT]:
    """Compose REBAC key filtering with the database's native parameter budget."""

    chunks = batched(keys, query_batch_size(queryset)) if keys else ((),)
    for chunk in chunks:
        for _keys, rows in native_by_key(queryset, chunk):
            yield rows


def row_lock_paths(model: type[models.Model], of: tuple[str, ...] = ("self",)) -> tuple[str, ...]:
    """Lock this row's MTI tables without adding unrelated joined relations."""

    if "self" not in of:
        return of
    return (*of, *(
        path for path in _parent_link_paths(model._meta.concrete_model or model) if path not in of
    ))


def row_lock_queryset(model: type[_ModelT], *, no_key: bool = False) -> models.QuerySet[_ModelT]:
    """Return ``model``'s base-manager rows, locking each row it reads and its MTI tables.

    The one row lock that ignores the default manager's policy: a row the default
    manager hides is still found and locked. Select the row as the caller needs:
    ``.get(pk=...)`` locks and reloads it, ``.filter(pk=...).exists()`` locks it
    and says whether it is still there. ``no_key`` takes PostgreSQL's
    ``FOR NO KEY UPDATE``.
    """

    return model._base_manager.select_for_update(of=row_lock_paths(model), no_key=no_key)


def _parent_link_paths(model: type[models.Model], prefix: str = "") -> tuple[str, ...]:
    """Return ``of`` paths reaching each concrete multi-table ancestor of ``model``."""

    paths: list[str] = []
    for parent, link in model._meta.parents.items():
        if link is None:
            continue
        path = f"{prefix}{link.name}"
        paths.append(path)
        paths.extend(_parent_link_paths(parent, f"{path}__"))
    return tuple(paths)


class CanonicalQuerySet(models.QuerySet[_ModelT]):
    """Terminal operational scope for cooperative queryset capabilities."""

    def canonical(self) -> Self:
        """All rows until an owning capability narrows the operational scope."""

        return self


class AngeeQuerySetMixin(PersistenceRulesQuerySet[_ModelT], CanonicalQuerySet[_ModelT]):
    """Shared native lookup and locking, preserving each manager's policy.

    Every Angee queryset composes it. An owner that has already validated a
    write reaches the persistence beneath its own guards through
    ``super(AngeeQuerySetMixin, rows)``.
    """

    model: type[_ModelT]
    _hints: dict[str, models.Model]

    def from_public_id(self, value: str) -> _ModelT | None:
        """Return the row addressed by ``value`` within this queryset policy."""

        return instance_from_public_id(self.model, value, queryset=self)

    def lock_if_supported(
        self, *, of: tuple[str, ...] = ("self",), skip_locked: bool = False, no_key: bool = False
    ) -> Self:
        """Expose shared lock intent on Angee querysets and managers."""

        return cast(Self, self.select_for_update(
            of=row_lock_paths(self.model, of), skip_locked=skip_locked, no_key=no_key,
        ))

    def locked_get(self, *args: Any, **kwargs: Any) -> _ModelT:
        """Return one row under a database row lock when the backend supports it."""

        return cast(models.QuerySet[_ModelT], self.lock_if_supported()).get(*args, **kwargs)

    def first_per_group(
        self,
        *partition_by: str | BaseExpression | models.F,
        order_by: Sequence[str | BaseExpression | models.F],
        limit: int,
    ) -> Self:
        """Keep the first ``limit`` rows of each group, ranked by one SQL window.

        A group is one distinct value of ``partition_by`` (field paths, annotations
        or expressions). ``order_by`` ranks the rows inside each group and should end
        in a unique column so the kept rows are deterministic. The result keeps this
        queryset's scope, annotations and selection but not its ordering, so an
        inherited ``Meta.ordering`` never joins a grouped selection's ``GROUP BY``;
        callers order the kept rows. Filters chained afterwards apply before the
        ranking, as Django wraps a window filter in an outer query.

        The rank is a selected annotation (``_group_rank``). Callers that need
        both model rows and duplicate column annotations should select ranked
        identities in a subquery, then project the rows outside the window mask.
        Django can add that mask for unselected ordering columns even when the
        rank is selected, collapsing duplicate expressions and shifting converters.
        """

        if not partition_by:
            raise ValueError("first_per_group needs at least one partition.")
        if limit < 1:
            raise ValueError("first_per_group keeps at least one row per group.")
        rank = models.Window(RowNumber(), partition_by=list(partition_by), order_by=list(order_by))
        return cast(Self, self.order_by().annotate(_group_rank=rank).filter(_group_rank__lte=limit))


class AngeeQuerySet(
    AngeeQuerySetMixin[_ModelT],
    ParentAccessQuerySet[_ModelT],
    KeysetQuerySet[_ModelT],
):
    """QuerySet API shared by Angee source and runtime models."""

    def readable_scalar_subquery(
        self,
        field: str,
        *,
        actor: Any = None,
        default: Any = None,
        output_field: models.Field | None = None,
        aggregate: bool = False,
    ) -> models.Expression | models.Subquery:
        """Project one correlated readable value, including under an elevated parent.

        Add correlation predicates before calling. No actor yields no value;
        callers own domain fallbacks and may explicitly coalesce an absent value.
        ``aggregate`` reads under REBAC's eager aggregate scope
        (``scoped_for_aggregate``), the row authorization the aggregate roots
        use, instead of the row scope.
        """

        actor = actor or self.actor() or current_actor()
        readable = self
        if actor is not None:
            bound = self.with_actor(actor)
            readable = bound.scoped_for_aggregate() if aggregate else bound.scoped()
        # The selected field owns the scalar type; only the outer fallback needs
        # a common output type (overriding Subquery changes empty-set compilation).
        scalar = models.Subquery(readable.values(field)[:1])
        if actor is None:
            return models.Value(default, output_field=output_field or scalar.output_field)
        if default is None:
            return scalar
        return Coalesce(
            scalar,
            models.Value(default),
            output_field=output_field or scalar.output_field,
        )

    def readable_count_subquery(
        self, *, actor: Any = None, aggregate: bool = False,
    ) -> models.Expression | models.Subquery:
        """Count a correlated actor-scoped row set's distinct rows, returning zero when empty.

        ``aggregate`` counts under the aggregate roots' eager row scope, as
        :meth:`readable_scalar_subquery` reads.
        """

        rows = self.order_by().annotate(_count_group=models.Value(1)).values("_count_group")
        return rows.annotate(_count=models.Count("pk", distinct=True)).readable_scalar_subquery(
            "_count",
            actor=actor,
            default=0,
            output_field=models.IntegerField(),
            aggregate=aggregate,
        )


class AngeeUnscopedQuerySet(
    AngeeQuerySetMixin[_ModelT],
    TrackedQuerySet[_ModelT],
):
    """Angee queryset API for intentionally permission-naive managers.

    Used by models without REBAC row policy and explicit Django base managers
    whose unfiltered relation reads must retain native Django semantics. It
    composes the library's tracked writes required by a declared base manager.
    """

    def scoped_for_aggregate(self) -> Self:
        """Return this queryset for permission-naive aggregation.

        The manager deliberately supplies no row authorization; aggregation
        preserves that same explicit unscoped policy.
        """

        return self


def __getattr__(name: str) -> Any:
    """Keep historical imports without loading model owners during manager construction."""

    if name in {"MergeableQuerySet", "MergeableUnscopedQuerySet"}:
        return getattr(import_module("angee.base.models.merge"), name)
    if name in {"ClosedUpdateQuerySet", "OwnerDeleteQuerySet"}:
        return getattr(import_module("angee.base.models.persistence"), name)
    raise AttributeError(name)
