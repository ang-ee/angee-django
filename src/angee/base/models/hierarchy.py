"""Reusable abstract model mixins for Angee source models."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from typing import TYPE_CHECKING, Any, ClassVar, Self, TypeVar, cast

from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, NotSupportedError, connection, models, router, transaction
from django.db.models import Case, F, Value, When
from django.db.models.functions import Cast, Concat, Substr
from rebac import PermissionDenied, is_sudo
from rebac.managers import RebacQuerySet

from angee.base.fields.ordering import FractionalRankField
from angee.base.indexes import PatternOpsIndex
from angee.base.models.persistence import PersistenceMixin
from angee.base.models.rules import lock_binding_targets, retained_null, system_write_reason
from angee.base.permissions import instance_actor
from angee.base.prefetch import InstancePrefetch
from angee.base.querysets import AngeeQuerySetMixin, query_batch_size

if TYPE_CHECKING:
    from django.db.models.fetch_modes import FetchMode

    from angee.base.models.base import AngeeModel as _HierarchyBase
else:
    _HierarchyBase = PersistenceMixin

_hierarchy_writers: ContextVar[frozenset[type[models.Model]]] = ContextVar("hierarchy_writers", default=frozenset())
_body_imports: ContextVar[dict[int, models.Model]] = ContextVar("hierarchy_body_imports", default={})


@contextmanager
def _writing_hierarchy(model: type[models.Model]) -> Iterator[None]:
    token = _hierarchy_writers.set(_hierarchy_writers.get() | {model})
    try:
        yield
    finally:
        _hierarchy_writers.reset(token)


_ModelT = TypeVar("_ModelT", bound=models.Model)
_HierarchyModelT = TypeVar("_HierarchyModelT", bound="HierarchyMixin")


class _Ancestors(InstancePrefetch):
    """Each node's ancestors along its path, read once for the listed nodes.

    A shared ancestor needs one model copy per source key, like rows repeated by
    a native many-to-many join. Django assigns the resulting lists to the caller's
    ``to_attr``; no request cache or model metadata is changed.
    """

    single = False

    def related(
        self, instances: list[Any], queryset: models.QuerySet[Any],
    ) -> tuple[list[HierarchyMixin], Callable[[HierarchyMixin], object], Callable[[HierarchyMixin], object]]:
        rows = cast("HierarchyQuerySet[HierarchyMixin]", queryset).ancestors_of(instances).annotate(
            _hierarchy_ancestor_path=F("path"),
        )
        ancestors = {row._hierarchy_ancestor_path: row for row in rows}
        related: list[HierarchyMixin] = []
        sources: dict[int, object] = {}
        for instance in instances:
            for path in instance.ancestor_paths():
                if (ancestor := ancestors.get(path)) is not None:
                    # An in-process copy must retain queryset-bound state.
                    # copy(model) uses pickling hooks, which may strip authority.
                    bound = object.__new__(type(ancestor))
                    bound.__dict__ = ancestor.__dict__.copy()
                    bound._state = copy(ancestor._state)
                    bound._state.fields_cache = ancestor._state.fields_cache.copy()
                    related.append(bound)
                    sources[id(bound)] = instance.pk
        return related, lambda row: sources[id(row)], lambda row: row.pk


class HierarchyQuerySet(models.QuerySet[_HierarchyModelT]):
    """Subtree read scopes for models composing :class:`HierarchyMixin`.

    Compose alongside the model's base queryset (e.g.
    ``class LocationQuerySet(HierarchyQuerySet[Location], AngeeQuerySet[Location])``)
    and put it FIRST: the owner's path rewrite skips only this class's write
    guard through ``owner_update``, so any write-guarding
    queryset composed before it would be skipped too. The subtree vocabulary
    — :meth:`subtree_of` / :meth:`ancestors_of` — reads
    as chainable predicates over the maintained ``path`` column, served by the
    prefix index rather than a client-side ``parent`` walk.
    """

    def subtree_of(self, node: HierarchyMixin) -> Self:
        """Return ``node`` and every descendant (INCLUSIVE), by path prefix.

        A node's own ``path`` is the prefix of every descendant's path and of
        itself, so a single ``LIKE 'path%'`` covers the whole subtree. An
        unmaterialized ``node`` (empty ``path``) matches nothing rather than the
        whole table.
        """

        return cast(Self, self.filter(self.subtree_filter(node)))

    @staticmethod
    def subtree_filter(node: HierarchyMixin) -> models.Q:
        """Inclusive path membership, also usable on structural base-manager rows."""
        return models.Q(path__startswith=node.path) if node.path else models.Q(pk__in=[])

    def ancestors_of(self, node: HierarchyMixin | Iterable[HierarchyMixin]) -> Self:
        """Return proper ancestors of one node or a batch, in one query."""

        nodes = (node,) if isinstance(node, HierarchyMixin) else node
        return cast(Self, self.filter(path__in={path for item in nodes for path in item.ancestor_paths()}))

    def update(self, **kwargs: Any) -> int:
        """Keep parent moves and derived paths on the saved-row owner."""

        owned = {"path", "parent", "parent_id"}
        for name in self.model.hierarchy_scope_fields:
            field = self.model._hierarchy_column(name)
            owned.update((field.name, field.attname))
        if any(
            not retained_null(self.model._hierarchy_column(name), kwargs[name], system_write_reason(self))
            for name in owned & kwargs.keys()
        ):
            raise ValidationError("The hierarchy parent, scope and path belong to the saved-row owner.")
        return super().update(**kwargs)

    def bulk_create(self, *args: Any, **kwargs: Any) -> list[_HierarchyModelT]:
        """Require saves to derive paths from persisted row and parent identities."""

        raise ValidationError(
            "Create hierarchy rows through save() or create_forest(); paths belong to the saved-row owner."
        )

    def create_forest(self, rows: Sequence[_HierarchyModelT]) -> list[_HierarchyModelT]:
        """Insert unsaved rows and derive every parent link and path; return them saved.

        A row's ``parent`` is a saved row (with its path loaded) or another row of
        ``rows``, in the same scope. After inserting each row once, validate every
        path before issuing parent-first UPDATE batches. Every non-empty path is
        valid after each statement. Each row records one creation version, path included.
        No row is saved one by one, so ``save()`` hooks do not run; the caller
        sends what lifecycle signals it owes.
        At the default ``max_length=255``, 19 levels of 12-digit segments fit;
        a deeper forest raises ``ValidationError`` and rolls back, and deeper
        trees require a wider column and a migration in each consumer.
        """

        model = self.model
        field = model._hierarchy_parent_field()
        rows = list(rows)
        if any(row.path for row in rows):
            raise ValidationError({"path": "The lineage path is persistence-owned."})
        if any(row.pk is not None for row in rows):
            raise ValidationError("A forest insert takes unsaved rows.")
        if not connection.features.can_return_rows_from_bulk_insert:
            raise NotSupportedError("A forest insert requires bulk-insert primary keys on this database.")
        members = {id(row) for row in rows}
        parents: dict[int, HierarchyMixin | None] = {}
        for row in rows:
            parent = field.get_cached_value(row, None)
            if parent is not None and not isinstance(parent, HierarchyMixin):
                raise ImproperlyConfigured("Hierarchy parents must compose HierarchyMixin.")
            parents[id(row)] = parent
        ordered: list[_HierarchyModelT] = []
        placed: set[int] = set()
        pending = rows
        while pending:
            ready = [row for row in pending if (parent := parents[id(row)]) is None
                     or id(parent) in placed or (id(parent) not in members and parent.pk is not None)]
            if not ready:
                raise ValidationError("Forest parents must form a tree of these rows and saved rows.")
            ordered.extend(ready)
            placed.update(id(row) for row in ready)
            pending = [row for row in pending if id(row) not in placed]
        scope = [model._hierarchy_column(name).attname for name in model.hierarchy_scope_fields]
        saved_parents = [parent for parent in parents.values() if parent is not None and id(parent) not in members]
        with transaction.atomic(using=self.db), _writing_hierarchy(model), lock_binding_targets(
            saved_parents, using=self.db,
        ) as locked:
            committed = {parent.pk: parent for parent in locked}
            for row in rows:
                parent = parents[id(row)]
                if parent is not None and id(parent) not in members:
                    parent = parents[id(row)] = committed[parent.pk]
                if parent is not None and any(getattr(row, name) != getattr(parent, name) for name in scope):
                    raise ValidationError({"parent": "Parent must belong to the same scope."})
            rank_fields = tuple(
                column for column in model._meta.concrete_fields if isinstance(column, FractionalRankField)
            )
            for column in rank_fields:
                column.allocate_missing_ranks(rows)
            final_ranks = {
                column: tuple(getattr(row, column.attname) for row in rows)
                for column in rank_fields if field in column._unique_context_fields(model)
            }
            # Django refuses an unsaved parent. Stage parent-context ranks too:
            # every insert temporarily occupies the persisted NULL-parent scope.
            for row in rows:
                row.parent = None
            for column, values in final_ranks.items():
                temporary = column.get_temporary_ranks(rows, values)
                for row, rank in zip(rows, temporary, strict=True):
                    setattr(row, column.attname, rank)
            with model.initialize_rows(rows):
                # Below the hierarchy guard and deferred observers: the creation version
                # below records each row with its parent and path.
                super(AngeeQuerySetMixin, cast(AngeeQuerySetMixin, self)).bulk_create(rows)
                for column, values in final_ranks.items():
                    for row, rank in zip(rows, values, strict=True):
                        setattr(row, column.attname, rank)
                # All generated keys are available. Validate even the deepest path before the first UPDATE.
                for row in ordered:
                    row.parent = parents[id(row)]
                    row.path = row._hierarchy_path(row.parent)
                # One filter key plus one key/value CASE pair per initialized column.
                width = 5 + 2 * len(final_ranks)
                size = query_batch_size(self, width=width)
                for by_pk in self._forest_batches(ordered, size):
                    chunk = by_pk.values()
                    # The caller's queryset carries its authority (a sudo) to this write.
                    batch = cast(AngeeQuerySetMixin, self.filter(pk__in=by_pk))
                    super(AngeeQuerySetMixin, batch).update(
                        parent_id=Cast(
                            models.Case(
                                *(models.When(pk=row.pk, then=models.Value(row.parent_id)) for row in chunk),
                                output_field=field.target_field,
                            ),
                            field.target_field,
                        ),
                        path=models.Case(
                            *(models.When(pk=row.pk, then=models.Value(row.path)) for row in chunk),
                            output_field=model._hierarchy_column("path"),
                        ),
                        **{
                            column.name: models.Case(
                                *(models.When(pk=row.pk, then=models.Value(getattr(row, column.attname)))
                                  for row in chunk),
                                output_field=column,
                            )
                            for column in final_ranks
                        },
                    )
        return rows

    @staticmethod
    def _forest_batches(
        ordered: Sequence[_HierarchyModelT], size: int,
    ) -> Iterator[dict[object, _HierarchyModelT]]:
        """Keep parents ahead of children when REBAC splits an UPDATE by ascending primary key."""

        batch: dict[object, _HierarchyModelT] = {}
        for row in ordered:
            parent = batch.get(row.parent_id)
            if len(batch) == size or (parent is not None and parent.pk > row.pk):
                yield batch
                batch = {}
            batch[row.pk] = row
        if batch:
            yield batch

    def owner_update(self, **kwargs: Any) -> int:
        """Protected API: apply an owner-validated write through downstream guards.

        HierarchyMixin owns the selected rows and derived path value; bypass
        only this class's external-write guard after validating the move.
        """

        return super().update(**kwargs)


class HierarchyMixin(_HierarchyBase):
    """Materialized-path tree membership for a self-parented model.

    Adds a ``parent`` self-FK and a maintained ``path`` column of zero-padded,
    delimiter-terminated primary-key segments (``/000000000012/000000000045/``), so
    subtree membership is a prefix test the database serves from an index rather
    than a fact each addon re-derives by walking ``parent`` in the client. The
    terminal delimiter is the correctness guarantee — a ``path`` is a string
    prefix of another exactly when the first node is an ancestor-or-self of the
    second — and the zero-padding (see :attr:`path_segment_width`) keeps segments
    lexically ordered.

    Compose it on a self-parented model, pair it with :class:`HierarchyQuerySet`
    for the ``subtree_of`` / ``ancestors_of`` read scopes, and **inherit its
    ``Meta``** so the concrete table carries the prefix index::

        class Location(HierarchyMixin, AngeeDataModel):
            ...

            class Meta(HierarchyMixin.Meta):
                abstract = False
                app_label = "inventory"
                rebac_resource_type = "inventory/location"

    (Django propagates ``Meta.indexes`` only through ``Meta``-class inheritance,
    not across sibling abstract bases, so a consumer that needs other indexes
    lists ``*HierarchyMixin.Meta.indexes`` alongside its own.)

    :meth:`save` maintains the path: derived from the parent on create, and on
    reparent it rejects a cycle (a new parent inside the node's own subtree) and a
    parent in a different scope (any field the model names in
    :attr:`hierarchy_scope_fields`), then writes the moved parent and the whole
    subtree's paths in one ``update()`` call. REBAC may batch the SQL by key
    and validates the complete move in the transaction. Path maintenance runs unscoped so
    a reparent reaches descendants the acting user cannot read.
    """

    _hierarchy_saved_parent_id: Any = models.DEFERRED
    _hierarchy_move: tuple[models.QuerySet[Any], Any, models.Model] | None = None

    if TYPE_CHECKING:
        # The abstract self-FK has no PK type until its concrete model exists.
        parent_id: object

    _hierarchy_ancestors = _Ancestors()

    @classmethod
    def ancestors_prefetch(cls, queryset: HierarchyQuerySet[Self], *, to_attr: str) -> models.Prefetch:
        """Batch proper ancestors through the supplied scope into a native list.

        Select ``path`` on the requesting nodes. The supplied queryset owns
        authorization, filtering and nested prefetches; related paths remain
        available for matching even when its model fields are deferred.
        """

        return models.Prefetch("_hierarchy_ancestors", queryset=queryset, to_attr=to_attr)

    hierarchy_scope_fields: ClassVar[tuple[str, ...]] = ()
    """Field names a child must share with its parent (e.g. ``("scope",)``).

    A reparent (and a create under a parent) rejects a parent that differs on any
    of these fields, so a subtree never straddles a scope boundary. It is a
    declared contract — generic and iam-free — owned by the consuming model rather
    than probed by column name: a scoped tree declares
    ``hierarchy_scope_fields = ("scope",)``, an unscoped tree leaves it empty. An
    FK is compared by its stored id (the field's ``attname``); a parent must agree
    on every listed field.
    """

    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
    )
    """The parent node, or ``NULL`` for a root; PROTECT keeps a subtree whole."""

    path = models.CharField(max_length=255, default="", editable=False)
    """Maintained root-to-self path of padded pk segments; server-owned.

    ``editable=False`` keeps it out of forms and the auto-CRUD write surface —
    the mixin is its only writer. The column width bounds tree depth: at
    :attr:`path_segment_width` = 12 each segment costs 13 characters, so
    ``max_length=255`` holds ~19 levels — deeper than any ERP location/category
    tree, but a consumer expecting deeper nesting must widen the column. Creation
    and reparenting (including descendant paths) reject overflow with
    ``ValidationError`` before an overlong path reaches the database. Widening
    a concrete column requires a migration in every affected consumer.
    Maintenance writes go through the shared queryset capture path. History
    includes these writes. History replay currently refuses a changed retained
    path, including a reparent revert or restoration of a deleted tree row;
    those operations need replay through the hierarchy owner.
    """

    path_segment_width: ClassVar[int] = 12
    """Zero-pad width for one pk segment.

    Governs lexical ordering only; correctness rests on the terminal delimiter,
    so a primary key wider than this stays correct (it just sorts by raw digits
    within its level). Twelve digits order rows up to a trillion per table.
    """

    PATH_DELIMITER: ClassVar[str] = "/"
    """Segment delimiter; safe because a padded pk segment is digits only."""

    class Meta:
        """Abstract options carrying the prefix-serving ``path`` index."""

        abstract = True
        indexes = (PatternOpsIndex(fields=["path"], opclasses=["varchar_pattern_ops"]),)

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """Keep path rewrites behind every manager's write guards."""

        errors = super().check(**kwargs)
        if cls._meta.abstract:
            return errors
        model = cls
        for manager in model._meta.managers:
            queryset_type = type(manager.get_queryset())
            if not issubclass(queryset_type, HierarchyQuerySet):
                continue
            preceding = queryset_type.__mro__[: queryset_type.__mro__.index(HierarchyQuerySet)]
            if any(not issubclass(owner, HierarchyQuerySet) or "update" in owner.__dict__ for owner in preceding):
                errors.append(
                    checks.Error(
                        f"{model._meta.label}.{manager.name} must compose HierarchyQuerySet "
                        "before every other queryset guard.",
                        hint="Put HierarchyQuerySet first and define update guards in a following queryset base.",
                        obj=model,
                        id="angee.E021",
                    )
                )
        return errors

    @classmethod
    def _hierarchy_column(cls, name: str) -> models.Field:
        field = cls._meta.get_field(name)
        if not isinstance(field, models.Field):
            raise ImproperlyConfigured(f"Hierarchy column {cls._meta.label}.{name} must be a forward field.")
        return field

    @classmethod
    def _hierarchy_owner(cls) -> type[HierarchyMixin]:
        """The table declaring path owns the tree even on a multi-table child."""
        return cast(type[HierarchyMixin], cls._hierarchy_column("path").model)

    @classmethod
    def _hierarchy_parent_field(cls) -> models.ForeignKey:
        field = cls._hierarchy_column("parent")
        if not isinstance(field, models.ForeignKey):
            raise ImproperlyConfigured(f"{cls._meta.label}.parent must be a ForeignKey.")
        return field

    @classmethod
    def from_db(
        cls, db: Any, field_names: Collection[str], values: Collection[Any], *, fetch_mode: FetchMode | None = None,
    ) -> Self:
        """Record the loaded ``parent`` so :meth:`save` can detect a reparent.

        Only when ``parent`` was actually loaded: seeding the baseline off a
        deferred field (``.only(...)``/``.defer(...)`` excluding ``parent``)
        would trigger one extra query per row. :meth:`_hierarchy_needs_repath`
        falls back to the live ``parent_id`` when the baseline is absent, so a
        deferred load simply stays lazy.
        """

        instance = cast(Self, super().from_db(db, field_names, values, fetch_mode=fetch_mode))
        if "parent_id" in field_names:
            instance._hierarchy_saved_parent_id = instance.parent_id
        return instance

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet[Any] | None = None,
    ) -> None:
        """Reload the row, re-syncing the reparent baseline to the loaded ``parent``.

        Without the re-sync a refresh after an external ``parent`` change leaves
        the baseline stale, and the next unrelated ``save()`` would be
        misclassified as a reparent.
        """

        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or "parent" in fields or "parent_id" in fields:
            self._hierarchy_saved_parent_id = self.parent_id

    def ancestor_paths(self) -> list[str]:
        """Return the paths of this node's proper ancestors, root-first.

        Decomposes this node's own ``path`` into the cumulative prefixes at each
        delimiter boundary, dropping the last (the node itself) — so a root node
        yields an empty list.
        """

        delimiter = self.PATH_DELIMITER
        segments = [segment for segment in self.path.split(delimiter) if segment]
        prefix = delimiter
        paths: list[str] = []
        for segment in segments[:-1]:
            prefix += segment + delimiter
            paths.append(prefix)
        return paths

    def is_within(self, other: HierarchyMixin) -> bool:
        """Return whether this node is ``other`` or a descendant of ``other``.

        The test is intentionally inclusive and query-free: the maintained,
        delimiter-terminated ``path`` column is a prefix of exactly its own
        subtree. Empty/unmaterialized paths match nothing so they cannot become
        an accidental whole-tree prefix.
        """

        return bool(self.path and other.path and self.path.startswith(other.path))

    def validate_hierarchy_parent(self) -> None:
        """Validate this row's parent against its scope and cycle rules before a write."""

        parent = self._hierarchy_parent()
        self._reject_cross_scope_parent(parent)
        self._reject_cycle(parent)

    def validate_hierarchy_move(self) -> None:
        """Validate the rewritten subtree inside the move's transaction.

        Capabilities extend this hook for invariants that depend on final paths;
        a refusal rolls back the whole move and restores this row's path.
        """

    def reparent(self, parent: Self | None) -> Self:
        """Move within this scope with share on the source and write on the destination.

        Models admitting this verb declare ``hierarchy.reparent`` as a binding
        move reason and expose ``share``. Scope changes remain unsupported.
        """

        actor = instance_actor(self)
        with transaction.atomic(), lock_binding_targets([self, *([] if parent is None else [parent])]) as rows:
            locked = next(row for row in rows if row.pk == self.pk)
            locked.require_access("share", actor)
            if parent is not None:
                parent = next(row for row in rows if row.pk == parent.pk)
                parent.require_access("write", actor)
            else:
                locked.require_access("write", actor)
            locked.parent = parent
            locked.sudo(reason="hierarchy.reparent").save(update_fields=("parent",))
            self.refresh_from_db()
        return self

    def transplant(self, parent: Self | None, **scope: Any) -> None:
        """Move this node and its whole subtree into another scope, under ``parent`` there or as a root.

        The admitted scope change (:meth:`_validate_hierarchy_scope` refuses one
        row at a time, which would strand a subtree), for system work only: under
        this node's lock, every row of its subtree takes the new ``scope`` values
        in one owner write, then this node re-parents through :meth:`save`, which
        rejects a cycle or a parent of another scope and re-paths the subtree. One
        transaction holds both, so a refusal leaves the subtree where it was. The
        written columns still answer to the model's persistence rules under the
        current system reason.
        """

        if not is_sudo():
            raise PermissionDenied("A transplant requires a system boundary.")
        if set(scope) != set(self.hierarchy_scope_fields):
            raise ValueError(f"A transplant names every scope field: {', '.join(self.hierarchy_scope_fields)}.")
        owner = self._hierarchy_owner()
        columns = {self._hierarchy_column(name).attname: value for name, value in scope.items()}
        rows = owner.system_queryset(lock=("self",))
        if isinstance(rows, RebacQuerySet) and (reason := system_write_reason(self)) is not None:
            rows = rows.sudo(reason=reason)
        try:
            with transaction.atomic():
                path = rows.filter(pk=self.pk).values_list("path", flat=True).get()
                if not path:
                    raise ValidationError({"path": "Cannot transplant an unmaterialized node."})
                with _writing_hierarchy(owner):
                    cast(HierarchyQuerySet[Any], rows.filter(path__startswith=path)).owner_update(**columns)
                self.refresh_from_db()
                self.parent = parent
                self.save(update_fields=("parent",))
        except IntegrityError as error:
            # A rule of the new scope (one ranked child per parent, say) refuses the move instead of failing it.
            raise ValidationError({"parent": "This branch breaks one of the new scope's rules."}) from error

    @classmethod
    def unite_branches(
        cls, rows: models.QuerySet[Any], *, staying: Collection[Any], partners: Mapping[Any, Any], **scope: Any,
    ) -> None:
        """Re-scope the branches of ``rows`` a merge's ``UNITE`` moves, parents first, under their parents' partners.

        ``staying`` rows (pairs to fold, redirects) keep their side; one whose
        parent moves first leaves for a root of its side. Every other row moves
        with the branch it tops: a top whose parent stays moves under that
        parent's partner, or to a root where the parent has none. ``scope`` gives
        the scope values the moved reference columns take; the rest are each row's
        own.
        """

        nodes = {row.pk: row for row in rows.order_by("path", "pk")}
        for row in nodes.values():
            if row.pk in staying and row.parent_id in nodes and row.parent_id not in staying:
                row.refresh_from_db()
                row.parent = None
                row.save(update_fields=("parent",))
        for row in nodes.values():
            if row.pk in staying or (row.parent_id in nodes and row.parent_id not in staying):
                continue
            row.refresh_from_db()
            row.transplant(
                partners.get(row.parent_id),
                **{name: scope.get(name, getattr(row, name)) for name in cls.hierarchy_scope_fields},
            )

    merge_contract_references: ClassVar[frozenset[str] | None] = frozenset({"parent"})

    @classmethod
    def merge_contract(cls, reference: Any, rows: models.QuerySet[Any], *, survivor: Any) -> None:
        """Move a merged node's children under its survivor through the hierarchy, which re-paths them.

        Only children of the survivor's scope move: a pair a ``UNITE`` folds
        across scopes keeps its side's remaining children (pairs it already
        folded, now redirects) where they are.
        """

        del reference
        fields = [cls._hierarchy_column(name).attname for name in cls.hierarchy_scope_fields]
        for child in rows.filter(**{name: getattr(survivor, name) for name in fields}).order_by("pk"):
            child.parent = survivor
            child.save(update_fields=("parent",))

    def validate_persistence(self, previous, *, fields, reason):
        """Only this owner derives tree columns, including through the base manager."""

        # create_forest initializes its freshly inserted rows in the same
        # transaction. Their empty path distinguishes them from committed trees.
        initializing = previous is not None and not previous.path and type(self) in _hierarchy_writers.get()
        super().validate_persistence(previous, fields=fields - {"parent_id"} if initializing else fields, reason=reason)
        owned = {"path", "parent_id", *(self._hierarchy_column(name).attname for name in self.hierarchy_scope_fields)}
        if type(self) not in _hierarchy_writers.get() and any(
            not retained_null(self._hierarchy_column(name), getattr(self, name), reason) for name in owned & fields
        ):
            raise ValidationError("The hierarchy parent, scope and path belong to the saved-row owner.")

    def save_base(
        self, raw=False, force_insert=False, force_update=False, using=None, update_fields=None,
    ) -> None:
        """Derive the path under the same locks on ordinary, direct and raw saves."""

        if raw:
            self.validate_raw_persistence(system_write_reason(self))
            if (stored := _body_imports.get().get(id(self))) is not None:
                self._validate_imported_body(stored)
                with _writing_hierarchy(type(self)):
                    super().save_base(raw, force_insert, force_update, using, update_fields)
                return
        using = using or router.db_for_write(type(self), instance=self)
        kwargs = dict(raw=raw, force_insert=force_insert, force_update=force_update,
                      using=using, update_fields=update_fields)
        owner = self._hierarchy_owner()
        targets = []
        with transaction.atomic(using=using, savepoint=not raw):
            if self.pk is not None and owner.system_queryset().using(using).filter(pk=self.pk).exists():
                targets.append(owner(pk=self.pk))
            if self.parent_id is not None:
                targets.append(owner(pk=self.parent_id))
            with lock_binding_targets(targets, using=using) as locked:
                stored = next((row for row in locked if row.pk == self.pk), None)
                # A caller may carry the committed path, never supply a new one.
                # Check before reparenting replaces the in-memory path.
                if "path" in self.__dict__ and self.path != (stored.path if stored else ""):
                    raise ValidationError({"path": "The lineage path is persistence-owned."})
                parent = next((row for row in locked if row.pk == self.parent_id), None)
                if parent is not None:
                    self._hierarchy_parent_field().set_cached_value(self, parent)
                if stored is not None:
                    self._hierarchy_saved_parent_id = stored.parent_id
                with _writing_hierarchy(type(self)):
                    if raw and stored is not None and owner is not type(self):
                        # A loader may add an MTI body to an existing tree row.
                        # Django's raw save writes only the child table; it may
                        # not claim a different parent or scope for that body.
                        self._validate_imported_body(stored)
                        super().save_base(**kwargs)
                    elif stored is None:
                        self._save_created(**kwargs)
                    else:
                        self._validate_hierarchy_scope(update_fields)
                        if self._hierarchy_needs_repath():
                            path = self.path
                            try:
                                self._save_reparented(stored, **kwargs)
                                self.validate_hierarchy_move()
                            except Exception:
                                self.path = path
                                raise
                        else:
                            self._reject_cross_scope_parent(parent)
                            super().save_base(**kwargs)
        if "parent_id" in self.__dict__:
            self._hierarchy_saved_parent_id = self.parent_id

    def _validate_imported_body(self, stored: models.Model) -> None:
        inherited = (
            "path", "parent_id", *(self._hierarchy_column(name).attname for name in self.hierarchy_scope_fields),
        )
        if any(getattr(self, name) != getattr(stored, name) for name in inherited):
            raise ValidationError("An imported body must retain its tree row's path, parent and scope.")

    @classmethod
    @contextmanager
    def import_bodies(cls, bodies: Sequence[Self], *, using: str) -> Iterator[None]:
        """Hold one batch of existing tree rows while importing only their MTI bodies.

        Each raw save still checks its scope, its inherited values and the model's
        persistence rules. Sharing these locked rows avoids a lock/read per body;
        Django retains ownership of child insertion, signals and history.
        """

        owner = cls._hierarchy_owner()
        if owner is cls:
            raise ValueError("Body imports require a multi-table child of a hierarchy row.")
        for body in bodies:
            body.validate_raw_persistence(system_write_reason(body))
        with lock_binding_targets([owner(pk=body.pk) for body in bodies], using=using) as locked:
            by_pk = {row.pk: row for row in locked}
            token = _body_imports.set({**_body_imports.get(), **{id(body): by_pk[body.pk] for body in bodies}})
            try:
                yield
            finally:
                _body_imports.reset(token)

    def _validate_hierarchy_scope(self, update_fields: Iterable[str] | None) -> None:
        """A scope edit must keep the parent and existing children in one scope.

        Moving an entire tree between owners requires its own admitted verb;
        changing one row must never silently move or strand its descendants.
        """

        fields = [self._hierarchy_column(name) for name in self.hierarchy_scope_fields]
        touched = [field for field in fields if field.attname in self.__dict__ and (
            update_fields is None or field.name in update_fields or field.attname in update_fields
        )]
        if not touched:
            return
        rows = type(self).system_queryset(lock=("self",))
        stored = rows.filter(pk=self.pk).values(*(field.attname for field in touched)).get()
        changed = {field.attname: getattr(self, field.attname) for field in touched
                   if stored[field.attname] != getattr(self, field.attname)}
        if not changed:
            return
        self._reject_cross_scope_parent(self._hierarchy_parent())
        if rows.filter(parent_id=self.pk).exclude(**changed).exists():
            raise ValidationError("Move or detach this node's children before changing its scope.")

    def _save_created(self, *args: Any, **kwargs: Any) -> None:
        """Insert the row in :meth:`save`'s transaction, then derive its ``path`` from the parent's committed path."""

        with type(self).initialize_rows([self]) as deferred:
            super().save_base(*args, **kwargs)
            parent = self._hierarchy_parent()
            if parent is not None:
                # Re-read the parent's committed path under lock before deriving the
                # child prefix: a create racing a reparent of that parent would
                # otherwise bake in a stale prefix that the reparent's cascade never
                # reaches (the new row is not yet under the old prefix it rewrites).
                fresh = self._locked_paths([parent.pk])
                if parent.pk in fresh:
                    parent.path = fresh[parent.pk]
            self._reject_cross_scope_parent(parent)
            new_path = self._hierarchy_path(parent)
            if new_path != self.path:
                rows = type(self).system_queryset().filter(pk=self.pk)
                if deferred:
                    # Below the hierarchy guard and deferred observers: the
                    # creation version records the path with the row.
                    super(AngeeQuerySetMixin, cast(AngeeQuerySetMixin, rows)).update(path=new_path)
                else:
                    self._write_hierarchy_path(rows, new_path)
                self.path = new_path

    def _save_reparented(self, stored: models.Model, **kwargs: Any) -> None:
        """Prepare one parent-and-subtree write, retaining Django's save lifecycle."""

        # A reparent is defined by the moved ``parent``, so persist it (and the
        # derived ``path``) even under a partial ``update_fields`` that named
        # neither — otherwise the FK and the cascaded paths would diverge.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = set(update_fields) | {"parent", "path"}
        old_path = self._lock_moved_paths()
        owner = self._hierarchy_owner()
        subtree = owner.system_queryset(lock=("self",)).using(kwargs["using"]).filter(**{
            self._hierarchy_column(name).attname: getattr(stored, self._hierarchy_column(name).attname)
            for name in self.hierarchy_scope_fields
        })
        if isinstance(subtree, RebacQuerySet) and (reason := system_write_reason(self)) is not None:
            subtree = subtree.sudo(reason=reason)
        if not old_path and owner.system_queryset().using(kwargs["using"]).filter(parent_id=self.pk).exists():
            raise ValidationError({"path": "Cannot materialize an unmaterialized node with existing children."})
        # Empty paths hold only their own row, never the whole table via LIKE '%'.
        subtree = subtree.filter(path__startswith=old_path) if old_path else subtree.filter(pk=self.pk)
        descendant_paths = list(subtree.order_by("pk").values_list("path", flat=True))
        parent = self._hierarchy_parent()
        self._reject_cycle(parent)
        self._reject_cross_scope_parent(parent)
        new_path = self._hierarchy_path(parent)
        if descendant_paths:
            self._validate_hierarchy_path_length(
                len(new_path) + max(len(path) - len(old_path) for path in descendant_paths)
            )
        self.path = new_path
        replacement = Concat(Value(new_path), Substr("path", len(old_path) + 1)) if old_path else Value(new_path)
        self._hierarchy_move = (subtree, replacement, stored)
        try:
            super().save_base(**kwargs)
        finally:
            self._hierarchy_move = None

    def _do_update(
        self,
        base_qs: models.QuerySet[Self],
        using: str | None,
        pk_val: Any,
        values: Collection[tuple[models.Field, type[models.Model] | None, Any]],
        update_fields: Iterable[str] | None,
        forced_update: bool,
        returning_fields: Sequence[models.Field],
    ) -> list[Sequence[Any]]:
        """Combine Django's prepared row values and every subtree path in one update call.

        Django still owns field pre_save, signals, save guards and returned values.
        Only the path-owning table expands to the subtree; CASE keeps all other
        columns (including timestamps and audit stamps) local to the moved row.
        """

        if self._hierarchy_move is None or base_qs.model is not self._hierarchy_owner():
            return super()._do_update(base_qs, using, pk_val, values, update_fields, forced_update, returning_fields)
        subtree, replacement, stored = self._hierarchy_move
        # A full save prepares unchanged columns too. Do not turn those into
        # collection edits of fields whose owning verb closes bulk writes.
        updates = {
            field.attname: Case(
                When(
                    pk=pk_val,
                    then=value if hasattr(value, "resolve_expression") else Value(value, output_field=field),
                ),
                default=F(field.attname), output_field=field,
            )
            for field, _model, value in values
            if field.name != "path" and (
                hasattr(value, "resolve_expression") or value != getattr(stored, field.attname)
            )
        }
        try:
            count = self.save_update(lambda: self._write_hierarchy_path(subtree, replacement, **updates))
        finally:
            # The next save from a receiver must use its own committed state.
            self._hierarchy_move = None
        if not count:
            return []
        if returning_fields:
            return list(base_qs.filter(pk=pk_val).values_list(*(field.attname for field in returning_fields)))
        return [()]

    def _write_hierarchy_path(
        self,
        queryset: models.QuerySet[Any],
        path_value: Any,
        **values: Any,
    ) -> int:
        """Rewrite the caller's system-scoped queryset inside its atomic block.

        Skip only the hierarchy's external-write guard; the remaining queryset
        chain, including REBAC, still owns authorization and persistence.
        """

        if isinstance(queryset, HierarchyQuerySet):
            with _writing_hierarchy(queryset.model):
                return queryset.owner_update(path=path_value, **values)
        return queryset.update(path=path_value, **values)

    def _lock_moved_paths(self) -> str:
        """Row-lock this node and its new parent, refreshing committed paths.

        Two overlapping reparents interleaving on stale in-memory paths is the
        classic materialized-path hazard, so the moved node and its new parent are
        read under the queryset's row-lock owner and their committed paths replace
        the in-memory ones before validation and the cascade prefix derive from
        them. Returns this row's committed (old) path.
        """

        pks = [self.pk] if self.parent_id is None else [self.pk, self.parent_id]
        fresh = self._locked_paths(pks)
        self.path = fresh.get(self.pk, self.path)
        if self.parent_id is not None and self.parent_id in fresh:
            parent = self._hierarchy_parent()
            if parent is not None:
                parent.path = fresh[self.parent_id]
        return self.path

    def _locked_paths(self, pks: list[Any]) -> dict[Any, str]:
        """Return committed paths, serializing overlapping moves when supported."""

        reader = type(self).system_queryset(lock=("self",))
        return dict(reader.filter(pk__in=pks).values_list("pk", "path"))

    def _hierarchy_needs_repath(self) -> bool:
        """Return whether an existing row's ``parent`` moved (or its path is unset)."""

        # An unrelated deferred save must not load tree columns into its UPDATE.
        if "path" in self.__dict__ and not self.path:
            return True
        if "parent_id" not in self.__dict__:
            return False
        if self._hierarchy_saved_parent_id is not models.DEFERRED:
            return self._hierarchy_saved_parent_id != self.parent_id
        # A deferred load (``.only(...)`` excluding ``parent``) carries no baseline,
        # so a reparent would be invisible if we compared ``parent_id`` to itself.
        # Fetch the committed ``parent_id`` from the row to compare against the
        # in-memory FK the caller may have moved.
        return self._hierarchy_committed_parent_id() != self.parent_id

    def _hierarchy_committed_parent_id(self) -> Any:
        """Return this row's committed ``parent_id`` from the database."""

        return (
            type(self).system_queryset()
            .filter(pk=self.pk)
            .values_list("parent_id", flat=True)
            .first()
        )

    def _hierarchy_parent(self) -> HierarchyMixin | None:
        """Return the persisted parent, preserving Django's relation cache."""

        if self.parent_id is None:
            return None
        field = self._hierarchy_parent_field()
        if field.is_cached(self):
            parent = field.get_cached_value(self)
            if parent is not None and not parent._state.adding:
                return cast("HierarchyMixin", parent)
        parent_model = field.related_model
        if parent_model is None or not issubclass(parent_model, HierarchyMixin):
            raise ImproperlyConfigured("Hierarchy parents must compose HierarchyMixin.")
        parent = parent_model.system_queryset().get(pk=self.parent_id)
        field.set_cached_value(self, parent)
        return cast("HierarchyMixin", parent)

    def _hierarchy_path(self, parent: HierarchyMixin | None) -> str:
        """Return this node's derived path under ``parent`` (a root when ``None``)."""

        prefix = (parent.path or self.PATH_DELIMITER) if parent is not None else self.PATH_DELIMITER
        path = prefix + f"{self.pk:0{self.path_segment_width}d}{self.PATH_DELIMITER}"
        self._validate_hierarchy_path_length(len(path))
        return path

    def _validate_hierarchy_path_length(self, length: int) -> None:
        """Reject paths that the concrete model's column cannot persist."""

        limit = self._hierarchy_column("path").max_length
        if limit is not None and length > limit:
            raise ValidationError({"parent": "Hierarchy depth exceeds the path column's maximum length."})

    def _reject_cycle(self, parent: HierarchyMixin | None) -> None:
        """Reject a reparent whose new parent is this node or one of its descendants."""

        if parent is None or not self.path:
            return
        if parent.path.startswith(self.path):
            raise ValidationError({"parent": "A node cannot be moved under itself or a descendant."})

    def _reject_cross_scope_parent(self, parent: HierarchyMixin | None) -> None:
        """Reject a parent that differs on any declared :attr:`hierarchy_scope_fields`."""

        if parent is None:
            return
        if not self.hierarchy_scope_fields:
            return
        fields = [self._hierarchy_column(name) for name in self.hierarchy_scope_fields]
        # The parent is a row of the hierarchy's own model; a multi-table child
        # of it may not have a row in this model's table.
        committed = type(parent).system_queryset().filter(pk=parent.pk).values(
            *(field.attname for field in fields),
        ).get()
        for field in fields:
            if getattr(self, field.attname) != committed[field.attname]:
                raise ValidationError({"parent": f"Parent must belong to the same {field.name}."})
