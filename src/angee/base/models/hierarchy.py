"""Materialized paths maintained by the tree's create and reparent operations."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from graphlib import CycleError, TopologicalSorter
from typing import Any, ClassVar, Self, cast

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from django.db.models import Case, F, Value, When
from django.db.models.base import ModelBase
from django.db.models.functions import Cast, Concat, Substr
from rebac import system_context

from angee.base.indexes import PatternOpsIndex
from angee.base.managers import AngeeManager
from angee.base.models.access import RecordAccessMixin
from angee.base.models.persistence import PersistenceMixin
from angee.base.permissions import instance_actor
from angee.base.prefetch import InstancePrefetch
from angee.base.querysets import AngeeQuerySet
from angee.base.writes import copy_bound_row, locked_rows, system_write_reason

_tree_writer: ContextVar[tuple[models.QuerySet[Any], str] | None] = ContextVar("angee_tree_writer", default=None)


class _Ancestors(InstancePrefetch):
    single = False

    def related(
        self, instances: list[HierarchyMixin], queryset: models.QuerySet[Any],
    ) -> tuple[list[HierarchyMixin], Callable[[HierarchyMixin], object], Callable[[HierarchyMixin], object]]:
        rows = cast("HierarchyQuerySet[HierarchyMixin]", queryset)
        ancestors = {
            row.ancestor_match_path: row
            for row in rows.ancestors_of(instances).annotate(ancestor_match_path=F("path"))
        }
        result = []
        owners = {}
        for node in instances:
            for path in node.ancestor_paths():
                if path in ancestors:
                    row = copy_bound_row(ancestors[path])
                    owners[id(row)] = node.pk
                    result.append(row)
        return result, lambda row: owners[id(row)], lambda row: row.pk


@contextmanager
def _creating(rows: Iterable[HierarchyMixin], using: str) -> Iterator[None]:
    """Restore each new node's identity and parent link if its tree cannot be created."""
    original = [(row, copy_bound_row(row)) for row in rows]
    try:
        with transaction.atomic(using=using):
            yield
    except Exception:
        for row, snapshot in original:
            row.__dict__ = vars(snapshot)
        raise


class HierarchyQuerySet[Node: HierarchyMixin](AngeeQuerySet[Node]):
    """Scope a query to the tree paths visible through its own manager."""

    def subtree_of(self, node: HierarchyMixin) -> Self:
        return self.filter(self.subtree_filter(node))

    @staticmethod
    def subtree_filter(node: HierarchyMixin) -> models.Q:
        return models.Q(path__startswith=node.path) if node.path else models.Q(pk__in=())

    def ancestors_of(self, node: HierarchyMixin | Iterable[HierarchyMixin]) -> Self:
        nodes = (node,) if isinstance(node, HierarchyMixin) else node
        return self.filter(path__in={path for item in nodes for path in item.ancestor_paths()})

    def create_forest(self, rows: Sequence[Node]) -> list[Node]:
        """Save each new row once, with parents before descendants."""
        if any(not row._state.adding for row in rows):
            raise ValidationError("A forest can contain only new rows.")
        nodes = {id(row): row for row in rows}
        if len(nodes) != len(rows):
            raise ValidationError("A forest cannot contain the same object twice.")
        relation = self.model._meta.get_field("parent")
        parents = {key: relation.get_cached_value(row, None) for key, row in nodes.items()}
        graph = {
            key: (id(parent),) if id(parent) in nodes else ()
            for key, parent in parents.items()
        }
        try:
            order = tuple(TopologicalSorter(graph).static_order())
        except CycleError as error:
            raise ValidationError({"parent": "Forest parents contain a cycle."}) from error
        self._for_write = True
        with _creating(rows, self.db):
            for key in order:
                row = nodes[key]
                parent = parents[key]
                if id(parent) in nodes:
                    row.parent = parent
                self.insert(row)
        return list(rows)


class HierarchyMixin(PersistenceMixin):
    """A protected self-parent relation with a prefix-indexed path."""

    hierarchy_scope_fields: ClassVar[tuple[str, ...]] = ()
    path_segment_width: ClassVar[int] = 12
    PATH_DELIMITER: ClassVar[str] = "/"

    parent = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="children")
    path = models.CharField(max_length=255, default="", editable=False)
    objects = AngeeManager.from_queryset(HierarchyQuerySet)()
    _hierarchy_ancestors = _Ancestors()

    class Meta:
        abstract = True
        indexes = (PatternOpsIndex(fields=["path"], opclasses=["varchar_pattern_ops"]),)

    @classmethod
    def ancestors_prefetch(cls, queryset: HierarchyQuerySet[Self], *, to_attr: str) -> models.Prefetch:
        return models.Prefetch("_hierarchy_ancestors", queryset=queryset, to_attr=to_attr)

    def ancestor_paths(self) -> list[str]:
        return [
            self.path[: index + 1]
            for index, character in enumerate(self.path)
            if character == self.PATH_DELIMITER and 0 < index < len(self.path) - 1
        ]

    def is_within(self, other: HierarchyMixin) -> bool:
        return bool(other.path and self.path.startswith(other.path))

    @classmethod
    def _path_owner(cls) -> type[HierarchyMixin]:
        owner = cls._meta.get_field("path").model
        if not issubclass(owner, HierarchyMixin):
            raise ImproperlyConfigured("The concrete path table must own hierarchy persistence.")
        return owner

    @classmethod
    def _scope_columns(cls) -> frozenset[str]:
        return frozenset(cls._meta.get_field(name).attname for name in cls.hierarchy_scope_fields)

    def _path_from(self, parent: HierarchyMixin | None) -> str:
        if type(self.pk) is not int or self.pk < 0 or len(str(self.pk)) > self.path_segment_width:
            raise ValidationError({"path": "Hierarchy keys must fit a nonnegative decimal path segment."})
        prefix = self.PATH_DELIMITER if parent is None else parent.path
        segment = f"{self.pk:0{self.path_segment_width}d}"
        path = prefix + segment + self.PATH_DELIMITER
        self._check_path_length(len(path))
        return path

    def _check_path_length(self, length: int) -> None:
        limit = self._meta.get_field("path").max_length
        if limit is not None and length > limit:
            raise ValidationError({"parent": "Hierarchy depth exceeds the path column's maximum length."})

    def _validate_parent(self, parent: HierarchyMixin | None) -> None:
        if parent is None:
            return
        if not parent.path:
            raise ValidationError({"parent": "The parent must have a persisted hierarchy path."})
        if parent.is_within(self):
            raise ValidationError({"parent": "A node cannot contain its own parent."})
        if any(getattr(self, name) != getattr(parent, name) for name in self._scope_columns()):
            raise ValidationError({"parent": "The parent must belong to the same scope."})

    def validate_hierarchy_parent(self) -> None:
        """Validate a proposed parent against the saved tree and its scope."""
        alias = self._state.db or router.db_for_write(type(self), instance=self)
        owner = self._path_owner()
        parent = owner._base_manager.using(alias).get(pk=self.parent_id) if self.parent_id is not None else None
        self._validate_parent(parent)

    def validate_hierarchy_move(self) -> None:
        """Let model owners validate the resulting subtree before the move commits."""

    @classmethod
    def _nodes_under_root_locks(cls, keys: set[Any], *, using: str) -> dict[Any, HierarchyMixin]:
        """Hold the current root of every affected node until the transaction ends."""
        if not keys:
            return {}
        table = cls._path_owner()._base_manager.using(using)
        nodes = table.in_bulk(keys)
        if nodes.keys() != keys or any(not row.path for row in nodes.values()):
            raise ValidationError({"parent": "Every hierarchy target must already be materialized."})
        root_paths = {
            row.PATH_DELIMITER + row.path.split(row.PATH_DELIMITER, 2)[1] + row.PATH_DELIMITER
            for row in nodes.values()
        }
        roots = locked_rows(table.filter(path__in=root_paths))
        nodes = table.in_bulk(keys)
        if {row.path for row in roots} != root_paths or nodes.keys() != keys or any(
            not any(row.is_within(root) for root in roots) for row in nodes.values()
        ):
            raise ValidationError({"parent": "The tree changed while it was being locked. Reload and retry."})
        return nodes

    @classmethod
    def _has_locked_update_scope(cls, rows: models.QuerySet[Any], *, fields: frozenset[str]) -> bool:
        scope = _tree_writer.get()
        return bool(
            scope is not None and "path" in fields and scope[0].model is cls
            and scope[0].db == rows.db and scope[0].query.where == rows.query.where
        ) or super()._has_locked_update_scope(rows, fields=fields)

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        super().validate_persistence(previous, fields=fields, reason=reason)
        scope = _tree_writer.get()
        owner_write = scope is not None and scope[0].model is type(self) and scope[1] == reason
        if owner_write:
            return
        if previous is None:
            if self.path:
                raise ValidationError({"path": "The hierarchy path is assigned on creation."})
            if not self._state.adding or self.parent_id is not None:
                self.validate_hierarchy_parent()
            return
        columns = {"path", "parent_id"} | self._scope_columns()
        if any(getattr(self, name) != getattr(previous, name) for name in fields & columns):
            raise ValidationError("Change hierarchy membership through its owning reparent operation.")

    @classmethod
    def validate_bulk_insert(
        cls, candidates: list[Any], *, fields: frozenset[str], reason: str | None,
    ) -> None:
        raise ValidationError("Create hierarchy rows with save() or create_forest().")

    def validate_raw_persistence(self, reason: str | None) -> None:
        raise ValidationError("Create hierarchy rows with save() or create_forest().")

    @staticmethod
    def _rewrite(rows: models.QuerySet[Any], *, reason: str, **fields: Any) -> int:
        with system_context(reason=reason), _tree_writer.set((rows, reason)):
            return rows.update(**fields)

    def save_base(
        self, raw: bool = False, force_insert: bool | tuple[ModelBase, ...] = False, force_update: bool = False,
        using: str | None = None, update_fields: Iterable[str] | None = None,
    ) -> None:
        if raw:
            self.validate_raw_persistence(system_write_reason(self))
        alias = using or router.db_for_write(type(self), instance=self)
        if not self._state.adding:
            if force_insert:
                raise ValidationError("Create a new instance to insert a hierarchy row.")
            with _tree_writer.set(None):
                super().save_base(raw, False, True, alias, update_fields)
            return
        owner = self._path_owner()
        table = owner._base_manager.using(alias)
        if force_update or update_fields is not None:
            raise ValueError("A new hierarchy node requires a full insert.")
        with _creating((self,), alias):
            parent_key = self.parent_id
            nodes = self._nodes_under_root_locks({parent_key} if parent_key is not None else set(), using=alias)
            parent = nodes.get(parent_key)
            self._validate_parent(parent)
            prefix = parent.path if parent is not None else self.PATH_DELIMITER
            self._check_path_length(len(prefix) + self.path_segment_width + len(self.PATH_DELIMITER))
            with type(self).initialize_rows([self]):
                super().save_base(using=alias, force_insert=(models.Model,))
                path = self._path_from(parent)
                if self._rewrite(table.filter(pk=self.pk), reason="hierarchy.initialize", path=path) != 1:
                    raise ValidationError({"path": "The new hierarchy row could not be materialized."})
                self.path = path

    def reparent(self, parent: Self | None) -> Self:
        """Authorize the move and rewrite the forward parent and entire path prefix together."""
        if not isinstance(self, RecordAccessMixin):
            raise ImproperlyConfigured("Reparenting requires the record-access owner.")
        owner = self._path_owner()
        alias = self._state.db or router.db_for_write(type(self), instance=self)
        parent_key = None
        if parent is not None:
            if not isinstance(parent, owner) or parent._state.db != alias or parent._state.adding:
                raise ValidationError({"parent": "The destination must be a persisted node in this tree."})
            parent_key = parent.pk
        if self._state.adding or self._state.db != alias:
            raise ValidationError({"parent": "The source must be a persisted hierarchy node."})
        actor = instance_actor(self)
        reason = system_write_reason(self)
        if actor is None and reason is None:
            raise ValidationError({"parent": "Reparenting requires an actor or an audited system scope."})
        table = owner._base_manager.using(alias)
        with transaction.atomic(using=alias):
            keys = {self.pk} if parent is None else {self.pk, parent_key}
            nodes = self._nodes_under_root_locks(keys, using=alias)
            stored = nodes[self.pk]
            destination = nodes.get(parent_key)
            source = type(self)._base_manager.using(alias).get(pk=self.pk)
            target = source if destination is None else destination
            if not isinstance(target, RecordAccessMixin):
                raise ImproperlyConfigured("A hierarchy destination must support record access.")
            scope = system_context(reason=reason) if actor is None and reason is not None else nullcontext()
            with scope:
                source.require_access("share", actor)
                target.require_access("write", actor)
            stored._validate_parent(destination)
            if stored.parent_id == parent_key:
                self.parent_id = parent_key
                self.path = stored.path
                return self
            previous_path = stored.path
            subtree = table.filter(HierarchyQuerySet.subtree_filter(stored))
            entries = locked_rows(subtree)
            next_path = stored._path_from(destination)
            longest = max(len(row.path) for row in entries)
            stored._check_path_length(longest - len(previous_path) + len(next_path))
            relation = owner._meta.get_field("parent")
            target_field = relation.target_field
            assigned = Case(
                When(pk=stored.pk, then=Value(parent_key, output_field=target_field)),
                default=F(relation.attname), output_field=target_field,
            )
            changes = {
                relation.attname: Cast(assigned, output_field=target_field),
                "path": Concat(Value(next_path), Substr("path", len(previous_path) + 1)),
            }
            written = self._rewrite(subtree, reason="hierarchy.reparent", **changes)
            if written != len(entries):
                raise ValidationError({"parent": "The subtree changed during the move. Reload and retry."})
            source.parent_id = parent_key
            source.path = next_path
            source.validate_hierarchy_move()
        self.parent_id = parent_key
        self.path = next_path
        return self
