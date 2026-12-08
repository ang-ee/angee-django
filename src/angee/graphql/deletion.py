"""GraphQL delete-confirmation preview built on Django's deletion collector."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, TypeVar

import strawberry
from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models.deletion import (
    Collector,
    ProtectedError,
    RestrictedError,
)
from rebac import PermissionDenied, RebacMixin, current_actor, system_context

from angee.base.models.base import AngeeModel
from angee.base.models.identity import public_id_of
from angee.base.models.refs import record_refs_for_delete
from angee.base.permissions import require_rebac_queryset
from angee.base.signals import starts_delete
from angee.graphql.constants import PUBLIC_ID_FIELD_NAME
from angee.graphql.data.contracts import DataResourceRoots, DataResourceTypeNames
from angee.graphql.data.metadata import (
    DataResourceContribution,
    DataResourcePolicy,
    attach_data_resource_contribution,
    resource_type_name,
    resource_wire_field_name,
)
from angee.graphql.ids import RECORD_NOT_FOUND_MESSAGE, require_instance_for_id
from graphql import GraphQLError

_PREVIEW_LEAF_LIMIT = 50
_PREVIEW_PK_CHUNK_SIZE = 500

type _FastDelete = tuple[models.QuerySet[models.Model], int]


@strawberry.type
class DeletePreviewGroup:
    """A count of affected rows for one model."""

    label: str
    """Human-readable plural model label."""

    count: int
    """Number of affected rows for this model."""


@strawberry.type
class DeletePreviewNode:
    """One node in a cascade deletion preview tree."""

    label: str
    """Human-readable model or group label."""

    object_label: str
    """Human-readable object display label."""

    object_id: str | None
    """Public object id when the node represents a concrete row."""

    children: list[DeletePreviewNode]
    """Child nodes below this preview node."""

    @classmethod
    def from_row(cls, instance: models.Model) -> DeletePreviewNode:
        """Return a childless leaf node for one deleted row."""

        return cls(
            label=str(instance._meta.verbose_name),
            object_label=str(instance),
            object_id=public_id_of(instance) or None,
            children=[],
        )

    @classmethod
    def from_group(cls, model: type[models.Model], rows: _PreviewRows) -> DeletePreviewNode:
        """Return a grouped child node summarizing deleted rows of one model."""

        ordered_rows = sorted(rows.visible_rows, key=lambda row: row.pk)
        plural = str(model._meta.verbose_name_plural)
        leaves = [cls.from_row(row) for row in ordered_rows[:_PREVIEW_LEAF_LIMIT]]
        capped_count = max(0, rows.visible_count - len(leaves))
        overflow_label = f"… and {capped_count} more" if capped_count else ""
        if overflow_label:
            leaves.append(cls(label="", object_label=overflow_label, object_id=None, children=[]))
        return cls(
            label=plural,
            object_label=f"{rows.visible_count} {plural}",
            object_id=None,
            children=leaves,
        )

    @classmethod
    def from_target(
        cls,
        instance: models.Model,
        groups: dict[type[models.Model], _PreviewRows],
    ) -> DeletePreviewNode:
        """Return the root node (the deletion target) with its grouped children."""

        model = type(instance)
        return cls(
            label=str(model._meta.verbose_name),
            object_label=str(instance),
            object_id=public_id_of(instance) or None,
            children=[
                cls.from_group(group_model, preview_rows)
                for group_model, preview_rows in sorted(
                    groups.items(),
                    key=lambda item: (str(item[0]._meta.verbose_name_plural), item[0]._meta.label_lower),
                )
            ],
        )


@strawberry.type
class DeletePreview:
    """Cascade forecast for deleting one Django model instance."""

    total_deleted_count: int
    """Total number of rows Django would delete."""

    deleted: list[DeletePreviewGroup]
    """Rows Django would delete."""

    updated: list[DeletePreviewGroup]
    """Rows Django would update because of ``on_delete`` behavior."""

    blocked: list[DeletePreviewGroup]
    """Rows whose foreign-key or record-reference policy blocks deletion."""

    has_blockers: bool
    """Whether related-record blockers or model refusals prevent deletion."""

    refusals: list[str] = strawberry.field(default_factory=list)
    """Distinct public-safe model refusals, without per-row cardinality."""

    root: DeletePreviewNode = strawberry.field(
        default_factory=lambda: DeletePreviewNode(label="", object_label="", object_id=None, children=[]),
        description="Tree apex for the target row; deleted counts already include that row.",
    )
    """Rooted tree of rows Django would delete; deleted counts include this root row."""

    deleted_instance: strawberry.Private[models.Model | None] = None
    """Deleted row returned internally to mutation envelopes, never exposed in SDL."""

    def require_no_blockers(self) -> None:
        """Raise a readable mutation error when a model or related row prevents deletion."""

        if self.has_blockers:
            messages = list(self.refusals)
            if self.blocked:
                blockers = ", ".join(f"{group.label} ({group.count})" for group in self.blocked)
                messages.append(f"Deletion is blocked by related records: {blockers}.")
            elif not messages:
                messages.append("Deletion is blocked by related records.")
            raise GraphQLError(
                " ".join(messages),
                extensions={"code": "BAD_USER_INPUT"},
            )

    @classmethod
    def from_instance(
        cls, instance: models.Model, actor: Any | None = None,
    ) -> DeletePreview:
        """Return Django's cascade forecast and model-owned deletion refusals.

        Callers should run previews inside the same transaction as the eventual
        delete so fast-delete counts and visible rows share one database snapshot.
        """

        collector = Collector(using=router.db_for_write(type(instance), instance=instance))
        blockers: set[models.Model] = set()
        try:
            collector.collect([instance])
        except ProtectedError as error:
            blockers.update(error.protected_objects)
        except RestrictedError as error:
            blockers.update(error.restricted_objects)

        fast_deletes: tuple[_FastDelete, ...] = tuple(
            (queryset, queryset.count()) for queryset in collector.fast_deletes
        )
        collected = [instance, *(
            row
            for model, rows in sorted(collector.data.items(), key=lambda item: item[0]._meta.label_lower)
            for row in sorted(rows, key=lambda row: row.pk)
            if not starts_delete(row, instance)
        )]
        refusals = []
        for row in collected:
            if isinstance(row, AngeeModel) and (
                message := row.delete_blocker(cascaded=not starts_delete(row, instance))
            ):
                if message not in refusals:
                    refusals.append(message)
        try:
            record_refs_for_delete(collected, using=collector.using)
        except ProtectedError as error:
            blockers.update(error.protected_objects)
        preview_actor = actor if actor is not None else current_actor()
        blocked_inventory = {
            model: _PreviewRows.from_collected(instance, model, rows, preview_actor)
            for model, rows in _instances_by_model(blockers).items()
        }
        blocked = _groups({model: rows.visible_count for model, rows in blocked_inventory.items()})
        groups = _PreviewRows.by_model(
            instance,
            collector,
            fast_deletes,
            preview_actor,
        )
        root = DeletePreviewNode.from_target(instance, groups)
        deleted_counts = _deleted_counts(instance, groups)

        updated_counts: dict[type[models.Model], int] = {}
        for (model_field, _value), object_groups in collector.field_updates.items():
            model = model_field.model
            updated_counts[model] = updated_counts.get(model, 0) + sum(
                _PreviewRows.from_collected(instance, model, group, preview_actor).visible_count
                for group in object_groups
            )
        return cls(
            total_deleted_count=sum(deleted_counts.values()),
            deleted=_groups(deleted_counts),
            updated=_groups(updated_counts),
            blocked=blocked,
            refusals=refusals,
            has_blockers=bool(blockers or refusals),
            root=root,
        )

    @classmethod
    def from_counts(
        cls,
        target: models.Model,
        counts: Mapping[type[models.Model], int],
        *,
        blockers: Iterable[models.Model] = (),
    ) -> DeletePreview:
        """Return a delete forecast whose non-root rows are known by count, not collected.

        :meth:`from_instance` runs Django's ``Collector``, which materializes every
        related row — including the ``on_delete=SET_NULL`` rows it would only *update*.
        When a delete is really a **purge** that removes those rows through a separate
        bulk scoped ``queryset.delete()`` (a messaging channel's threads and messages FK
        the shared ``integrate.Integration`` parent with ``SET_NULL``, so the collector
        would forecast them as ``updated`` and load all of them), the purge owner counts
        the scope with ``.count()`` and passes the totals here instead. This builds the
        same preview shape with no per-row materialization — a fixed number of queries
        regardless of how large the purged scope is.

        ``target`` is the tree root: it counts as one deleted row of its own model, and
        each of its multi-table-inheritance parents (``target._meta.parents`` — e.g. a
        channel's ``Integration`` row) as one more, since deleting an MTI child deletes
        its parent rows too. ``counts`` names the *additional* purged models and their
        totals — the deletion scope **including** the ``CASCADE`` subtrees (for a channel:
        its threads and messages plus their parts, reactions, recipients, followers,
        activities, notifications, edges, stars, and tracking values) — so summing them
        equals the rows the delete removes. Any ``type(target)`` entry in ``counts`` is
        ignored so a caller that re-counts the root cannot double it against the root's
        own +1.

        Unlike :meth:`from_instance`, ``counts`` is **caller-trusted and unscoped**: the
        purge owner computes it elevated, so the preview reflects the true scope
        regardless of the actor's REBAC row visibility. A purge owner can supply
        its retaining ``blockers`` without collecting its large deletion subtree.
        The target's model-owned refusal is projected from its loaded state too.
        Blocker names remain actor-scoped; native FK protection still checks the
        actual delete, whose owner handles races through :meth:`blocked_from_error`.
        """

        if protected := tuple(blockers):
            preview = cls.from_blockers(target, protected)
        else:
            root_model = type(target)
            merged: dict[type[models.Model], int] = {}
            for model, count in counts.items():
                if model is root_model or count <= 0:
                    continue
                merged[model] = merged.get(model, 0) + count
            groups = {model: _PreviewRows(total_count=count, visible_count=count) for model, count in merged.items()}
            deleted_counts = _deleted_counts(target, groups)
            for parent_model in target._meta.parents:
                deleted_counts[parent_model] = deleted_counts.get(parent_model, 0) + 1
            preview = cls(
                total_deleted_count=sum(deleted_counts.values()),
                deleted=_groups(deleted_counts),
                updated=[],
                blocked=[],
                has_blockers=False,
                root=DeletePreviewNode.from_target(target, groups),
            )
        if isinstance(target, AngeeModel) and (message := target.delete_blocker()):
            preview.refusals = [message]
            preview.has_blockers = True
        return preview

    @classmethod
    def blocked_from_error(
        cls,
        target: models.Model,
        error: ProtectedError | RestrictedError,
    ) -> DeletePreview:
        """Return a preview surfacing the rows that blocked a purge's confirm delete.

        Nothing was deleted: the purge transaction rolled back. Reuse the same
        actor-scoped retaining-row preview as a purge owner's preflight.
        """

        protected = (
            error.protected_objects
            if isinstance(error, ProtectedError)
            else error.restricted_objects
        )
        preview = cls.from_blockers(target, protected)
        if not preview.blocked:
            # A receiver may have created the retaining row in the transaction
            # that just rolled back. No stored row remains to authorize a label
            # or count; keep the refusal visible without disclosing its details.
            preview.has_blockers = True
            preview.refusals = ["Deletion was refused by a related record; nothing was deleted."]
        return preview

    @classmethod
    def from_blockers(cls, target: models.Model, blockers: Iterable[models.Model]) -> DeletePreview:
        """Name readable retaining rows while concealing inaccessible row identities."""
        rows_by_model = _instances_by_model(blockers)
        groups = {
            model: _PreviewRows.from_collected(target, model, rows, current_actor())
            for model, rows in rows_by_model.items()
        }
        return cls(
            total_deleted_count=0,
            deleted=[],
            updated=[],
            blocked=_groups({model: rows.visible_count for model, rows in groups.items()}),
            has_blockers=bool(groups),
            root=DeletePreviewNode.from_target(
                target,
                {model: rows for model, rows in groups.items() if rows.visible_count},
            ),
        )


def delete_by_public_id(
    model: type[models.Model],
    public_id: str,
    *,
    confirm: bool = False,
    queryset: models.QuerySet[models.Model] | None = None,
    before_delete: Callable[[models.Model], None] | None = None,
    reason: str | None = None,
) -> DeletePreview:
    """Preview, then optionally delete, one public-id-addressed model row.

    REBAC delete permission is checked before collecting or disclosing related
    rows and before the model-owned confirmed-delete locks. ``queryset`` retains
    the caller's target restrictions and must be unlocked. Passing ``reason`` elevates the
    lookup/delete for admin/action surfaces that already authorized the request.
    A receiver's late ``ValidationError`` rolls back deletion, before-delete writes
    and commit callbacks, and becomes a readable refusal in the same preview;
    FK races refresh the collector forecast.
    """

    context = system_context(reason=reason) if reason is not None else nullcontext()
    with context, transaction.atomic():
        targets = queryset if queryset is not None else model._default_manager.all()
        instance = require_instance_for_id(
            model,
            public_id,
            queryset=targets,
        )
        if isinstance(instance, RebacMixin) and not instance.has_access("delete"):
            raise PermissionDenied("You are not allowed to delete this record.")
        if confirm:
            if isinstance(instance, AngeeModel):
                locked = instance.lock_for_delete(queryset=targets)
                if locked is None:
                    raise ValidationError(RECORD_NOT_FOUND_MESSAGE, code="not_found")
                instance = locked
            else:
                instance = require_instance_for_id(model, public_id, queryset=targets.select_for_update())
        preview = DeletePreview.from_instance(instance)
        if confirm and not preview.has_blockers:
            deleted_pk = instance.pk
            try:
                with transaction.atomic():
                    if before_delete is not None:
                        before_delete(instance)
                    instance.delete()
            except (ProtectedError, RestrictedError) as error:
                preview = DeletePreview.from_instance(instance)
                if not preview.has_blockers:
                    preview = DeletePreview.blocked_from_error(instance, error)
                    if not preview.has_blockers:
                        preview.has_blockers = True
                        preview.refusals = ["Deletion was refused by a related record; nothing was deleted."]
            except ValidationError as error:
                preview.refusals = list(dict.fromkeys([*preview.refusals, *error.messages]))
                preview.has_blockers = True
            else:
                instance.pk = deleted_pk
                preview.deleted_instance = instance
    return preview


_SurfaceT = TypeVar("_SurfaceT")


def attach_delete_preview_metadata(
    surface: type[_SurfaceT],
    *,
    model: type[models.Model],
    node: type,
    field: str,
    model_label: str | None = None,
    public_id_field: str = PUBLIC_ID_FIELD_NAME,
) -> type[_SurfaceT]:
    """Attach resource metadata for one generated or authored delete preview."""

    return attach_data_resource_contribution(
        surface,
        DataResourceContribution(
            model=model,
            model_label=model_label or model._meta.label,
            roots=DataResourceRoots(
                delete_preview_name=resource_wire_field_name(surface, field),
            ),
            type_names=DataResourceTypeNames(
                node=resource_type_name(node),
                delete_payload=resource_type_name(DeletePreview),
            ),
            capabilities=("deletePreview",),
            policy=DataResourcePolicy(public_id_field=public_id_field),
        ),
    )


@dataclass(slots=True)
class _PreviewRows:
    """Access-scoped visible/count-only row state for one preview tree group."""

    total_count: int = 0
    visible_count: int = 0
    visible_rows: list[models.Model] = field(default_factory=list)

    def add(
        self,
        *,
        total_count: int,
        visible_count: int,
        visible_rows: Iterable[models.Model],
    ) -> None:
        """Merge one collector source into this model group."""

        self.total_count += total_count
        self.visible_count += visible_count
        self.visible_rows.extend(visible_rows)

    @classmethod
    def by_model(
        cls,
        root: models.Model,
        collector: Collector,
        fast_deletes: tuple[_FastDelete, ...],
        actor: Any | None,
    ) -> dict[type[models.Model], _PreviewRows]:
        """Return deleted tree rows grouped by model, excluding ``root``."""

        groups: dict[type[models.Model], _PreviewRows] = {}
        for model, rows in collector.data.items():
            preview = cls.from_collected(root, model, rows, actor)
            if preview.total_count:
                groups.setdefault(model, cls()).add(
                    total_count=preview.total_count,
                    visible_count=preview.visible_count,
                    visible_rows=preview.visible_rows,
                )
        for queryset, total_count in fast_deletes:
            preview = cls.from_fast_delete(queryset, total_count, actor)
            if preview.total_count:
                groups.setdefault(queryset.model, cls()).add(
                    total_count=preview.total_count,
                    visible_count=preview.visible_count,
                    visible_rows=preview.visible_rows,
                )
        return {model: rows for model, rows in groups.items() if rows.visible_count}

    @classmethod
    def from_collected(
        cls,
        root: models.Model,
        model: type[models.Model],
        rows: Iterable[models.Model],
        actor: Any | None,
    ) -> _PreviewRows:
        """Return access-scoped preview rows from collector-materialized rows."""

        collected = [row for row in rows if not starts_delete(row, root)]
        if not collected:
            return cls()
        if not issubclass(model, RebacMixin):
            return cls(
                total_count=len(collected),
                visible_count=len(collected),
                visible_rows=collected,
            )
        if actor is None:
            return cls(total_count=len(collected), visible_count=len(collected))
        scoped = require_rebac_queryset(model, actor=actor).with_action("read")
        return cls._from_scoped_collected(collected, scoped)

    @classmethod
    def _from_scoped_collected(
        cls,
        collected: list[models.Model],
        scoped: models.QuerySet[models.Model],
    ) -> _PreviewRows:
        """Return visible collected rows without issuing an unbounded ``pk__in`` query."""

        pk_to_row = {row.pk: row for row in collected}
        visible_rows: list[models.Model] = []
        visible_count = 0
        for pk_chunk in _chunks([row.pk for row in collected], _PREVIEW_PK_CHUNK_SIZE):
            chunk_visible = set(scoped.filter(pk__in=pk_chunk).values_list("pk", flat=True))
            visible_count += len(chunk_visible)
            if len(visible_rows) <= _PREVIEW_LEAF_LIMIT:
                visible_rows.extend(
                    pk_to_row[pk] for pk in pk_chunk if pk in chunk_visible and pk in pk_to_row
                )
                if len(visible_rows) > _PREVIEW_LEAF_LIMIT + 1:
                    visible_rows = visible_rows[: _PREVIEW_LEAF_LIMIT + 1]
        return cls(total_count=len(collected), visible_count=visible_count, visible_rows=visible_rows)

    @classmethod
    def from_fast_delete(
        cls,
        queryset: models.QuerySet[models.Model],
        total_count: int,
        actor: Any | None,
    ) -> _PreviewRows:
        """Return access-scoped preview rows from one fast-delete queryset."""

        if total_count == 0:
            return cls()
        if not issubclass(queryset.model, RebacMixin):
            return cls(
                total_count=total_count,
                visible_count=total_count,
                visible_rows=list(_order_by_pk(queryset)[: _PREVIEW_LEAF_LIMIT + 1]),
            )
        if actor is None:
            return cls(total_count=total_count, visible_count=total_count)
        scoped = require_rebac_queryset(queryset.model, actor=actor).with_action("read")
        visible_queryset = scoped.filter(pk__in=models.Subquery(queryset.order_by().values("pk")))
        visible_count = visible_queryset.count()
        return cls(
            total_count=total_count,
            visible_count=visible_count,
            visible_rows=list(_order_by_pk(visible_queryset)[: _PREVIEW_LEAF_LIMIT + 1]),
        )


def _groups(counts: dict[type[models.Model], int]) -> list[DeletePreviewGroup]:
    """Return sorted non-empty deletion preview groups."""

    return [
        DeletePreviewGroup(
            label=str(model._meta.verbose_name_plural),
            count=count,
        )
        for model, count in sorted(
            counts.items(),
            key=lambda item: item[0]._meta.label,
        )
        if count
    ]


def _deleted_counts(
    root: models.Model,
    groups: dict[type[models.Model], _PreviewRows],
) -> dict[type[models.Model], int]:
    """Return deleted row counts from the preview row inventory."""

    counts: dict[type[models.Model], int] = {type(root): 1}
    for model, rows in groups.items():
        counts[model] = counts.get(model, 0) + rows.visible_count
    return counts


def _instances_by_model(
    instances: Iterable[models.Model],
) -> dict[type[models.Model], list[models.Model]]:
    """Return rows grouped by model class for one actor-scoped projection."""

    grouped: dict[type[models.Model], list[models.Model]] = {}
    for instance in instances:
        grouped.setdefault(type(instance), []).append(instance)
    return grouped


def _chunks(values: list[Any], size: int) -> Iterable[list[Any]]:
    """Yield ``values`` in fixed-size chunks."""

    for index in range(0, len(values), size):
        yield values[index : index + size]


def _order_by_pk(queryset: models.QuerySet[models.Model]) -> models.QuerySet[models.Model]:
    """Return ``queryset`` ordered by its native primary-key column."""

    return queryset.order_by(queryset.model._meta.pk.name)
