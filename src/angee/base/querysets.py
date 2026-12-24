"""Query conveniences shared by scoped and explicitly unscoped managers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Sequence
from contextvars import ContextVar
from itertools import batched
from typing import TYPE_CHECKING, Any, Self, TypeVar, cast

from asgiref.sync import sync_to_async
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import EmptyResultSet, ValidationError
from django.db import connections, models
from django.db.models.expressions import BaseExpression
from django.db.models.functions import Coalesce, RowNumber
from django.db.models.query import ModelIterable
from rebac import (
    KEY_CHUNK,
    PermissionDenied,
    RebacQuerySet,
    TrackedQuerySet,
    current_actor,
    generic_target,
    schema_operation,
)
from rebac import by_key as native_by_key
from rebac.field_backing import canonical_model
from rebac.field_visibility import apply_field_visibility
from rebac.relation_loading import guard_selected_related_instances, selected_related_paths
from rebac.resources import model_resource_type

from angee.base.models.identity import instance_from_public_id
from angee.base.models.parent_access import PARENT_READ_REASON, ParentAccessMixin
from angee.base.models.rules import PersistenceRulesQuerySet
from angee.base.pagination import KeysetOrder, KeysetPage, keyset_signer

if TYPE_CHECKING:
    from angee.base.managers import AngeeManager
    from angee.base.models.base import AngeeModel

_ModelT = TypeVar("_ModelT", bound=models.Model)
_QuerySetT = TypeVar("_QuerySetT", bound=models.QuerySet[Any])


class _ParentReadIterable(ModelIterable):
    """Deliver admitted rows as their reader, with native instance field gates."""

    queryset: AngeeQuerySet[models.Model]

    def __iter__(self) -> Iterator[models.Model]:
        actor = self.queryset.actor()
        mode = self.queryset._effective_field_mode()
        paths = selected_related_paths(self.queryset.model, self.queryset.query.select_related)
        for rows in batched(super().__iter__(), self.chunk_size):
            for row in rows:
                row.with_actor(actor)
                row.with_field_deny(mode)
            apply_field_visibility(rows, model=self.queryset.model, actor=actor, mode=mode)
            guard_selected_related_instances(
                rows, root_model=self.queryset.model, paths=paths, actor=actor, mode=mode,
            )
            yield from rows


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


def owner_write(rows: models.QuerySet[Any], **kwargs: Any) -> int:
    """Update ``rows`` as an owner-validated framework write: a closed collection takes it as ``owner_update``.

    For framework owners that write after their own admission (a retained
    reference's removal, a loader's stamp); every downstream guard still
    applies.
    """

    if isinstance(rows, ClosedUpdateQuerySet):
        return rows.owner_update(**kwargs)
    return rows.update(**kwargs)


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


def query_batch_size(queryset: models.QuerySet[Any], *, width: int = 1) -> int:
    """Bound native key batches by this query's remaining database parameters."""

    connection = connections[queryset.db]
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


class MergeableQuerySet(CanonicalQuerySet[_ModelT]):
    """Operational identities; compose trash and archival scopes independently."""

    def canonical(self) -> Self:
        """Rows that redirect nowhere, plus a retained redirect whose survivor these rows do not reach.

        A redirect is identity, not content: a reader this scope withholds the
        survivor from (an actor's read, a channel filter) still reads the copy it
        does reach, so a merged record never disappears from a reader who could
        see only it.

        The survivor probe stays out of each row's filter: the excluded
        redirects are one uncorrelated set, in which each redirect probes its
        survivor in this scope by key, once per statement. A probe correlated
        to every row is costed into every row by PostgreSQL, although only
        redirects run it, and a whole-table read can then plan as a cross join;
        a ``NOT EXISTS`` anti-join is estimated to match one redirect and does
        the same. The set costs one probe per redirect of the model, also for a
        point read, and stays hashed while its ids fit ``work_mem *
        hash_mem_multiplier`` (about 260,000 at the defaults).
        """

        rows = super().canonical()
        survivors = self.filter(pk=models.OuterRef("merged_into_id")).order_by().values("pk")
        shadowed = self.model._base_manager.filter(merged_into__isnull=False).filter(models.Exists(survivors))
        return rows.exclude(pk__in=shadowed.order_by().values("pk"))

    @staticmethod
    def survivor_id(through: str = "", *, ref: Callable[[str], Any] = models.F) -> Coalesce:
        """Return the survivor id of a row, or of the mergeable row reached through ``through``.

        The survivor id is the id a row redirects to, else its own. Redirects are
        flattened to one hop, so :meth:`redirect_group` of a survivor is exactly the
        rows whose survivor id is its pk. ``ref`` builds each column reference:
        ``F`` within the query, ``OuterRef`` from a subquery.
        """

        return Coalesce(ref(f"{through}merged_into_id"), ref(f"{through}pk"))

    @staticmethod
    def survivor_field(through: str, name: str, *, ref: Callable[[str], Any] = models.F) -> Coalesce:
        """Return column ``name`` of the survivor of the mergeable row reached through ``through``.

        A row pointing at a retired record reads its survivor's value, as if the
        merge had moved it. It is a ``Coalesce``: where the survivor's value is
        null (a survivor with no party), the row's own value reads instead.
        Redirects are flattened to one hop, so the survivor is one join away.
        ``ref`` builds each column reference, as in :meth:`survivor_id`.
        """

        return Coalesce(ref(f"{through}merged_into__{name}"), ref(f"{through}{name}"))

    def redirect_group(self, survivor: _ModelT) -> Self:
        """Return ``survivor`` and the one-hop redirects flattened into it.

        The disjunction probes the primary key and redirect indexes, which suits a
        bounded or per-row lookup; a corpus-wide join keys on :meth:`survivor_ids`.
        """

        return self.filter(models.Q(pk=survivor.pk) | models.Q(merged_into_id=survivor.pk))

    @staticmethod
    def redirect_groups_q(survivors: Any, through: str = "") -> models.Q:
        """Select the rows of the groups of ``survivors``, or rows reaching one through the relation path ``through``.

        A row is in a survivor's group when its key or its redirect
        (``merged_into_id``) is the survivor's; ``survivors`` holds canonical
        primary keys, as for :meth:`redirect_groups`. The arms test rows a
        statement selects otherwise, and negated they exclude the groups. Given a
        subquery, each arm is one hashed test of ``survivors``, which PostgreSQL
        costs into every probe of the row's key; the id union of
        :meth:`redirect_groups` costs far more there, so a statement selecting a
        few rows by key would scan the whole table instead.
        """

        return models.Q(**{f"{through}pk__in": survivors}) | models.Q(**{f"{through}merged_into_id__in": survivors})

    def redirect_groups(self, survivors: Any) -> Self:
        """Return every survivor in ``survivors`` and the one-hop redirects flattened into it.

        ``survivors`` holds canonical primary keys: values, or an uncorrelated
        queryset or ``Subquery`` selecting them. A reader of rows a merge kept on
        retired records selects them through the groups of the survivors it reads.
        Values probe the primary key and redirect indexes (:meth:`redirect_groups_q`).
        A subquery selects ``pk IN`` the id union of the two indexed arms
        instead: PostgreSQL cannot estimate ``IN (subquery) OR IN (subquery)`` and
        plans the selection as a scan of most of the table. A test of rows a
        statement selects otherwise, such as an exclusion, uses the arms
        (:meth:`redirect_groups_q`). A correlated input (an ``OuterRef``)
        is not supported: it sits one query deeper there, so its reference would
        name another query.
        """

        if not hasattr(survivors, "resolve_expression"):
            return self.filter(self.redirect_groups_q(survivors))
        rows = self.model._base_manager.order_by()
        return self.filter(pk__in=rows.filter(pk__in=survivors).values("pk").union(
            rows.filter(merged_into_id__in=survivors).values("pk"), all=True,
        ))

    def survivor_ids(self) -> models.QuerySet[Any]:
        """Return each row's :meth:`survivor_id` as ``survivor``.

        This uncorrelated projection can supply corpus-wide membership tests.
        Correlating it to an outer row can instead cause repeated group scans.
        """

        return self.order_by().values(survivor=self.survivor_id())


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
    RebacQuerySet[_ModelT],
):
    """QuerySet API shared by Angee source and runtime models."""

    _prefetch_done: bool
    _parent_permission = "read"
    _parent_reader: Any = None
    _parent_result_actor: Any = None

    def _clone(self, **kwargs: Any) -> Self:
        clone = super()._clone(**kwargs)
        clone._parent_permission = self._parent_permission
        clone._parent_reader = self._parent_reader
        return clone

    def actor(self) -> Any:
        return super().actor() or self._parent_reader

    def with_actor(self, actor: Any) -> Self:
        rows = super().with_actor(actor)
        rows._parent_reader = None
        if rows._iterable_class is _ParentReadIterable:
            rows._iterable_class = ModelIterable
        return rows

    def with_action(self, action: str) -> Self:
        source = self.with_actor(self._parent_reader) if self._parent_reader is not None else self
        rows = super(AngeeQuerySet, source).with_action(action)
        rows._parent_permission = action
        return rows

    def _combination_root[Q: RebacQuerySet](self, rows: Q) -> Q:
        """A parent's proof covers only its operand. Give the root its reader and admitted action."""

        if self._parent_reader is None:
            return rows
        return rows.with_actor(self._parent_reader).with_action(self._parent_permission)

    def _combinator_query(
        self, combinator: str, *other_qs: Any, all: bool = False,
    ) -> RebacQuerySet[_ModelT]:
        return super(AngeeQuerySet, self._combination_root(self))._combinator_query(combinator, *other_qs, all=all)

    def _combined_scope(self, combined: models.QuerySet[_ModelT]) -> RebacQuerySet[_ModelT]:
        # REBAC restores the left policy even when Django returns the right operand or a base-manager query.
        return self._combination_root(super()._combined_scope(combined))

    def scoped(self) -> Self:
        """Use parent admission at the shared eager-scope boundary.

        An admitted system scope needs no parent filter, so it takes REBAC's own
        eager scope, which pins an enclosing ``system_context`` block's bypass:
        a subquery scoped inside the block still reads unscoped after it ends,
        as it does for a model without a parent.
        """

        if self._reads_through_parent():
            return self.through_parent(permission=self._parent_permission)
        return super().scoped()

    def _reads_through_parent(self) -> bool:
        """Whether this read is admitted through its parent: a parent permission of a parent-access model.

        Set operations use REBAC's per-model operand scopes under the root
        reader and action. Django cannot filter the set result. Boolean
        operators instead produce a filterable query on the same model.
        An admitted system scope needs no parent filter.
        """
        return (
            issubclass(self.model, ParentAccessMixin)
            and not self.query.combinator
            and self.model.uses_parent_permission(self._parent_permission)
            and not self.effective_actor(strict=True)[1]
        )

    def _parent_evaluation(self) -> Self:
        """Adapt Django evaluation to the parent owner through public REBAC scopes."""
        if self._reads_through_parent():
            return self.through_parent(permission=self._parent_permission)
        return self

    @schema_operation
    def _fetch_all(self) -> None:
        # Django's materialization hook covers lists, get(), values(), indexing
        # and prefetch. Keep its cache on the original selection, keyed by its
        # reader; never replace the caller's query with an elevated query. The
        # native operation scope includes parent compilation and field delivery;
        # an ambient evaluator remains owned by its caller's unit of work.
        if not self._reads_through_parent():
            return super()._fetch_all()
        actor = self.effective_actor(strict=True)[0]
        if self._result_cache is None or self._parent_result_actor != actor:
            rows = self._parent_evaluation()
            rows._fetch_all()
            self._result_cache = rows._result_cache
            self._prefetch_done = rows._prefetch_done
            self._parent_result_actor = actor

    def iterator(self, chunk_size: int | None = None) -> Iterator[_ModelT]:
        yield from super(AngeeQuerySet, self._parent_evaluation()).iterator(chunk_size=chunk_size)

    async def aiterator(self, chunk_size: int = 2000) -> AsyncIterator[_ModelT]:
        rows = await sync_to_async(self._parent_evaluation)()
        async for row in super(AngeeQuerySet, rows).aiterator(chunk_size=chunk_size):
            yield row

    def count(self) -> int:
        return super(AngeeQuerySet, self._parent_evaluation()).count()

    def exists(self) -> bool:
        return super(AngeeQuerySet, self._parent_evaluation()).exists()

    def aggregate(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return super(AngeeQuerySet, self._parent_evaluation()).aggregate(*args, **kwargs)

    def resolve_expression(self, *args: Any, **kwargs: Any) -> Any:
        return super(AngeeQuerySet, self._parent_evaluation()).resolve_expression(*args, **kwargs)

    def for_parent(self, parent: AngeeModel, *, actor: Any = None, permission: str = "read") -> Self:
        """Bound children to one canonical parent and admit that parent once."""

        if not issubclass(self.model, ParentAccessMixin):
            raise TypeError(f"{self.model._meta.label} does not declare a parent.")
        if model_resource_type(generic_target(parent).content_type.model_class()) not in self.model.parent_types():
            raise PermissionDenied(f"{self.model._meta.label} does not declare that parent type.")
        source = self.with_actor(actor) if actor is not None else self
        rows = source.filter(**self.model.parent_lookups(parent))
        reader, unscoped = source.effective_actor(strict=True)
        if unscoped:
            return rows
        if not self.model.uses_parent_permission(
            permission, bounded=True
        ) or not self.model.bounded_parent_permission_matches(
            canonical_model(type(parent)) or type(parent), permission
        ):
            return rows.with_action(permission).scoped()
        parent.require_access(self.model.parent_permissions[permission], reader)
        return rows._parent_delivery(reader, permission)

    def for_parents(
        self,
        model: type[models.Model],
        record_ids: Sequence[Any],
        *,
        actor: Any = None,
        permission: str = "read",
    ) -> Self:
        """Read children of these canonical parents, checking only this parent type.

        Supplied ids bound the selection; they never prove permission. The parent
        queryset still admits the reader, including for already scoped pages.
        """
        if not issubclass(self.model, ParentAccessMixin):
            raise TypeError(f"{self.model._meta.label} does not declare a parent.")
        target = canonical_model(model) or model
        pointer = self.model.parent_pointer()
        rows = self.filter(**{
            pointer.ct_field: ContentType.objects.db_manager(self.db).get_for_model(target),
            f"{pointer.fk_field}__in": record_ids,
        })
        manager = cast("AngeeManager", target._default_manager)
        parents = manager.including_trashed().using(self.db).filter(pk__in=record_ids)
        return rows.through_parent(actor=actor, permission=permission, parents=parents)

    def _parent_delivery(self, actor: Any, permission: str) -> Self:
        # Native internal capture retains write guards without an operator-bypass audit.
        rows = self._system_capture(reason=PARENT_READ_REASON)
        rows._parent_reader = actor
        rows._parent_permission = permission
        if rows._iterable_class is ModelIterable:
            rows._iterable_class = _ParentReadIterable
        return rows

    def through_parent(
        self,
        *,
        actor: Any = None,
        permission: str = "read",
        parents: AngeeQuerySet | None = None,
    ) -> Self:
        """Read through native policy, or an explicitly bounded parent proof.

        Parent identities are never discovered by executing the candidate query.
        Explicit, pinned and ambient actors use the native resolution order.
        An admitted system scope needs no filter. Other models retain native
        REBAC scoping, so shared callers can use this verb without type branches.
        """

        rows = self.with_actor(actor) if actor is not None else self
        if not issubclass(self.model, ParentAccessMixin):
            return rows.with_action(permission).scoped()
        reader, unscoped = rows.effective_actor(strict=True)
        if unscoped:
            return rows
        if not self.model.uses_parent_permission(permission, bounded=parents is not None) or (
            parents is not None and not self.model.bounded_parent_permission_matches(parents.model, permission)
        ):
            return rows.with_action(permission).scoped()
        if rows.query.is_empty():
            return rows._parent_delivery(reader, permission)
        candidates = rows._chain()
        low, high = candidates.query.low_mark, candidates.query.high_mark
        candidates.query.clear_limits()
        condition = self.model.parent_filter(candidates, reader, permission, parents=parents)
        admitted = candidates.filter(condition)._parent_delivery(reader, permission)
        admitted.query.set_limits(low, high)
        return admitted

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

    def keyset_page(
        self,
        *,
        order: KeysetOrder,
        cursor_scope: tuple[Any, ...],
        cursor_salt: str = "angee.keyset.v1",
        before_cursor: str | None = None,
        after_cursor: str | None = None,
        through_cursor: str | None = None,
        around: models.Model | None = None,
        limit: int = 50,
    ) -> KeysetPage[_ModelT]:
        """Page this authorized queryset using signed, stable timestamp/PK cuts.

        The caller supplies a prepared, scoped queryset and canonical effective
        query identity in ``cursor_scope`` (root, filters and any variable order).
        Database, model and actor are always included. The salt versions the
        ordering contract. Cuts authorize nothing: each call reevaluates the
        readable queryset, including rows whose anchor was deleted or moved.

        ``before`` is exclusive; ``through`` is an inclusive fixed lower cut.
        ``after`` discovers the nearest newer page and cannot combine with either.
        Return rows newest-first and distinguish an exhausted fixed window from
        history below that window, even when the window is now empty.
        """

        if after_cursor is not None and (before_cursor is not None or through_cursor is not None):
            raise ValueError("after_cursor cannot combine with before_cursor or through_cursor.")
        limit = max(1, min(int(limit), 200))
        actor = self.actor() or current_actor()
        signer = keyset_signer(
            [self.db, self.model._meta.label_lower, *cursor_scope, str(actor)], salt=cursor_salt,
        )
        cursor = before_cursor if before_cursor is not None else after_cursor
        anchor = order.unsign(cursor, signer, self.model._meta.pk) if cursor is not None else None
        lower = order.unsign(through_cursor, signer, self.model._meta.pk) if through_cursor is not None else None
        count = self.count()
        window = self
        if anchor is not None:
            window = window.filter(order.before(anchor) if before_cursor is not None else order.after(anchor))
        if lower is not None:
            window = window.exclude(order.before(lower))
        if around is not None and before_cursor is None and after_cursor is None:
            # Bound the first window around an already authorized record. The
            # domain resolves a message/date; this owner only handles tuple order.
            oldest_first = order.ordering(oldest_first=True)
            newer = list(self.filter(order.after(order.position(around))).order_by(*oldest_first)[: limit // 2])
            upper = order.position(newer[-1] if newer else around)
            window = window.exclude(order.after(upper))
        ascending = after_cursor is not None
        selected = list(window.order_by(*order.ordering(oldest_first=ascending))[: limit + 1])
        has_more = len(selected) > limit
        rows = selected[:limit]
        if ascending:
            rows.reverse()
        below = self.filter(order.before(lower)).exists() if lower is not None else False
        if not rows:
            return KeysetPage(
                rows=[],
                count=count,
                older_cursor=None,
                newer_cursor=None,
                has_older=False,
                has_newer=False,
                has_more_in_window=False,
                has_older_than_through=below,
                has_newer_than_before=self.filter(order.after(anchor)).exists() if anchor is not None else False,
            )
        # Re-fetch the bounded identities through the original queryset so callers
        # retain a composable queryset instead of inheriting this method's probe list.
        return KeysetPage(
            rows=self.filter(pk__in=[row.pk for row in rows]).order_by(*order.ordering()),
            count=count,
            older_cursor=order.sign(rows[-1], signer),
            newer_cursor=order.sign(rows[0], signer),
            has_older=self.filter(order.before(order.position(rows[-1]))).exists(),
            has_newer=self.filter(order.after(order.position(rows[0]))).exists(),
            has_more_in_window=has_more,
            has_older_than_through=below,
            has_newer_than_before=self.filter(order.after(anchor)).exists() if anchor is not None else False,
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


class MergeableUnscopedQuerySet(MergeableQuerySet[_ModelT], AngeeUnscopedQuerySet[_ModelT]):
    """Explicit operational identity API for a model that owns merge redirects."""
