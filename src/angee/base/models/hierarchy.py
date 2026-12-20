"""Materialized paths and guarded subtree moves."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from copy import copy
from typing import TYPE_CHECKING, Any, ClassVar, Self, TypeVar, cast

from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import NotSupportedError, connections, models, router, transaction
from django.db.models import Case, F, Value, When
from django.db.models.functions import Concat, Length, Substr
from rebac import PermissionDenied, system_context
from rebac.actors import current_sudo_reason

from angee.base.fields import FractionalRankField
from angee.base.models.audit import retained_set_null

_HierarchyModelT = TypeVar("_HierarchyModelT", bound="HierarchyMixin")


class _Ancestors:
    """Each node's ancestors along its path, read once for the listed nodes.

    A shared ancestor needs one model copy per source key, like rows repeated by
    a native many-to-many join. Django assigns the resulting lists to the caller's
    ``to_attr``; no request cache or model metadata is changed.
    """

    def get_prefetch_querysets(
        self, instances: list[Any], querysets: list[models.QuerySet[Any]] | None = None,
    ) -> tuple[list[HierarchyMixin], Callable, Callable, bool, str, bool]:
        if not querysets or len(querysets) != 1:
            raise ValueError("Supply one ancestor queryset and to_attr.")
        queryset = querysets[0]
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
        return related, lambda row: sources[id(row)], lambda row: row.pk, False, "_hierarchy_ancestors", False


class HierarchyQuerySet(models.QuerySet[_HierarchyModelT]):
    """Subtree read scopes for models composing :class:`HierarchyMixin`.

    Compose alongside the model's base queryset (e.g.
    ``class LocationQuerySet(HierarchyQuerySet[Location], AngeeQuerySet[Location])``)
    and put it FIRST: the owner's path rewrite skips only this class's write
    guard through ``_write_hierarchy_path``, so any write-guarding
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
        for name in owned & kwargs.keys():
            field = self.model._meta.get_field(name)
            if (
                current_sudo_reason() == "delete.retain" and kwargs[name] is None
                and isinstance(field, models.ForeignKey) and field.null
                and field.remote_field.on_delete is retained_set_null
            ):
                continue
            raise ValidationError("The hierarchy parent, scope and path belong to the saved-row owner.")
        return super().update(**kwargs)

    def bulk_create(self, *args: Any, **kwargs: Any) -> list[_HierarchyModelT]:
        """Require saves to derive paths from persisted row and parent identities."""

        raise ValidationError(
            "Create hierarchy rows through save() or create_forest(); paths belong to the saved-row owner."
        )

    def create_forest(self, rows: Sequence[_HierarchyModelT]) -> list[_HierarchyModelT]:
        """Insert parent-first levels, preserving the caller's input order and authority."""

        rows = list(rows)
        pending = {id(row): row for row in rows}
        if len(pending) != len(rows) or any(row.pk is not None or row.path for row in rows):
            raise ValidationError("A forest requires distinct unsaved rows without paths.")
        self._for_write = True
        using = self.db
        if not connections[using].features.can_return_rows_from_bulk_insert:
            raise NotSupportedError("Forest inserts require bulk-insert primary keys.")
        field = self.model._hierarchy_parent_field()
        parents = {id(row): field.get_cached_value(row, None) for row in rows}
        external = {row.parent_id for row in rows if row.parent_id is not None}
        with transaction.atomic(using=using):
            saved = self.model._locked_nodes(using, external)
            while pending:
                level = [row for key, row in pending.items() if id(parents[key]) not in pending]
                if not level:
                    raise ValidationError("Forest parents must form a tree.")
                for row in level:
                    parent = saved.get(row.parent_id) if row.parent_id is not None else parents[id(row)]
                    if (row.parent_id is not None and parent is None) or (parent and parent.pk is None):
                        raise ValidationError({"parent": "Unknown forest parent."})
                    row.parent = parent
                    row._reject_cross_scope_parent(parent)
                self._rank_level(level, using)
                super().bulk_create(level)
                for row in level:
                    row.path = row._hierarchy_path(row.parent)
                    row._loaded_parent_id = row.parent_id
                    del pending[id(row)]
                with system_context(reason="hierarchy.initialize"):
                    self.model._base_manager.using(using).bulk_update(level, ["path"])
        return rows

    def _rank_level(self, rows: list[_HierarchyModelT], using: str) -> None:
        """Append missing sibling ranks after persisted and explicitly supplied values."""

        for field in self.model._meta.concrete_fields:
            if not isinstance(field, FractionalRankField):
                continue
            groups = {}
            for row in rows:
                groups.setdefault(tuple(field._group(row).items()), []).append(row)
            for group, siblings in groups.items():
                missing = [row for row in siblings if getattr(row, field.attname) is None]
                if not missing:
                    continue
                stored = self.model._base_manager.using(using).filter(**dict(group))
                ranks = [stored.aggregate(rank=models.Max(field.name))["rank"]]
                ranks.extend(getattr(row, field.attname) for row in siblings)
                last = max((rank for rank in ranks if rank is not None), default=None)
                for row in missing:
                    last = field.get_append_rank(last)
                    setattr(row, field.attname, last)


class PatternOpsIndex(models.Index):
    """Keep Django's automatic names for inherited PostgreSQL pattern indexes."""

    def __init__(self, *args: Any, opclasses: Sequence[str] = (), **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.opclasses = tuple(opclasses)


class HierarchyMixin(models.Model):
    """Self-parented records with delimiter-terminated, indexed paths.

    Inherit Meta to keep the prefix index and compose HierarchyQuerySet
    first on the public manager to protect structural writes.
    """

    _hierarchy_move: tuple[models.QuerySet[Any], Any, models.Model] | None = None
    _loaded_parent_id: Any = models.DEFERRED

    @classmethod
    def from_db(cls, db: str, field_names: Collection[str], values: Collection[Any], **kwargs: Any) -> Self:
        row = super().from_db(db, field_names, values, **kwargs)
        row._loaded_parent_id = row.__dict__.get("parent_id", models.DEFERRED)
        return row

    def refresh_from_db(self, using=None, fields=None, from_queryset=None) -> None:
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or {"parent", "parent_id"}.intersection(fields):
            self._loaded_parent_id = self.__dict__.get("parent_id", models.DEFERRED)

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
    def _hierarchy_parent_field(cls) -> models.ForeignKey:
        field = cls._hierarchy_column("parent")
        if not isinstance(field, models.ForeignKey):
            raise ImproperlyConfigured(f"{cls._meta.label}.parent must be a ForeignKey.")
        return field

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

        Models admitting this verb expose ``share``. Scope changes are refused.
        """

        using = router.db_for_write(type(self), instance=self)
        actor, bypass = self.effective_actor(strict=True)
        if self._state.adding or self._state.db != using or (parent is not None and (
            not isinstance(parent, type(self)) or parent._state.adding or parent._state.db != using
        )):
            raise ValidationError("Reparent requires saved rows on the same database.")
        with transaction.atomic(using=using):
            keys = {self.pk} if parent is None else {self.pk, parent.pk}
            locked = type(self)._locked_nodes(using, keys)
            if locked.keys() != keys:
                raise ValidationError("Missing hierarchy row.")
            source = locked[self.pk]
            destination = locked[parent.pk] if parent is not None else None
            if not bypass:
                if not source.with_actor(actor).has_access("share"):
                    raise PermissionDenied("Moving a node requires share permission.")
                if not (destination or source).with_actor(actor).has_access("write"):
                    raise PermissionDenied("Moving a node requires destination write permission.")
            source.parent = destination
            source.sudo(reason="hierarchy.reparent").save(using=using, update_fields={"parent"})
            self.refresh_from_db(using=using)
        return self

    @classmethod
    def _locked_nodes(cls, using: str, keys: set[Any]) -> dict[Any, Self]:
        rows = cls._base_manager.using(using).select_for_update().filter(pk__in=keys).order_by("pk")
        return {row.pk: row for row in rows}

    def save_base(
        self, raw=False, force_insert=False, force_update=False, using=None, update_fields=None,
    ) -> None:
        """Derive paths from the locked row and destination, including deferred saves."""

        using = using or router.db_for_write(type(self), instance=self)
        kwargs = dict(raw=raw, force_insert=force_insert, force_update=force_update,
                      using=using, update_fields=update_fields)
        owner = self._hierarchy_column("path").model
        parent_id = self.__dict__.get("parent_id", models.DEFERRED)
        keys = {self.pk} if self.pk is not None else set()
        if parent_id is not None and parent_id is not models.DEFERRED:
            keys.add(parent_id)
        with transaction.atomic(using=using):
            locked = owner._locked_nodes(using, keys)
            stored = locked.get(self.pk)
            old_path = stored.path if stored else ""
            # An unchanged loaded FK is not a move request. Preserve a concurrent
            # move on an unrelated partial save, but refuse a stale full write.
            if stored and parent_id == self._loaded_parent_id and parent_id is not models.DEFERRED:
                if parent_id != stored.parent_id:
                    if update_fields is None or {"parent", "parent_id", "path"}.intersection(update_fields):
                        raise ValidationError({"parent": "The parent changed. Reload before moving this node."})
                    self.parent_id = self._loaded_parent_id = stored.parent_id
                    parent_id = models.DEFERRED
                    if "path" in self.__dict__:
                        self.path = old_path
            if self.__dict__.get("path", old_path) != old_path:
                raise ValidationError({"path": "The lineage path is persistence-owned."})
            if parent_id is models.DEFERRED and stored:
                parent_id = stored.parent_id
                if parent_id is not None and parent_id not in locked:
                    locked.update(owner._locked_nodes(using, {parent_id}))
            parent = locked.get(parent_id)
            if parent_id is not None and parent is None:
                raise ValidationError({"parent": "Unknown hierarchy parent."})
            if parent is not None and parent.pk == self.pk:
                raise ValidationError({"parent": "A node cannot be moved under itself or a descendant."})
            if parent is not None and "parent_id" in self.__dict__:
                self._hierarchy_parent_field().set_cached_value(self, parent)
            if stored is None:
                self._reject_cross_scope_parent(parent)
                super().save_base(**kwargs)
                path = self._hierarchy_path(parent)
                with system_context(reason="hierarchy.initialize"):
                    self._write_hierarchy_path(owner._base_manager.using(using).filter(pk=self.pk), path)
                self.path = path
                self._loaded_parent_id = parent_id
                return
            scope = {}
            for name in self.hierarchy_scope_fields:
                field = self._hierarchy_column(name)
                value = getattr(stored, field.attname)
                scope[field.attname] = value
                if update_fields is None or {field.name, field.attname}.intersection(update_fields):
                    value = self.__dict__.get(field.attname, value)
                if parent is not None and getattr(parent, field.attname) != value:
                    raise ValidationError({"parent": f"Parent must belong to the same {field.name}."})
                if value != getattr(stored, field.attname) and owner._base_manager.using(using).filter(
                    parent_id=self.pk
                ).exclude(**{field.attname: value}).exists():
                    raise ValidationError("Move or detach this node's children before changing its scope.")
            if stored.parent_id == parent_id and old_path:
                super().save_base(**kwargs)
                self._loaded_parent_id = parent_id
                return
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"parent", "path"}
            self.path = old_path
            self._reject_cycle(parent)
            subtree = owner._base_manager.using(using).select_for_update().filter(**scope)
            if not old_path and subtree.filter(parent_id=self.pk).exists():
                raise ValidationError({"path": "Cannot materialize an unmaterialized node with existing children."})
            subtree = subtree.filter(path__startswith=old_path) if old_path else subtree.filter(pk=self.pk)
            lengths = subtree.order_by("pk").values_list(Length("path"), flat=True)
            new_path = self._hierarchy_path(parent)
            self._validate_hierarchy_path_length(len(new_path) + max(lengths) - len(old_path))
            replacement = Concat(Value(new_path), Substr("path", len(old_path) + 1)) if old_path else Value(new_path)
            self.path = new_path
            self._hierarchy_move = (subtree, replacement, stored)
            ranks = {}
            try:
                if stored.parent_id != parent_id and not raw:
                    # Let FractionalRankField.pre_save append in the destination
                    # group. The resulting rank rides the moved row's CASE.
                    for field in owner._meta.concrete_fields:
                        if not isinstance(field, FractionalRankField) or "parent_id" not in field._group(self):
                            continue
                        rank = self.__dict__.get(field.attname, models.DEFERRED)
                        if rank is not models.DEFERRED and rank != getattr(stored, field.attname):
                            continue
                        ranks[field.attname] = rank
                        setattr(self, field.attname, None)
                        if update_fields is not None:
                            kwargs["update_fields"].add(field.name)
                super().save_base(**kwargs)
                self.validate_hierarchy_move()
                self._loaded_parent_id = parent_id
            except Exception:
                self.path = old_path
                for name, rank in ranks.items():
                    if rank is models.DEFERRED:
                        self.__dict__.pop(name, None)
                    else:
                        setattr(self, name, rank)
                raise
            finally:
                self._hierarchy_move = None

    def _do_update(
        self, base_qs: models.QuerySet[Any], using: str, pk_val: Any,
        values: Sequence[tuple[models.Field, Any, Any]], update_fields: Collection[str] | None,
        forced_update: Any, returning_fields: Sequence[models.Field],
    ) -> list[tuple[Any, ...]]:
        """Combine Django's prepared row values and every subtree path in one statement.

        Django still owns field pre_save, signals, save guards and returned values.
        Only the path-owning table expands to the subtree; CASE keeps all other
        columns (including timestamps and audit stamps) local to the moved row.
        """

        if self._hierarchy_move is None or base_qs.model is not self._hierarchy_column("path").model:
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
            with system_context(reason="hierarchy.reparent"):
                count = self._write_hierarchy_path(subtree, replacement, **updates)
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
            return super(HierarchyQuerySet, queryset).update(path=path_value, **values)
        return queryset.update(path=path_value, **values)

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
        parent = parent_model._base_manager.using(self._state.db).get(pk=self.parent_id)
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
        for field in fields:
            if getattr(self, field.attname) != getattr(parent, field.attname):
                raise ValidationError({"parent": f"Parent must belong to the same {field.name}."})
