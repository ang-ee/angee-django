"""Angee metadata bridge for ``strawberry-django-hasura`` resources."""

from __future__ import annotations

import dataclasses
import enum
import json
import operator
import types as _types
from collections.abc import Awaitable, Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import cache, partial, reduce
from typing import TYPE_CHECKING, Any, Protocol, cast

import strawberry
import strawberry_django
from asgiref.sync import sync_to_async
from django.core.exceptions import BadRequest, FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models, transaction
from django.db.models.expressions import BaseExpression, Combinable, CombinedExpression
from django.db.models.fields.reverse_related import ForeignObjectRel
from django.db.models.functions import Cast, Concat
from django.db.models.lookups import Exact, In
from rebac import PermissionDenied, RebacMixin
from rebac.graphql.strawberry_django import optimize
from rebac.managers import RebacQuerySet
from strawberry.extensions import FieldExtension
from strawberry.permission import BasePermission, PermissionExtension
from strawberry.types import get_object_definition
from strawberry_django.fields.types import field_type_map
from strawberry_django.mutations import resolvers as mutation_resolvers
from strawberry_django.optimizer import optimizer
from strawberry_django_aggregates import (
    default_operators_for,
    group_by_alias,
    group_by_enum_member,
    group_by_range_alias,
)
from strawberry_django_aggregates.granularity import NumberGranularity, TimeGranularity
from strawberry_django_hasura import (
    GroupField,
    GroupFieldBatch,
    HasuraResource,
    NestedInsert,
    SortAlias,
    WriteBackend,
    apply_ordering,
    input_to_dict,
    prepare_sort_aliases,
)
from strawberry_django_hasura import (
    hasura_resource as build_hasura_resource,
)
from strawberry_django_hasura.filtering import filter_queryset, where_to_q
from strawberry_django_hasura.inputs import comparison_for_python_type

from angee.base.fields import create_only_selectors
from angee.base.hooks import resolve_hook, resolve_hooks
from angee.base.identity import public_data_id_field
from angee.base.managers import AngeeManager
from angee.base.models.base import AngeeModel
from angee.base.models.identity import instance_from_public_id, instances_from_public_ids, public_id_for
from angee.base.models.inputs import InputExtensionsMixin
from angee.base.models.locks import OptimisticLockMixin, RowLockMixin
from angee.base.models.persistence import PersistenceMixin
from angee.base.models.refs import RecordRefMixin
from angee.base.models.trash import ARCHIVE_FLAG_FIELD, TRASH_FLAG_FIELD, ArchiveMixin, TrashMixin, TrashQuerySet
from angee.base.pagination import MAX_PAGE_SIZE, valid_page_size
from angee.base.permissions import declared_rebac_definition, relation_read_queryset, require_save_allowed
from angee.base.querysets import AngeeQuerySet, row_lock_paths
from angee.graphql.access import assert_no_gated_read_fields
from angee.graphql.capabilities import permission_expression
from angee.graphql.constants import PUBLIC_ID_FIELD_NAME
from angee.graphql.data.contracts import (
    DataAggregateMeasureMetadata,
    DataLinesMetadata,
    DataQueryAxis,
    DataQueryDrill,
    DataQueryExtraction,
    DataQueryServerAxis,
    DataResourceFieldMetadata,
    DataResourceRoots,
    DataResourceSubtitleMetadata,
)
from angee.graphql.data.lookups import resource_filter_lookups
from angee.graphql.data.metadata import (
    DataResourceContribution,
    DataResourcePolicy,
    attach_data_resource_contribution,
    relation_group_by_fields,
    relation_label_axes,
    resource_type_name,
    resource_wire_field_name,
    resource_wire_field_names,
)
from angee.graphql.data.resource_fields import (
    final_input_extension_fields,
    final_input_only_resource_fields,
    final_input_wire_fields,
    final_required_input_wire_fields,
    final_resource_fields,
)
from angee.graphql.deletion import DeletePreview, attach_delete_preview_metadata, delete_by_public_id
from angee.graphql.ids import PublicID, require_instance_for_id
from angee.graphql.impl import ImplChoice, repair_impl_choices, require_impl_choices_admitted
from angee.graphql.introspection import (
    FieldPathError,
    django_model,
    is_to_one_relation,
    require_field_for_path,
)
from angee.graphql.relations import (
    RecordReferenceNode,
    actor_scoped_relation_expression,
    with_record_reference_access,
)
from angee.graphql.writes import write_queryset

if TYPE_CHECKING:
    from django.db.models.sql.compiler import _AsSqlType


@dataclass(frozen=True)
class HasuraLines:
    """A declared editable child-lines relation for a document resource (F6).

    A resource passes ``lines=HasuraLines(field="lines", model=OrderLine)`` to
    :func:`hasura_model_resource` to gain (a) Hasura-native nested inserts
    (``insert_<res>_one(object: {..., lines: {data: [...]}})``, riding the
    ``strawberry-django-hasura`` nested-insert shape) and (b) an authored
    ``<res>_save(pk, patch, lines)`` mutation that diff-applies children
    (create/update/delete by public id) and patches the parent in one
    transaction, REBAC-checked on the parent (children ride the §3.4 elevation
    after that preflight).

    ``field`` is the parent's reverse-FK accessor to the child rows; the child's
    FK back to the parent is derived from it and set by the write, never asked
    for on the wire. ``writable`` overrides the child's editable-column allowlist:
    concrete columns and forward many-to-many fields only, since the parent
    (:meth:`~angee.base.models.base.AngeeModel.line_relation`) refuses any other
    field at build; ``public_id_fields`` names the child relation columns
    exposed as public ids (decoded on write). ``node`` is the child GraphQL
    node, used only to name the child field metadata the frontend line cells
    render. ``defaults`` seeds scalar cells on a newly added row and may name
    only writable child fields. ``position_field`` names the numeric order
    column (advertised so the composer maintains it).

    Lines are owned parts: rows that exist only as part of their parent and are
    saved with it, by the parent's :meth:`~angee.base.models.base.AngeeModel.replace_lines`
    (authorization, elevation, the child's guards and row locks). A child composing
    :class:`~angee.base.models.locks.RowLockMixin` must project the same fact as
    ``locked_fields`` on its node, which the metadata advertises as the lines'
    ``lock_field`` so the composer keeps those rows in place.

    Completeness contract: ``<res>_save(lines=…)`` takes the **full desired child
    set** — deletion is by omission, so an id absent from the set is deleted. The
    caller must therefore send back every stored line (each kept row carrying its
    public id); a partial read that omits stored lines would ask to delete them.
    The write enforces the enforceable half of this contract server-side: every
    public id the caller sends must address a currently stored line of this parent
    (a stale, foreign, or truncated baseline is rejected wholesale with a
    ``ValidationError`` rather than silently mis-applied). The full desired set is
    resolved under a parent-row lock so concurrent saves cannot cross-delete each
    other's lines. A nested insert only inserts: children the parent's own save
    provisioned were never part of the caller's set and are kept.
    """

    field: str
    model: type[models.Model]
    node: type | None = None
    writable: Sequence[str] | None = None
    public_id_fields: Sequence[str] = ()
    position_field: str = "position"
    defaults: Mapping[str, str | int | float | bool | None] = dataclasses.field(default_factory=dict)


class _MutationResultExtension(FieldExtension):
    """Use the active native optimizer to prepare the selected persisted row.

    Hasura owns the mutation resolver while strawberry-django owns projection
    hints. Match native mutation refetching through this resource's read scope,
    including replayed creates, without changing write-backend persistence.
    """

    def __init__(self, source: Callable[[strawberry.Info], models.QuerySet[Any]]) -> None:
        self.source = source

    def refetch(self, row: Any, info: strawberry.Info) -> Any:
        active = optimizer.get()
        if row is None or active is None or not active.enabled.get():
            return row
        return active.optimize(self.source(info).filter(pk=row.pk), info).get()

    def resolve(self, next_: Callable[..., Any], source: Any, info: strawberry.Info, **kwargs: Any) -> Any:
        return self.refetch(next_(source, info, **kwargs), info)

    async def resolve_async(
        self,
        next_: Callable[..., Awaitable[Any]],
        source: Any,
        info: strawberry.Info,
        **kwargs: Any,
    ) -> Any:
        row = await next_(source, info, **kwargs)
        return await sync_to_async(self.refetch)(row, info)


CreationClaim = Callable[[], Any]
"""An idempotency adapter's claim, asked at the creation's decision point: the row it replays, or ``None``.

The adapter fingerprints the request's input as sent, so a backend that fills or
changes values before it inserts still matches its retry.
"""


class _DeletePreviewBackend(WriteBackend, Protocol):
    """Angee's preview extension to the native authorized-write contract."""

    def delete_preview(self, info: strawberry.Info, pk: str, *, confirm: bool) -> DeletePreview: ...


class AngeeHasuraWriteBackend:
    """Authorized write backend for Angee Hasura resources.

    ``strawberry-django-hasura`` owns the Hasura mutation envelope. This class
    owns the Angee write semantics inside that envelope: Django validation,
    REBAC row-scoped write targets, model save/delete signals, and returning a
    deleted instance in Hasura's ``delete_<res>_by_pk`` shape. An insert is
    decided on the verdict its save would reach before the row is validated;
    an update, a save and a delete decide the target row's own permission
    first, while per-field ``write__`` gates still run inside ``save()``, after
    validation.

    Values for input-extension fields that are not model fields never reach
    strawberry-django, which would ignore them: each write persists the row,
    then hands them to the row's :meth:`AngeeModel.apply_input_extensions` in
    the same transaction.
    """

    def __init__(
        self,
        model: type[models.Model],
        *,
        public_id_fields: Iterable[str] | None = None,
        lines: HasuraLines | None = None,
    ) -> None:
        self.model = model
        self.public_id_fields = _public_id_field_models(model, public_id_fields or ())
        self.lines = lines
        self._line_public_id_fields = (
            _public_id_field_models(lines.model, lines.public_id_fields) if lines is not None else {}
        )

    def write_target_queryset(self) -> models.QuerySet[Any]:
        """Return the queryset that resolves this backend's update/delete/save targets.

        Defaults to the model's write-scoped queryset (REBAC row scope kept,
        field-read redaction off). A subclass narrows it to keep rows a surface
        must never reach by pk off the generic update/delete/save mutations — even
        when the row's own REBAC would allow the write. Record-attached chatter,
        isolated to the record-scoped ``record_thread`` surface, is the motivating
        case: its own ``owner``/``admin`` permission would otherwise let a creator
        who lost record access delete the thread through ``delete_<res>_by_pk``.
        """

        return write_queryset(self.model)

    def authorize_update(self, info: strawberry.Info, pk: str) -> Any:
        """The update's own decision on ``pk`` before it writes, without the row lock: the row in this
        backend's write scope (not found otherwise), then the row's own write permission.

        The update makes the same decision under the lock; a surface that must answer exactly as the
        update would, before writing anything, asks this. A subclass that adds to the update's decision
        adds to this, and its update calls it.
        """

        del info
        return self._write_permitted(require_instance_for_id(self.model, pk, queryset=self.write_target_queryset()), pk)

    def _write_permitted(self, instance: Any, pk: str) -> Any:
        """Refuse ``instance`` unless the actor may write it, in the update's words."""

        if isinstance(instance, RebacMixin) and not instance.has_access("write"):
            raise PermissionDenied(f"Denied: cannot write {self.model._meta.label} {pk!r}")
        return instance

    def _locked_write_target(self, pk: str, values: Mapping[str, Any]) -> Any:
        """Delegate lock order to the model, then recheck this surface's write scope."""

        targets = self.write_target_queryset()
        instance = require_instance_for_id(self.model, pk, queryset=targets)
        if isinstance(instance, PersistenceMixin):
            instance.prepare_lock_subject(values).lock_subject()
            instance = require_instance_for_id(self.model, pk, queryset=targets)
        else:
            instance = require_instance_for_id(
                self.model,
                pk,
                queryset=targets.select_for_update(of=row_lock_paths(self.model)),
            )
        return self._write_permitted(instance, pk)

    def create(self, info: strawberry.Info, data: dict[str, Any], *, claim: CreationClaim | None = None) -> Any:
        """Create one row through this backend's native insertion contract; ``claim`` as :meth:`insert` takes it."""

        if claim is None:
            return self.insert(info, data)
        return self.insert(info, data, claim=claim)

    def insert(self, info: strawberry.Info, data: dict[str, Any], *, claim: CreationClaim | None = None) -> Any:
        """Insert one row, its declared nested child lines and input extensions atomically.

        The row's create is decided first (:meth:`_create_row`); its lines are
        decoded only then. ``claim`` is an idempotency adapter's: the row's
        decision point asks it, before anything is written, and a row it
        returns is the earlier creation, replayed as it is. A subclass whose
        ``insert`` decides by itself asks ``claim`` at its own decision point.
        Only a keyed insert passes ``claim``: an ``insert`` or ``_create_row``
        override that does not take it still serves a keyless insert.
        """

        data, extensions = self._split_input(data)
        line_rows = self._pop_line_rows(data) if self.lines is not None else None
        replayed = False

        def ask() -> Any:
            nonlocal replayed
            assert claim is not None
            replay = claim()
            replayed = replay is not None
            return replay

        with transaction.atomic():
            instance = self._create_row(info, data) if claim is None else self._create_row(info, data, claim=ask)
            if replayed:
                return instance
            if self.lines is not None and line_rows is not None:
                # The caller's creation admitted this row and the lines created with it, even when
                # the caller may not write the row afterwards: name that admission explicitly.
                instance.replace_lines(
                    self.lines.field,
                    self._prepare_line_rows(line_rows),
                    position_field=self.lines.position_field,
                    replace=False,
                    permission="create",
                )
            if extensions:
                instance.apply_input_extensions(**extensions)
        return instance

    def save(
        self,
        info: strawberry.Info,
        pk: str,
        patch: dict[str, Any],
        line_rows: list[dict[str, Any]] | None,
        *,
        expected_revision: int | None = None,
    ) -> Any:
        """Patch one parent and diff-apply its child lines in one transaction.

        REBAC preflight is on the parent, unconditionally: the row is loaded
        through the write-scoped queryset (field-read redaction off, REBAC row
        scope still evaluating ``read``), so an actor who may read but not write
        the parent still resolves the row — the explicit ``has_access("write")``
        gate below is what denies them. That gate must run even when ``patch`` is
        empty: a lines-only edit (``patch={}``, the FormView shape) skips the
        update resolver's write signal. The parent owns its lines
        (:meth:`AngeeModel.replace_lines`): it authorizes their writes by its own
        ``write`` and elevates them. ``line_rows`` is the full desired child set:
        ``None`` leaves the lines untouched (a parent-only save), an empty list
        clears them.
        """

        if self.lines is None:
            raise ImproperlyConfigured(f"{self.model._meta.label} resource declares no editable lines.")
        self.require_selectors_admitted(info, patch)
        with transaction.atomic():
            patch, extensions = self._split_input(patch)
            decoded = self._decode_public_id_fields(patch)
            instance = self._locked_write_target(pk, decoded)
            if expected_revision is not None:
                instance.require_revision(expected_revision)
            if decoded:
                instance = self._update_row(info, instance, decoded)
            elif (line_rows is not None or extensions) and isinstance(instance, OptimisticLockMixin):
                # A document's revision covers its child set and extension values as well as its columns.
                instance.save(update_fields={instance.REVISION_FIELD})
            if line_rows is not None:
                instance.replace_lines(
                    self.lines.field,
                    self._prepare_line_rows(line_rows),
                    position_field=self.lines.position_field,
                )
            if extensions:
                instance.apply_input_extensions(**extensions)
            return instance

    def _create_row(self, info: strawberry.Info, data: dict[str, Any], *, claim: CreationClaim | None = None) -> Any:
        """Create one row from its write input: decode its public ids once, decide its create, then write it.

        ``claim`` is asked once the create is decided, before the row is
        validated or written; a row it returns is returned instead. A factory
        backend overrides this hook: its factory decides as it writes, so it
        asks ``claim`` first, before calling it.
        """

        values = self._decode_public_id_fields(data)
        self._require_create(info, values)
        if claim is not None and (replay := claim()) is not None:
            return replay
        return self._create_decided(info, values)

    def _require_create(self, info: strawberry.Info, values: dict[str, Any]) -> None:
        """Decide the create of decoded ``values`` before anything validates them.

        strawberry-django's resolver validates (``full_clean``) before the
        manager's ``insert`` reaches REBAC's create gate in ``save()``, so the
        create is decided first: the resolver's own preparation (which resolves
        what the backend did not decode and sets many-to-many values aside)
        gives the values the manager would build the row from, and that row is
        rehearsed through its save
        (:func:`~angee.base.permissions.require_save_allowed`), which sees what
        the save sets (an owner, a scope, a user it defaults). A caller the gate
        refuses gets the save's refusal before any field validator,
        ``clean()``, uniqueness or constraint check runs. The rule's limit:
        validation a model performs in its own ``save()``, before the save
        gate, runs before the decision.
        """

        _prepared, prepared, _m2m = mutation_resolvers.prepare_create_update(
            info=info,
            instance=self.model(),
            data=values,
            key_attr=PUBLIC_ID_FIELD_NAME,
        )
        require_save_allowed(self.model(**prepared))

    def _create_decided(self, info: strawberry.Info, values: dict[str, Any]) -> Any:
        """Validate and persist decided ``values`` through strawberry-django's resolver and the native manager."""

        return mutation_resolvers.create(
            info,
            self.model,
            values,
            key_attr=PUBLIC_ID_FIELD_NAME,
            full_clean=True,
        )

    def _split_input(self, data: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Copy write input and pop the input-extension values the model's own owner takes.

        :meth:`InputExtensionsMixin.pop_input_extensions` decides which names
        no model field owns; a plain Django model composes no such owner and
        takes none.
        """

        data = dict(data)
        if not issubclass(self.model, InputExtensionsMixin):
            return data, {}
        return data, self.model.pop_input_extensions(data)

    def _pop_line_rows(self, data: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Pop the nested-insert envelope for the lines relation off ``data``."""

        assert self.lines is not None
        envelope = data.pop(self.lines.field, None)
        if envelope is None:
            return None
        rows = envelope.get("data", []) if isinstance(envelope, Mapping) else envelope
        return [dict(row) for row in rows]

    def _prepare_line_rows(self, rows: list[dict[str, Any]]) -> list[tuple[str | None, dict[str, Any]]]:
        """Decode line payloads under the caller into native values, for fingerprinting and writes.

        Declared relation public ids resolve through the actor-scoped write
        owner, so a referenced row the caller cannot see is rejected before the
        parent elevates its line writes; any other foreign key is written by
        primary key under its attname.
        """

        assert self.lines is not None
        line_model = self.lines.model
        prepared = []
        for row in rows:
            payload = dict(row)
            public_id = payload.pop("id", None)
            values = {}
            for name, value in self._decode_public_id_fields(payload, self._line_public_id_fields).items():
                try:
                    field = line_model._meta.get_field(name)
                except FieldDoesNotExist:
                    field = None
                if isinstance(field, models.ForeignKey) and name == field.name:
                    name = field.attname
                values[name] = value
            prepared.append((str(public_id) if public_id else None, values))
        return prepared

    def require_selectors_admitted(self, info: strawberry.Info, data: Mapping[str, Any]) -> None:
        """Refuse a write naming a create-only selector of this model unless the create flow admits the actor.

        An update that names one chooses an implementation, as its repair read does, so it asks the same
        admission (:func:`~angee.graphql.impl.require_impl_choices_admitted`, the one owner) before the
        update's own decision on the row: the resource's ``write_permission_classes`` (asked before the
        resolver), the admission, then ``authorize_update`` and the model's save. A write naming none asks
        nothing more. Code-level saves are not affected: a worker or a sync job has no request and no actor
        to admit, and the model's own rules on the selector stand.
        """

        for name in create_only_selectors(self.model):
            if name in data:
                require_impl_choices_admitted(info, self.model, name)

    def update(
        self, info: strawberry.Info, pk: str, data: dict[str, Any], *, expected_revision: int | None = None
    ) -> Any:
        """Patch one public-id-addressed row: the selectors it names admitted first, then :meth:`_update_admitted`."""

        self.require_selectors_admitted(info, data)
        return self._update_admitted(info, pk, data, expected_revision=expected_revision)

    def _update_admitted(
        self, info: strawberry.Info, pk: str, data: dict[str, Any], *, expected_revision: int | None = None
    ) -> Any:
        """Patch an admitted update through the write queryset, then its input extensions.

        A subclass adding to the update's own decision on the row overrides this, so the selectors' admission
        stays first.
        """

        with transaction.atomic():
            data, extensions = self._split_input(data)
            decoded = self._decode_public_id_fields(data)
            instance = self._locked_write_target(pk, decoded)
            if expected_revision is not None:
                instance.require_revision(expected_revision)
            instance = self._update_row(info, instance, decoded)
            if extensions:
                instance.apply_input_extensions(**extensions)
            return instance

    def _update_row(self, info: strawberry.Info, instance: Any, data: dict[str, Any]) -> Any:
        """Update an authorized, locked row through strawberry-django's native resolver."""

        return mutation_resolvers.update(
            info,
            instance,
            data,
            key_attr=PUBLIC_ID_FIELD_NAME,
            full_clean=True,
        )

    def delete_preview(self, info: strawberry.Info, pk: str, *, confirm: bool) -> DeletePreview:
        """Preview or confirm deletion through this backend's write target scope.

        Custom deletion belongs here so the preview root and the native Hasura
        delete share the same policy and destructive work.
        """

        del info
        return delete_by_public_id(
            self.model,
            str(pk),
            confirm=confirm,
            queryset=self.write_target_queryset(),
        )

    def delete(self, info: strawberry.Info, pk: str) -> Any | None:
        """Confirm deletion and return the deleted instance, raising on blockers."""

        preview = self.delete_preview(info, pk, confirm=True)
        preview.require_no_blockers()
        return preview.deleted_instance

    def _decode_public_id_fields(
        self,
        data: dict[str, Any],
        public_id_fields: Mapping[str, type[models.Model]] | None = None,
    ) -> dict[str, Any]:
        """Translate public IDs under the caller into Django-native write values.

        ``public_id_fields`` defaults to the parent's map; a child line write
        passes the child's own map (its owner model resolves the field kind).
        """

        field_models: Mapping[str, type[models.Model]]
        if public_id_fields is None:
            field_models = self.public_id_fields
            owner_model = self.model
        else:
            field_models = public_id_fields
            owner_model = self.lines.model if self.lines is not None else self.model
        out: dict[str, Any] = {}
        for key, value in data.items():
            related_model = field_models.get(key)
            if related_model is None:
                # ImplClassField.key_for/enum_member_for prefer member names;
                # choices writes must prefer stored values when those collide.
                out[key] = _choices_wire_value(owner_model, key, value)
                continue
            try:
                field = owner_model._meta.get_field(key)
            except FieldDoesNotExist:
                field = None
            try:
                if field is not None and field.many_to_many:
                    out[key] = (
                        [_write_public_instance(related_model, item) for item in value] if value is not None else None
                    )
                    continue
                instance = _write_public_instance(related_model, value)
                out[f"{key}_id"] = None if instance is None else instance.pk
            except ValidationError as error:
                raise ValidationError({key: error}) from error
        return out


class HierarchyWriteBackend(AngeeHasuraWriteBackend):
    """Route bound parent changes through the hierarchy's authorized reparent verb."""

    def _update_row(self, info: strawberry.Info, instance: Any, data: dict[str, Any]) -> Any:
        data = dict(data)
        if "parent_id" in data:
            parent_id = data.pop("parent_id")
            parent_model = instance._meta.get_field("parent").related_model
            if parent_id != instance.parent_id:
                instance.reparent(None if parent_id is None else parent_model(pk=parent_id))
        return super()._update_row(info, instance, data) if data else instance


def _choices_wire_value(owner_model: type[models.Model], name: str, value: Any) -> Any:
    """Translate a read-side enum member name onto the choices value it stores.

    Hasura insert/patch inputs carry choices columns as ``String`` while the
    read surface projects the ``TextChoices`` enum serialized by member name,
    so a console read→write round-trip posts the NAME (``"PYDANTIC"``) where
    the column stores the value (``"pydantic"``). Accept the member name
    alongside the stored value; a string that is neither passes through for
    ``full_clean`` to reject. A value that is itself a valid stored value is
    never remapped, even when it collides with another member's name.
    """

    if not isinstance(value, str):
        return value
    try:
        field = owner_model._meta.get_field(name)
    except FieldDoesNotExist:
        return value
    # django-choices-field declares choices_enum only on its enum-backed fields.
    enum = getattr(field, "choices_enum", None)
    if enum is None:
        return value
    member = enum.__members__.get(value)
    if member is None or value in enum._value2member_map_:
        return value
    return member.value


def public_pk_decoder(model: type[models.Model]) -> Callable[[Any], Any]:
    """Return a decoder from Angee public id to database primary key."""

    return lambda value: _public_pk(model, value)


def _relation_axis_fields(model: type[models.Model], paths: Sequence[str]) -> dict[str, Any]:
    """Resolve declared to-one relation axes."""
    relations = {}
    for path in paths:
        try:
            field = require_field_for_path(model, path)
        except FieldPathError:
            continue
        if is_to_one_relation(field):
            relations[path] = field
    return relations


class _UnresolvedRelationID(models.Value):
    """An identity miss, distinct from an explicit NULL comparison operand."""

    def __init__(self) -> None:
        super().__init__(None, output_field=models.IntegerField())


def _nonmatching_relation_sql(lookup: models.Lookup, compiler: Any, connection: Any) -> tuple[str, list[Any]]:
    """False for a readable key, UNKNOWN for a redacted/missing parent."""

    lhs, params = lookup.process_lhs(compiler, connection)
    return f"{lhs} <> {lhs}", [*params, *params]


class _RelationExact(Exact):
    def as_sql(self, compiler: Any, connection: Any) -> _AsSqlType:
        if isinstance(self.rhs, _UnresolvedRelationID):
            return _nonmatching_relation_sql(self, compiler, connection)
        return super().as_sql(compiler, connection)


class _RelationIn(In):
    rhs: Any

    def get_prep_lookup(self) -> Any:
        if self.rhs_is_direct_value():
            self.rhs = [value for value in self.rhs if not isinstance(value, _UnresolvedRelationID)]
        return super().get_prep_lookup()

    def as_sql(self, compiler: Any, connection: Any) -> _AsSqlType:
        if self.rhs_is_direct_value() and not self.rhs:
            return _nonmatching_relation_sql(self, compiler, connection)
        return super().as_sql(compiler, connection)


def _relation_axis_alias(path: str) -> str:
    """An injective ORM alias without lookup separators or model-field names."""

    return f"_angee_relation_{path.encode().hex()}"


@dataclass(frozen=True)
class _DecodedRelationID:
    value: Any


@dataclass(frozen=True)
class _RelationIDDecoder:
    """Actor-readable public identities prepared once for each input tree."""

    model: type[models.Model]
    decoder: Callable[[Any], Any] | None = None

    def __call__(self, value: _DecodedRelationID) -> Any:
        return value.value

    def resolve(self, values: Iterable[str], source: models.QuerySet[Any]) -> dict[str, _DecodedRelationID]:
        """Read the operands' targets as ``source`` reads its relations (``relation_read_queryset``)."""
        queryset = relation_read_queryset(self.model, source).scoped_for_aggregate()
        instances = instances_from_public_ids(self.model, values, queryset=queryset)
        return {
            value: _DecodedRelationID(self.decoder(value) if self.decoder is not None else instance.pk)
            for value, instance in instances.items()
        }


class _RelationFilterExtension(FieldExtension):
    """Batch identity operands; leave bool-expression traversal to Hasura.

    Relation comparisons run against the redacted key alias, which is the raw
    key or NULL. Outside ``_not``, an ``_eq``/``_in`` on it implies the same
    match on the raw key column, which the database seeks by index instead of
    evaluating the guarded alias for every row; that match is added. A direct
    relation's operands resolve through its target's read scope, the alias's
    only guard, so there the raw-key match replaces the alias. Under ``_not``
    the alias's UNKNOWN must not become FALSE, so negated comparisons keep only
    the alias.
    """

    def __init__(
        self,
        decoders: Mapping[str, Callable[[Any], Any]],
        source: Callable[..., Any],
        filter_type: type,
        aliases: Mapping[str, str],
    ) -> None:
        self.decoders = {name: decoder for name, decoder in decoders.items() if isinstance(decoder, _RelationIDDecoder)}
        self.source = source
        self.filter_type = filter_type
        self.aliases = aliases
        self.keys = {alias: path for path, alias in aliases.items()}
        self.resolved = {alias for alias, path in self.keys.items() if alias in self.decoders and "__" not in path}
        self.negation = next(
            field.python_name
            for field in get_object_definition(filter_type, strict=True).fields
            if field.graphql_name == "_not"
        )
        # An internal dataclass adapts field names only, plus each relation's raw
        # key path. The public input and native Hasura's boolean/operator
        # translation remain unchanged.
        self.aliased_type = dataclasses.make_dataclass(
            "RelationFilter",
            [
                *((aliases.get(field.name, field.name), Any) for field in dataclasses.fields(filter_type)),
                *((path, Any, dataclasses.field(default=strawberry.UNSET)) for path in aliases),
            ],
            kw_only=True,
        )

    def resolve(self, next_: Callable[..., Any], source: Any, info: strawberry.Info, **kwargs: Any) -> Any:
        kwargs["where"] = self.prepare(info, kwargs.get("where"))
        return next_(source, info, **kwargs)

    async def resolve_async(
        self,
        next_: Callable[..., Awaitable[Any]],
        source: Any,
        info: strawberry.Info,
        **kwargs: Any,
    ) -> Any:
        kwargs["where"] = await sync_to_async(self.prepare)(info, kwargs.get("where"))
        return await next_(source, info, **kwargs)

    def prepare(self, info: strawberry.Info, where: Any) -> Any:
        return self._prepare(where, lambda: self.source(info))

    def prepare_queryset(self, queryset: models.QuerySet[Any], where: Any) -> Any:
        """Resolve a fresh input tree under the executing queryset's actor."""
        return self._prepare(where, lambda: queryset)

    def _prepare(self, where: Any, source: Callable[[], models.QuerySet[Any]]) -> Any:
        comparisons: dict[str, list[Any]] = {}
        positive: list[tuple[Any, str, Any]] = []

        def adapt(value: Any, negated: bool = False) -> Any:
            if isinstance(value, list):
                return [adapt(item, negated) for item in value]
            if not dataclasses.is_dataclass(value) or isinstance(value, type):
                return value
            if not isinstance(value, self.filter_type):
                return dataclasses.replace(
                    value,
                    **{field.name: adapt(getattr(value, field.name), negated) for field in dataclasses.fields(value)},
                )
            fields = {
                self.aliases.get(field.name, field.name): adapt(
                    getattr(value, field.name),
                    negated or field.name == self.negation,
                )
                for field in dataclasses.fields(value)
            }
            adapted = self.aliased_type(**fields)
            for name, item in fields.items():
                if item is None or item is strawberry.UNSET:
                    continue
                if name in self.decoders:
                    comparisons.setdefault(name, []).append(item)
                if name in self.keys and not negated:
                    positive.append((adapted, name, item))
            return adapted

        prepared = adapt(where)
        if comparisons:
            reading = source()
            for name, items in comparisons.items():
                operands = [
                    (item, field.name, getattr(item, field.name))
                    for item in items
                    for field in dataclasses.fields(item)
                    if field.name != "is_null" and getattr(item, field.name) not in (None, strawberry.UNSET)
                ]
                values = {
                    str(value)
                    for _, _, operand in operands
                    for value in (operand if isinstance(operand, list) else [operand])
                }
                resolved = self.decoders[name].resolve(values, reading) if values else {}
                missing = _DecodedRelationID(_UnresolvedRelationID())
                for item, attribute, operand in operands:
                    setattr(
                        item,
                        attribute,
                        (
                            [resolved.get(str(value), missing) for value in operand]
                            if isinstance(operand, list)
                            else resolved.get(str(operand), missing)
                        ),
                    )
        for adapted, alias, item in positive:
            match, whole = _key_match(item)
            setattr(adapted, self.keys[alias], match)
            if whole and alias in self.resolved:
                setattr(adapted, alias, strawberry.UNSET)
        return prepared


def _key_match(comparison: Any) -> tuple[Any, bool]:
    """Return the raw-key ``_eq``/``_in`` a redacted relation comparison implies.

    The flag says whether that match states the whole comparison. An operand
    that resolved to no readable row matches nothing, so it becomes an empty
    membership; ``UNSET`` means the comparison implies no key match.
    """

    def unresolved(operand: Any) -> bool:
        return isinstance(operand, _DecodedRelationID) and isinstance(operand.value, _UnresolvedRelationID)

    operators = {field.name: getattr(comparison, field.name) for field in dataclasses.fields(comparison)}
    identity = {
        name
        for name in ("eq", "in_")
        if name in operators and operators[name] is not None and operators[name] is not strawberry.UNSET
    }
    if not identity:
        return strawberry.UNSET, False
    whole = all(name in identity or value is strawberry.UNSET for name, value in operators.items())
    if unresolved(operators.get("eq")):
        match: dict[str, Any] = {"in_": []}
    else:
        match = {name: operators[name] for name in identity}
        if "in_" in match:
            match["in_"] = [operand for operand in match["in_"] if not unresolved(operand)]
    return dataclasses.replace(comparison, **{name: match.get(name, strawberry.UNSET) for name in operators}), whole


def _relation_filter_decoders(
    model: type[models.Model],
    *,
    filterable: Sequence[str],
    declared: Mapping[str, Callable[[Any], Any]] | None,
) -> Mapping[str, Callable[[Any], Any]] | None:
    """Return the filter decoders for filterable public-id relation columns.

    A filterable relation whose related model carries a
    public identity is filtered by that related row's public id — the node
    projects the relation as one — so its ``bool_exp`` operand is a public id,
    never the raw primary key. Each such operand resolves through the related
    model's identity owner through its actor read scope. Caller-declared
    decoders retain their conversion after the same read preflight.
    """

    decoders = dict(declared or {})
    for name, field in _relation_axis_fields(model, filterable).items():
        related = field.related_model
        if public_data_id_field(related) is None:
            continue
        # Django to-one fields expose target_field; to-many relations do not.
        target = getattr(field, "target_field", None)
        if target is not None and not target.primary_key and name not in decoders:
            raise ImproperlyConfigured(
                f"{model._meta.label} filter axis {name!r} targets a non-primary "
                "identity; provide an explicit field_id_decode for that target."
            )
        decoders[name] = _RelationIDDecoder(related, decoder=decoders.get(name))
    return decoders or None


def _public_id_field_models(
    model: type[models.Model],
    fields: Iterable[str],
) -> dict[str, type[models.Model]]:
    """Return related models for public-id write fields declared by name."""

    related: dict[str, type[models.Model]] = {}
    for field_name in fields:
        name = str(field_name)
        try:
            field = model._meta.get_field(name)
        except FieldDoesNotExist as error:
            raise ImproperlyConfigured(f"{model._meta.label} public id field {name!r} does not exist.") from error
        related_model = field.related_model
        if not isinstance(related_model, type) or not issubclass(related_model, models.Model):
            raise ImproperlyConfigured(f"{model._meta.label} public id field {name!r} must be a relation.")
        related[name] = related_model
    return related


def aggregate_queryset(queryset: models.QuerySet[Any]) -> models.QuerySet[Any]:
    """Return the aggregate-safe variant of a REBAC queryset when available.

    REBAC's ``scoped_for_aggregate`` preserves row authorization while disabling
    model field redaction for projection. A plain queryset is returned unchanged.
    User-authored joins retain their normal Django aggregate cardinality.
    """

    return queryset.scoped_for_aggregate() if isinstance(queryset, RebacQuerySet) else queryset


def _model_queryset(
    model: type[models.Model],
) -> Callable[[strawberry.Info], models.QuerySet[Any]]:
    """Return the default unscoped read source for a model resource."""

    def get_queryset(info: strawberry.Info) -> models.QuerySet[Any]:
        del info
        if issubclass(model, TrashMixin):
            return cast(AngeeManager, model._default_manager).including_trashed()
        return model._default_manager.all()

    return get_queryset


def _aggregate_queryset(
    read_queryset: Callable[[strawberry.Info], models.QuerySet[Any]],
) -> Callable[[strawberry.Info], models.QuerySet[Any]]:
    """Return the default aggregate source derived from the read source."""

    def get_aggregate_queryset(info: strawberry.Info) -> models.QuerySet[Any]:
        return aggregate_queryset(read_queryset(info))

    return get_aggregate_queryset


def _relation_scalar_queryset(
    queryset: models.QuerySet[Any],
    paths: Iterable[str],
    *, render: bool = False,
) -> models.QuerySet[Any]:
    """Make relation-path filters and ordering see the same redacted SQL values."""

    expressions = {}
    for path in sorted(set(paths)):
        if "." in path:
            continue
        try:
            field = require_field_for_path(queryset.model, path)
        except FieldPathError:
            continue
        if not (is_to_one_relation(field) or ("__" in path and not field.is_relation)):
            continue
        expression = actor_scoped_relation_expression(queryset, path, render=render)
        if is_to_one_relation(field):
            assert isinstance(field, (models.ForeignObject, ForeignObjectRel))
            target = field.target_field
            # A target PK may itself be an MTI parent link. Django's
            # get_col resolves that chain to its actual scalar field;
            # cloning the link would leave an unbound relation field.
            output = target.get_col(target.model._meta.db_table).output_field.clone()
            output.null = False  # SQL NOT must preserve UNKNOWN for redacted NULLs.
            output.register_lookup(_RelationExact)
            output.register_lookup(_RelationIn)
            expression = models.ExpressionWrapper(expression if expression is not None else models.F(path), output)
        if expression is not None:
            alias = _relation_axis_alias(path) if field.is_relation else path
            expressions[alias] = _scalar_alias_expression(queryset, expression)
    return queryset.alias(**expressions) if expressions else queryset


def _group_by_expression_provider(
    info: strawberry.Info,
    queryset: models.QuerySet[Any],
    spec: list[tuple[str, Any]],
    *,
    labels: frozenset[str],
) -> Mapping[str, Combinable]:
    """Project selected related axes through actor-scoped guards.

    A relation, and its label (``labels``) grouped beside it, name an unreadable
    target by identity; any other scalar of one, a label grouped alone included,
    groups as NULL, as filters and ordering read it.
    """

    del info
    expressions: dict[str, Combinable] = {}
    grouped = dict.fromkeys(path for path, _granularity in spec)
    for path in grouped:
        if "." in path:
            continue
        render = is_to_one_relation(require_field_for_path(queryset.model, path)) or (
            path in labels and path.rpartition("__")[0] in grouped
        )
        expression = actor_scoped_relation_expression(queryset, path, render=render)
        if expression is not None:
            expressions[path] = expression
    return expressions


def declared_hasura_resource_fields(
    model: type[models.Model],
    attribute: str,
) -> tuple[str, ...]:
    """Return Hasura resource fields declared by a composed model or extension base.

    Same-row model extensions own the fields they add and may declare which of
    those fields are writable/filterable/sortable on a Hasura resource by
    setting ``attribute`` on their source model class. The composed runtime model
    inherits those bases; this helper gathers only directly declared attributes
    from the MRO so a downstream extension can contribute without the base addon
    importing it. Filter/sort and container-scope declarations also accept
    scalar/to-one ORM paths; write declarations retain concrete-field contracts.
    """

    fields: list[str] = []
    for cls in reversed(model.__mro__):
        if attribute not in cls.__dict__:
            continue
        value = cls.__dict__[attribute]
        if isinstance(value, str) or not isinstance(value, Sequence):
            raise ImproperlyConfigured(
                f"{cls.__module__}.{cls.__name__}.{attribute} must be a sequence of field names."
            )
        for item in value:
            field = str(item)
            try:
                if attribute in {"hasura_sortable_fields", "hasura_filterable_fields", "hasura_container_scope_fields"}:
                    require_field_for_path(model, field)
                else:
                    model._meta.get_field(field)
            except (FieldDoesNotExist, FieldPathError) as error:
                raise ImproperlyConfigured(
                    f"{cls.__module__}.{cls.__name__}.{attribute} declares invalid field {field!r} "
                    f"on {model._meta.label}."
                ) from error
            if attribute in ("hasura_sortable_fields", "hasura_filterable_fields"):
                field = field.replace(".", "__")
            if field not in fields:
                fields.append(field)
    return tuple(fields)


def declared_hasura_write_relation_fields(model: type[models.Model]) -> tuple[str, ...]:
    """Project contributed writable relations from the canonical field declarations."""

    fields = dict.fromkeys(
        field
        for attribute in ("hasura_insertable_fields", "hasura_updatable_fields")
        for field in declared_hasura_resource_fields(model, attribute)
    )
    return tuple(name for name in fields if _is_writable_relation(model._meta.get_field(name)))


@cache
def _declared_aliases(
    model: type[models.Model],
) -> tuple[dict[str, SortAlias], dict[str, tuple[models.Expression, tuple[str, ...]]]]:
    """Collect model-owned ``hasura_aliases`` for sorting and filtering.

    Each directly declared mapping contributes wire names and Django expressions,
    e.g. ``{"label": NullIf(F("party__display_name"), Value(""))}``. Expressions
    compose ``F``, ``Value``, ``Func`` and arithmetic; opaque SQL, subqueries and
    predicate trees are refused because their read paths cannot be validated by
    this contract. Every referenced path is checked for field gates and guarded
    by the same actor-scoped expression as grouping and filtering. An unreadable
    hop makes the entire alias NULL, including expressions with fallbacks.

    Aliases are automatically sortable. Duplicate MRO declarations fail rather
    than letting an extension silently replace another extension's expression.
    """

    aliases: dict[str, SortAlias] = {}
    filters: dict[str, tuple[models.Expression, tuple[str, ...]]] = {}
    for cls in reversed(model.__mro__):
        declaration = cls.__dict__.get("hasura_aliases", {})
        if not isinstance(declaration, Mapping):
            raise ImproperlyConfigured(f"{cls.__name__}.hasura_aliases must be a mapping.")
        for name, expression in declaration.items():
            if name in aliases:
                raise ImproperlyConfigured(f"{model._meta.label} declares duplicate sortable alias {name!r}.")
            if isinstance(expression, str):
                path = expression.replace(".", "__")
                try:
                    field = require_field_for_path(model, path)
                except FieldPathError as error:
                    raise ImproperlyConfigured(
                        f"{model._meta.label} alias {name!r} declares invalid path {path!r}."
                    ) from error
                if field.is_relation:
                    raise ImproperlyConfigured(f"{model._meta.label} alias {name!r} must target a scalar field.")
                expression = models.F(path)
            if not isinstance(expression, (models.F, models.Expression)):
                raise ImproperlyConfigured(f"{model._meta.label} alias {name!r} must be a path or Django expression.")
            paths: set[str] = set()
            for part in (expression,) if isinstance(expression, models.F) else expression.flatten():
                if isinstance(part, models.F):
                    if isinstance(part, models.OuterRef) or not isinstance(part.name, str):
                        raise ImproperlyConfigured(
                            f"{model._meta.label} sortable alias {name!r} cannot reference an outer query."
                        )
                    try:
                        require_field_for_path(model, part.name)
                    except FieldPathError as error:
                        raise ImproperlyConfigured(
                            f"{model._meta.label} sortable alias {name!r} declares invalid path {part.name!r}."
                        ) from error
                    paths.add(part.name)
                elif not isinstance(part, (models.Func, models.Value, models.ExpressionWrapper, CombinedExpression)):
                    raise ImproperlyConfigured(
                        f"{model._meta.label} sortable alias {name!r} must compose F, Value, Func or arithmetic."
                    )
            assert_no_gated_read_fields(
                model,
                paths,
                f"sortable alias {name!r}",
                "field-gated reads cannot be query axes",
                definition_for=declared_rebac_definition,
            )
            expression = models.ExpressionWrapper(
                expression,
                output_field=expression.resolve_expression(model._default_manager.all().query).output_field,
            )
            aliases[name] = SortAlias(
                f"_angee_sort_{name}",
                partial(_sortable_alias_expression, expression, tuple(sorted(paths))),
            )
            filters[name] = (expression, tuple(sorted(paths)))
    return aliases, filters


@dataclass(frozen=True)
class HasuraFilterExpression:
    """A model-owned computed filter that adapts operands without changing its comparison type."""

    expression: Callable[[models.QuerySet[Any]], BaseExpression]
    decode_operand: Callable[[Any], Any]


def _declared_filter_expressions(
    model: type[models.Model],
) -> dict[str, Callable[[models.QuerySet[Any]], BaseExpression] | HasuraFilterExpression]:
    """Collect model-owned ``hasura_filter_expressions`` from the model and its extension bases.

    Each mapping names filter-only predicates as providers taking the target
    queryset, exactly as ``filter_expressions`` takes them, e.g.
    ``{"requested_by_viewer": requested_by_viewer}`` on an intake base composed
    onto ``projects.Task``. A provider may read the queryset's actor; it owns its
    access rule, because unlike ``hasura_aliases`` its subqueries are not path-
    checked. A :class:`HasuraFilterExpression` can also adapt operands for the
    native comparison derived from its output field. Duplicate MRO declarations
    fail rather than letting one extension replace another's predicate.
    """

    expressions: dict[str, Callable[[models.QuerySet[Any]], BaseExpression] | HasuraFilterExpression] = {}
    for cls in reversed(model.__mro__):
        declaration = cls.__dict__.get("hasura_filter_expressions", {})
        if not isinstance(declaration, Mapping):
            raise ImproperlyConfigured(f"{cls.__name__}.hasura_filter_expressions must be a mapping.")
        for name, provider in declaration.items():
            if name in expressions:
                raise ImproperlyConfigured(f"{model._meta.label} declares duplicate filter expression {name!r}.")
            if isinstance(provider, HasuraFilterExpression):
                valid = callable(provider.expression) and callable(provider.decode_operand)
            else:
                valid = callable(provider)
            if not valid:
                raise ImproperlyConfigured(
                    f"{model._meta.label} filter expression {name!r} must be a provider taking the target queryset."
                )
            expressions[name] = provider
    return expressions


def _check_filter_expression_names(
    model: type[models.Model],
    names: Iterable[str],
    existing_filters: set[str],
) -> None:
    """Keep computed filters additive to model fields, resource filters and Hasura combinators."""

    for name in sorted(names):
        if name in {"_and", "_or", "_not"}:
            raise ImproperlyConfigured(
                f"{model._meta.label} filter expression {name!r} is a reserved Hasura combinator."
            )
        if _has_model_field(model, name):
            raise ImproperlyConfigured(f"{model._meta.label} filter expression {name!r} shadows a model field.")
        if name in existing_filters:
            raise ImproperlyConfigured(f"{model._meta.label} filter expression {name!r} shadows a resource filter.")


def _sortable_alias_expression(
    expression: Combinable,
    paths: tuple[str, ...],
    info: strawberry.Info | None,
    queryset: models.QuerySet[Any],
) -> Combinable:
    """Guard a declared value at native Hasura's resolved ordering boundary."""

    del info
    for path in paths:
        guarded = actor_scoped_relation_expression(queryset, path, value=expression)
        if guarded is not None:
            expression = guarded
    return expression


def with_filter_aliases[M: models.Model](queryset: models.QuerySet[M]) -> models.QuerySet[M]:
    """Register unselected aliases; field ``annotate`` hints promote selected ones."""
    projected = {}
    for name, (expression, paths) in _declared_aliases(queryset.model)[1].items():
        if name in queryset.query.annotations:
            continue
        projected[name] = _scalar_alias_expression(
            queryset,
            _sortable_alias_expression(expression, paths, None, queryset),
        )
    return queryset.alias(**projected) if projected else queryset


def _scalar_alias_expression(queryset: models.QuerySet[Any], expression: Combinable) -> Combinable:
    """Keep an unused alias's related joins out of its containing row query."""

    column = expression.expression if isinstance(expression, models.ExpressionWrapper) else expression
    if isinstance(column, models.F) and column.name in {
        field.attname for field in queryset.model._meta.local_concrete_fields
    }:
        return expression
    source = _composition_queryset(queryset.model).order_by().filter(pk=models.OuterRef("pk"))
    return models.Subquery(source.annotate(_angee_scalar=expression).values("_angee_scalar")[:1])


def _composition_queryset(model: type[models.Model]) -> models.QuerySet[Any]:
    """Return an elevated declaration-time queryset for framework or upstream models."""

    if issubclass(model, AngeeModel):
        return model.system_queryset()
    return model._base_manager.all()


def _public_pk(model: type[models.Model], value: Any) -> Any:
    """Decode identity without an existence check; read roots own row scope."""

    field = public_data_id_field(model)
    if field is not None:
        return field.public_id_to_value(value)
    instance = instance_from_public_id(model, str(value), queryset=_composition_queryset(model))
    return None if instance is None else instance.pk


def _write_public_instance(model: type[models.Model], value: Any) -> Any:
    """Decode one write relation public id through the actor-scoped write owner."""

    if value in (None, ""):
        return None
    return require_instance_for_id(
        model,
        str(value),
        queryset=write_queryset(model),
    )


def _relation_group_key_encoders(
    model: type[models.Model],
    paths: Sequence[str],
) -> dict[str, Callable[[Any], Any]]:
    """Bind public identities once; the aggregate owner shapes each key."""

    encoders: dict[str, Callable[[Any], Any]] = {}
    for path, field in _relation_axis_fields(model, paths).items():
        # Django to-one fields expose target_field; to-many relations do not.
        target = getattr(field, "target_field", None)
        if target is not None and not target.primary_key:
            raise ImproperlyConfigured(
                f"{model._meta.label} group axis {path!r} targets non-primary "
                "identity; public group keys require a primary-key relation."
            )
        encoders[path] = partial(public_id_for, field.related_model)
    return encoders


@dataclass
class _FilterKeys:
    in_: models.QuerySet[Any]


@dataclass
class _FilterMembership:
    pk: _FilterKeys


class _FilterInputExtension(FieldExtension):
    """Bridge input donors and safe SQL aliases to Hasura's dataclass visitor.

    Nested relation expressions use flat aliases because Django interprets
    overlapping ``__`` annotation names as transforms of the shortest prefix.
    Public inputs retain their native names; only the runtime visitor keys move.
    """

    def __init__(
        self, base: type, donor: type | None, aliases: Mapping[str, str],
        *, predicates: Mapping[str, Callable[[Any], models.Q]] | None = None,
        model: type[models.Model] | None = None,
    ) -> None:
        self.base = base
        self.aliases = aliases
        self.predicates = predicates or {}
        self.model = model
        self.combined = (
            base
            if donor is None
            else dataclasses.make_dataclass(
                f"{base.__name__}WithExpressions",
                [],
                bases=(base, donor),
                kw_only=True,
            )
        )
        self.mapped = (
            dataclasses.make_dataclass(
                f"{base.__name__}Columns",
                [
                    (aliases.get(field.name, field.name), Any, dataclasses.field(default=strawberry.UNSET))
                    for field in dataclasses.fields(self.combined)
                ],
                kw_only=True,
            )
            if aliases
            else self.combined
        )

    def map_arguments(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        return {key: self._value(value) for key, value in kwargs.items()}

    def resolve(self, next_: Callable[..., Any], source: Any, info: strawberry.Info, **kwargs: Any) -> Any:
        return next_(source, info, **self.map_arguments(kwargs))

    async def resolve_async(self, next_: Callable[..., Any], source: Any, info: strawberry.Info, **kwargs: Any) -> Any:
        return await next_(source, info, **self.map_arguments(kwargs))

    def _value(self, value: Any) -> Any:
        if isinstance(value, self.base):
            fields = {
                self.aliases.get(field.name, field.name): self._value(getattr(value, field.name, strawberry.UNSET))
                for field in dataclasses.fields(self.combined)
            }
            for name, predicate in self.predicates.items():
                comparison = fields.get(name, strawberry.UNSET)
                if comparison is None or comparison is strawberry.UNSET:
                    continue
                assert self.model is not None
                # Native Hasura still walks every Boolean/operator expression.
                # A model-owned predicate becomes structural key membership;
                # the outer queryset retains its actor and optimizer scope.
                keys = self.model._base_manager.filter(predicate(comparison)).order_by().values("pk")
                fields[name] = strawberry.UNSET
                conjunction = fields.get("and_")
                fields["and_"] = [
                    *(conjunction if isinstance(conjunction, list) else []),
                    _FilterMembership(_FilterKeys(keys)),
                ]
            return self.mapped(**fields)
        if isinstance(value, list):
            return [self._value(item) for item in value]
        return value


def _resource_filter_annotation(
    source: Callable[[strawberry.Info], models.QuerySet[Any]],
    expression: Any,
    info: strawberry.Info,
) -> Any:
    """Resolve a contributed scalar for the actor loading the resource node."""
    queryset = source(info)
    return expression(queryset) if callable(expression) else expression


def row_annotations(
    row: models.Model,
    annotations: Mapping[str, Any],
    queryset: models.QuerySet[Any],
) -> dict[str, Any]:
    """Return each named annotation for ``row``: the optimizer's value, else one read for this row.

    A field that declares an ``annotate`` hint reads its value from the row the
    optimizer annotated; a row loaded without it (a mutation payload) is annotated
    here through ``queryset`` filtered to its primary key, one query for all
    missing names. Values may be zero-argument factories: only missing values
    build expressions, whose permission scopes can themselves issue SQL.
    A row ``queryset`` cannot see yields no value for those names.
    """

    values = {name: vars(row)[name] for name in annotations if name in vars(row)}
    missing = {
        name: expression() if callable(expression) else expression
        for name, expression in annotations.items() if name not in values
    }
    if missing:
        values.update(queryset.filter(pk=row.pk).annotate(**missing).values(*missing).first() or {})
    return values


def _resource_filter_value(
    name: str,
    source: Callable[[strawberry.Info], models.QuerySet[Any]],
    expression: Any,
    output: Any,
) -> Callable[..., Any]:
    """Resolve a contributed scalar from the optimizer's annotation, or read it for one row.

    A row loaded without the annotation (a mutation payload) is read once through
    the same actor-scoped source the annotation uses.
    """

    def resolve(root: Any, info: strawberry.Info) -> Any:
        if name in vars(root):
            return vars(root)[name]
        queryset = source(info)
        annotation = expression(queryset) if callable(expression) else expression
        return row_annotations(root, {name: annotation}, queryset).get(name)

    resolve.__annotations__["return"] = output
    return resolve


def _resource_filter_projection(
    node: type,
    model: type[models.Model],
    expressions: tuple[tuple[str, Any], ...],
    source: Callable[[strawberry.Info], models.QuerySet[Any]],
) -> type:
    """Native type extensions expose contributed filters as readable badge values."""
    definition = get_object_definition(node, strict=True)
    if collisions := {field.python_name for field in definition.fields} & dict(expressions).keys():
        raise ImproperlyConfigured(f"{definition.name} shadows contributed resource fields: {sorted(collisions)}.")
    empty = _composition_queryset(model).none()
    outputs = {
        name: field_type_map[type((expression(empty) if callable(expression) else expression).output_field)]
        for name, expression in expressions
    }
    attributes = {
        "__annotations__": outputs,
        **{
            name: strawberry_django.field(
                annotate={name: partial(_resource_filter_annotation, source, expression)},
                resolver=_resource_filter_value(name, source, expression, outputs[name]),
            )
            for name, expression in expressions
        },
    }
    return strawberry_django.type(model, name=definition.name, extend=True)(
        type(f"{definition.name}ResourceFilters", (), attributes),
    )


def optimize_selection[M: models.Model](queryset: models.QuerySet[M], info: strawberry.Info) -> models.QuerySet[M]:
    """Load what the selection ``info`` names for a queryset a resolver materializes itself.

    The request's active optimizer extension decides, as it does for root fields;
    outside one, REBAC's guarded ``optimize`` applies the same hints.
    """

    active = optimizer.get()
    return active.optimize(queryset, info) if active is not None else optimize(queryset, info)


def group_rows_field(
    node: type,
    resolve: Callable[[GroupFieldBatch, int], Sequence[Sequence[Any]]],
) -> GroupField:
    """Declare ``<res>_group.rows``: every group's first page from one read per groups page.

    ``limit`` is the client's declared per-group page size, required and refused
    outside the page bound (``valid_page_size``); a groups page wider than
    ``MAX_PAGE_SIZE`` that selects rows is refused the same way, before its rows
    statement. ``order_by`` is the list root's own ordering.
    ``resolve(batch, limit)`` returns one page per group in ``batch.groups`` order.
    """

    def pages(batch: GroupFieldBatch) -> Sequence[Sequence[Any]]:
        limit = valid_page_size(batch.arguments["limit"])
        if len(batch.groups) > MAX_PAGE_SIZE:
            raise BadRequest(f"Group rows carry at most {MAX_PAGE_SIZE} groups; page the groups with a limit.")
        return resolve(batch, limit) if batch.groups else []

    return GroupField(
        type=list[node],  # type: ignore[valid-type]
        arguments=lambda inputs: {"limit": int, "order_by": list[inputs.order_by] | None},  # type: ignore[name-defined]
        defaults={"order_by": None},
        resolve=pages,
        description="The group's first page of rows, read for the whole groups page at once.",
    )


def _group_bucket_drills(
    model: type[models.Model],
    axes: Mapping[str, DataQueryAxis],
    group_by: Sequence[tuple[str, Any]],
) -> list[DataQueryDrill]:
    """Return the drills that select one bucket of the translated ``group_by`` spec.

    A selected relation's label axis rides on its relation's drill.
    """

    selected = {path for path, _ in group_by}
    drills: list[DataQueryDrill] = []
    for path, granularity in group_by:
        axis = axes.get(path)
        if axis is None:
            raise ValueError(f"{model._meta.label} has no group axis {path!r}.")
        if axis.kind != "relation" and any(
            other != path and path.startswith(f"{other}__") and other in axes and axes[other].kind == "relation"
            for other in selected
        ):
            continue
        drill = (
            axis.drill
            if granularity is None
            else next(
                (item.drill for item in axis.extractions if item.name == granularity.value),
                None,
            )
        )
        if drill is None:
            raise ValueError(f"{model._meta.label} group axis {path!r} has no drill, so its groups carry no rows.")
        drills.append(drill)
    return drills


@dataclass(frozen=True)
class _GroupPartition:
    """A groups page's buckets as one predicate and one partition key per row.

    Each drill compares one expression once, so a relation's redacted key alias
    is read once, never once per group. ``partitions`` rank the rows per bucket;
    ``keys[name]`` is the expression whose value names a row's bucket on one
    drill, and ``index`` maps a bucket's values, in ``keys`` order, to its group.
    """

    predicate: models.Q
    partitions: list[BaseExpression | models.F]
    keys: dict[str, BaseExpression | models.F]
    index: dict[tuple[Hashable, ...], int]


def _group_partition(
    model: type[models.Model],
    drills: Sequence[DataQueryDrill],
    keys: Sequence[Any],
) -> _GroupPartition:
    """Select every bucket of the groups page by its drills over the list read's redacted values."""

    predicate = models.Q()
    partitions: list[BaseExpression | models.F] = []
    expressions: dict[str, BaseExpression | models.F] = {}
    columns: list[list[Hashable]] = []
    for position, drill in enumerate(drills):
        condition, partition, expression, values = _drill_partition(model, drill, keys)
        predicate &= condition
        partitions.append(partition)
        expressions[f"_angee_group_key_{position}"] = expression
        columns.append([_bucket_value(value) for value in values])
    index = {values: group for group, values in enumerate(zip(*columns, strict=True))} if columns else {}
    return _GroupPartition(predicate, partitions, expressions, index)


def _drill_partition(
    model: type[models.Model],
    drill: DataQueryDrill,
    keys: Sequence[Any],
) -> tuple[models.Q, BaseExpression | models.F, BaseExpression | models.F, list[Any]]:
    """One drill's predicate over every group, its partition and key expressions, and each group's value."""

    if drill.kind == "range":
        field = require_field_for_path(model, drill.field)
        spans: list[tuple[Any, Any]] = []
        values: list[Any] = []
        for key in keys:
            if getattr(key, drill.value_key) is None:
                values.append(None)
                continue
            span = getattr(key, cast(str, drill.range_key))
            start, end = span.from_, span.to
            if isinstance(field, models.DateField) and not isinstance(field, models.DateTimeField):
                # A date-only column compares dates; a span may already carry them.
                start, end = (value.date() if isinstance(value, datetime) else value for value in (start, end))
            if (start, end) not in spans:
                spans.append((start, end))
            values.append(spans.index((start, end)))
        arms = [models.Q(**{f"{drill.field}__gte": start, f"{drill.field}__lt": end}) for start, end in spans]
        condition = reduce(operator.or_, arms, models.Q(pk__in=[]))
        if None in values:
            condition |= models.Q(**{f"{drill.field}__isnull": True})
        # A range compares the row's own column; its one arm per span reads no subquery.
        expression: BaseExpression | models.F = models.Case(
            *(models.When(arm, then=models.Value(position)) for position, arm in enumerate(arms)),
            output_field=models.IntegerField(),
        )
        return condition, expression, expression, values
    if drill.kind == "json":
        lookup = f"{drill.field}__{(drill.json_path or '').replace('.', '__')}"
        values = [getattr(key, drill.value_key) for key in keys]
        missing = models.Q(**{f"{lookup}__isnull": True}) | models.Q(**{lookup: None})
        expression = models.F(lookup)
        # A missing key and a JSON null are one bucket, so both rank as SQL null; the
        # key itself is read through the native key transform, which decodes either as None.
        partition: BaseExpression | models.F = models.Case(
            models.When(missing, then=models.Value(None)),
            default=expression,
        )
    elif drill.kind == "identity":
        # A relation compares its redacted key alias, as relation filters and groups do.
        lookup = _relation_axis_alias(drill.field)
        related = cast(Any, require_field_for_path(model, drill.field)).related_model
        values = [
            None if (value := getattr(key, drill.value_key)) is None else _public_pk(related, value) for key in keys
        ]
        missing = models.Q(**{f"{lookup}__isnull": True})
        expression = partition = models.F(lookup)
    else:
        # A value drill may name a declared filter expression rather than a field.
        lookup = drill.field
        values = [_drill_value(drill, getattr(key, drill.value_key)) for key in keys]
        missing = models.Q(**{f"{lookup}__isnull": True})
        expression = partition = models.F(lookup)
    present = [value for value in values if value is not None]
    condition = models.Q(**{f"{lookup}__in": present}) if present else models.Q(pk__in=[])
    return (condition | missing if None in values else condition), partition, expression, values


def _drill_value(drill: DataQueryDrill, value: Any) -> Any:
    """A value drill's group value as the database compares it."""

    if isinstance(value, enum.Enum):
        value = value.value
    if drill.value_transform == "json" and isinstance(value, str):
        value = json.loads(value)
    return value


def _bucket_value(value: Any) -> Hashable:
    """One bucket value as a hashable key, whether a group key or a row's partition value.

    A boolean is its own bucket: JSON ``true`` and ``1`` (``False`` and ``0``) hash alike
    in Python but are different groups.
    """

    if isinstance(value, bool):
        return (bool, value)
    return value if isinstance(value, Hashable) else json.dumps(value, sort_keys=True, default=str)


def _orders_by_pk(model: type[models.Model], term: Any) -> bool:
    """Whether one native ordering term already orders by the primary key."""

    if isinstance(term, models.OrderBy):
        term = term.expression
    name = term.name if isinstance(term, models.F) else term.removeprefix("-") if isinstance(term, str) else None
    pk = model._meta.pk
    return pk is not None and name in {"pk", pk.name, pk.attname}


def _first_rows_per_group(
    queryset: models.QuerySet[Any],
    partition: _GroupPartition,
    *,
    groups: int,
    info: strawberry.Info,
    limit: int,
) -> list[list[Any]]:
    """Read every bucket's first ``limit`` rows in the list root's order with one statement.

    The order is the queryset's own, else its model's ``Meta.ordering``, ending
    on the primary key when neither already does, so a page is deterministic.
    Rank only row identities in a subquery; load rows and bucket keys in the
    outer read. Django's window mask deduplicates selected expressions when
    ordering needs an unselected column, so projecting both a row's column and
    its bucket alias inside that mask would shift the field converters.
    """

    if not isinstance(queryset, AngeeQuerySet):
        raise ImproperlyConfigured(f"{queryset.model._meta.label} group rows need an Angee queryset.")
    model = queryset.model
    ordering = cast(
        list[str | models.Expression | models.F],
        [*queryset.query.order_by] or [*model._meta.ordering],
    )
    if not any(_orders_by_pk(model, term) for term in ordering):
        ordering.append("pk")
    names = list(partition.keys)
    ranked = (
        queryset.filter(partition.predicate)
        .first_per_group(*partition.partitions, order_by=ordering, limit=limit)
        .values("pk")
    )
    kept = queryset.filter(pk__in=ranked).annotate(**partition.keys).order_by(*ordering)
    pages: list[list[Any]] = [[] for _ in range(groups)]
    for row in optimize_selection(kept, info):
        group = partition.index.get(tuple(_bucket_value(getattr(row, name)) for name in names))
        if group is not None:
            pages[group].append(row)
    return pages


def _with_create_only_selectors(model: type[models.Model], declared: Sequence[str] | None) -> list[str] | None:
    """The update allowlist ``declared``, joined by the model's create-only selectors it lacks.

    A create-only selector (:func:`angee.base.fields.create_only_selectors`) changes only when its
    model's save allows it (a repair), so the update input always carries it and the model decides.
    No allowlist (``None``) already means every editable column, the selectors among them.
    """

    if declared is None:
        return None
    named = list(declared)
    return [*named, *(name for name in create_only_selectors(model) if name not in named)]


def hasura_model_resource(  # noqa: PLR0913 - mirrors the upstream declarative builder.
    node: type,
    *,
    model: type[models.Model],
    name: str | None = None,
    filterable: Sequence[str],
    filter_expressions: Mapping[str, BaseExpression | Callable[[models.QuerySet[Any]], BaseExpression]] | None = None,
    filter_predicates: Mapping[str, Callable[[Any], models.Q]] | None = None,
    record_ref_filters: tuple[str, str] | None = None,
    record_ref_requires_read: bool = False,
    sortable: Sequence[str],
    sortable_aliases: Mapping[str, str | SortAlias] | None = None,
    aggregatable: Sequence[str],
    groupable: Sequence[str] = (),
    json_paths: Mapping[str, str] | None = None,
    writable: Sequence[str] | None = None,
    insertable: Sequence[str] | None = None,
    updatable: Sequence[str] | None = None,
    lines: HasuraLines | None = None,
    insert: bool = True,
    update: bool = True,
    delete: bool = True,
    field_id_decode: Mapping[str, Callable[[Any], Any]] | None = None,
    get_queryset: Callable[[strawberry.Info], models.QuerySet[Any]] | None = None,
    get_aggregate_queryset: Callable[[strawberry.Info], models.QuerySet[Any]] | None = None,
    write_backend: WriteBackend | None = None,
    write_permission_classes: Sequence[type[BasePermission]] = (),
    id_decode: Callable[[Any], Any] | None = None,
    id_column: str = "pk",
    model_label: str | None = None,
    public_id_field: str = PUBLIC_ID_FIELD_NAME,
    subject_field: str | None = None,
    row_model: str = "server",
    subtitle: DataResourceSubtitleMetadata | None = None,
    record_representation: str | None = None,
    record_search_fields: Sequence[str] | None = None,
    context_fields: Sequence[str] | None = None,
    summary_fields: Sequence[str] | None = None,
) -> HasuraResource:
    """Build a Hasura resource and attach Angee's model-resource metadata.

    ``strawberry-django-hasura`` owns the portable Hasura dialect mechanics.
    This wrapper owns the Angee seam around that resource: attaching the Phase 1
    ``angee.resources`` metadata contribution, and defaulting the standard glue a
    public-id model resource shares — base/aggregate querysets, the authorized
    write backend, and the public-id ``id`` decoder. A caller overrides any knob
    only where the resource's intent differs (REBAC-scoped reads, a custom write
    backend, a non-``pk`` identity column).

    An ``AngeeHasuraWriteBackend`` declares relation identities once through
    ``public_id_fields``. Those fields supply the native input/filter decoders;
    explicit ``field_id_decode`` entries override their scalar conversion.

    ``filter_predicates`` routes a declared field's native comparison input to
    its model-owned predicate, as structural primary-key membership. Providers
    compose Hasura's ``comparison_to_q`` and own operand decoding. Nested Boolean
    operators, aggregates and stored filters use the same native input visitor;
    the outer resource's read scope remains authoritative.

    An update input always carries the model's create-only implementation selectors
    (:func:`_with_create_only_selectors`); the model's save refuses a change to one except
    while its stored key is not registered, and the resource metadata publishes them.

    ``write_permission_classes`` are the resource's own admission of a write, beside the row's:
    Strawberry permission classes the insert, update and save roots ask before their write backend
    (an administrator-only resource names IAM's ``ADMIN_PERMISSION_CLASSES``).

    A resource with an update root over a model with a create-only implementation selector also
    generates ``<res>_repair_choices(id, field)``, its repair read (:func:`_attach_repair_choices`).

    ``delete=True`` also generates ``<res>_delete(id, confirm=False)`` and its
    delete-preview metadata. The active write backend must implement
    ``delete_preview``; an override of ``delete`` must define it as well, keeping
    both roots on the same deletion policy.

    Models composing ``TrashMixin`` or ``ArchiveMixin`` contribute their flag
    through a native node type extension when it is not already declared.
    The archive flag is also filterable. These read capabilities do not change
    the resource's explicit write fields; field-gated automatic reads fail closed.

    ``lines=HasuraLines(field="lines", model=...)`` (F6) declares an editable
    child-lines relation: the insert surface rides the upstream nested-insert
    shape (``insert_<res>_one(object: {..., lines: {data: [...]}})``) and an
    authored ``<res>_save(pk, patch, lines)`` mutation diff-applies children plus
    patches the parent in one transaction. The default write backend becomes a
    lines-aware :class:`AngeeHasuraWriteBackend`; a caller supplying its own
    ``write_backend`` must make it lines-aware.

    ``ANGEE_GRAPHQL_WRITE_BACKEND_ADAPTER`` may name a factory receiving the
    model and selected native backend, returning a backend plus its native
    ``insert_arguments`` declaration. Addons own those optional write capabilities.

    ``subtitle=DataResourceSubtitleMetadata(...)`` declares the renderer's
    closed created/updated/word-count vocabulary as dotted GraphQL selection
    paths. Every path resolves against ``node`` during metadata emission; adding
    another semantic fact extends the declaration and renderer together.

    ``record_representation`` selects the readable String field generic record
    and relation surfaces use as their human label after final GraphQL naming.
    ``record_search_fields`` declares readable filterable String paths for list
    search and relation pickers. Nested to-one paths use the resource's native
    filter names and emit canonical query paths. Resources that omit it retain
    the standard single representation-field search.
    ``context_fields`` declares the readable fields whose native widgets render
    the compact record-header facts line. ``summary_fields`` declares the
    readable fields a bounded list read returns for each row (the generated MCP
    readers); omitted, the reader returns the representation and status or
    choice fields. Both resolve against the final readable node here; the reader
    applies its own projection rule (bounded, ungated leaves).

    A groupable resource's ``<res>_group`` carries ``rows(limit, order_by)``:
    each group's first page read through the list root's own scoped read, filter
    and ordering, keyed by each group's drill and windowed by
    ``first_per_group`` in one statement per groups page.

    Model ``hasura_aliases`` mappings contribute named Django expression
    sorts automatically, including from extension bases. They use native lazy
    ``SortAlias`` preparation with protected relation hops redacted to NULL.

    A ``filter_expressions`` provider receives the target queryset so actor-aware
    expressions work for requests and stored filters alike. Its output field is
    inspected on an empty queryset at composition; it must perform no row reads.
    Execution prepares each expression only when the translated predicate uses
    it; providers return self-contained expressions over the supplied queryset.
    That field's ``null`` states whether the filter can match NULL: a total
    predicate such as ``BooleanField()`` advertises neither nullability nor
    ``isNull``, while a subquery that can find no row declares ``null=True``.
    Model ``hasura_filter_expressions`` mappings contribute the same filter-only
    predicates from extension bases, so an addon composing onto another addon's
    model adds a filter its owner's resource never names. Both model declaration
    seams must use new names, distinct from existing resource filters and Hasura
    boolean combinators.
    """

    node_definition = get_object_definition(node, strict=True)
    node_fields = {field.python_name for field in node_definition.fields}
    lifecycle_fields = [
        name
        for mixin, name in ((TrashMixin, TRASH_FLAG_FIELD), (ArchiveMixin, ARCHIVE_FLAG_FIELD))
        if issubclass(model, mixin) and name not in node_fields
    ]
    assert_no_gated_read_fields(
        model,
        lifecycle_fields,
        "hasura_model_resource lifecycle fields",
        "automatic lifecycle projections cannot expose field-gated reads",
        definition_for=declared_rebac_definition,
    )
    if issubclass(model, ArchiveMixin):
        filterable = tuple(dict.fromkeys((*filterable, ARCHIVE_FLAG_FIELD)))

    model_aliases, model_filter_aliases = _declared_aliases(cast(Hashable, model))
    expressions = dict(filter_expressions or {})
    contributed_filters: dict[str, Any] = {}
    for provider in resolve_hooks("ANGEE_GRAPHQL_RESOURCE_FILTERS"):
        contributed = provider(model)
        if collisions := contributed.keys() & (expressions.keys() | contributed_filters.keys()):
            raise ImproperlyConfigured(f"{model._meta.label} has duplicate resource filters: {sorted(collisions)}.")
        contributed_filters.update(contributed)
    expressions.update(contributed_filters)
    if collisions := expressions.keys() & model_filter_aliases.keys():
        raise ImproperlyConfigured(f"{model._meta.label} declares duplicate filter aliases: {sorted(collisions)}.")
    expressions.update({name: expression for name, (expression, _) in model_filter_aliases.items()})
    declared_expressions = _declared_filter_expressions(model)
    if collisions := expressions.keys() & declared_expressions.keys():
        raise ImproperlyConfigured(f"{model._meta.label} declares duplicate filter expressions: {sorted(collisions)}.")
    expression_decoders = {
        name: provider.decode_operand
        for name, provider in declared_expressions.items()
        if isinstance(provider, HasuraFilterExpression)
    }
    expressions.update({
        name: provider.expression if isinstance(provider, HasuraFilterExpression) else provider
        for name, provider in declared_expressions.items()
    })
    if record_ref_requires_read and record_ref_filters is None:
        raise ImproperlyConfigured("A record-reference read guard requires record-reference filters.")
    if record_ref_filters is not None:
        if not issubclass(model, RecordRefMixin):
            raise ImproperlyConfigured("Record-reference filters require RecordRefMixin.")
        model_name, id_name = record_ref_filters
        claimed = set(expressions) | set(field_id_decode or {})
        if model_name == id_name or set(record_ref_filters) & claimed:
            raise ImproperlyConfigured("Record-reference filter names must be distinct and unclaimed.")
        reference = model.record_ref_field()
        expressions.update(
            {
                model_name: Concat(
                    f"{reference.ct_field}__app_label",
                    models.Value("."),
                    f"{reference.ct_field}__model",
                    output_field=models.CharField(),
                ),
                id_name: Cast(reference.fk_field, output_field=models.CharField()),
            }
        )
        field_id_decode = {
            **(field_id_decode or {}),
            model_name: str.lower,
            id_name: model.record_public_id_operand,
        }
    container_scopes = set(declared_hasura_resource_fields(model, "hasura_container_scope_fields"))
    # Caller-owned computed filters name themselves in filterable; extension
    # declarations must not replace any filter the resource already owns.
    _check_filter_expression_names(
        model,
        expressions,
        (set(filterable) | container_scopes) - set(filter_expressions or {}) - set(record_ref_filters or ()),
    )
    filterable = tuple(
        dict.fromkeys(
            (
                *filterable,
                *contributed_filters,
                *sorted(container_scopes),
                *model_filter_aliases,
                *declared_expressions,
                *(record_ref_filters or ()),
            )
        )
    )
    if collisions := model_aliases.keys() & (sortable_aliases or {}).keys():
        raise ImproperlyConfigured(f"{model._meta.label} declares duplicate sortable aliases: {sorted(collisions)}.")
    sortable = tuple(dict.fromkeys((*sortable, *model_aliases)))
    sortable_aliases = {**model_aliases, **(sortable_aliases or {})}
    active_groupable = relation_group_by_fields(node, model, tuple(groupable))
    for axis, fields in (
        ("filterable", filterable),
        ("sortable", sortable),
        ("groupable", active_groupable),
        ("aggregatable", aggregatable),
    ):
        assert_no_gated_read_fields(
            model,
            tuple(field for field in fields if field not in expressions),
            f"hasura_model_resource {axis} axis",
            "field-gated reads cannot be query axes",
            definition_for=declared_rebac_definition,
        )

    resource_name = name or model.__name__.lower()
    relation_paths = (
        *(field for field in filterable if field not in expressions),
        *sortable,
        *(alias.path if isinstance(alias, SortAlias) else alias for alias in (sortable_aliases or {}).values()),
    )
    for path in sorted(container_scopes):
        field = require_field_for_path(model, path)
        if "__" not in path or field.is_relation or path in {*sortable, *active_groupable, *aggregatable}:
            raise ImproperlyConfigured(
                f"{model._meta.label}.{path}: container scope keys must be filter-only related scalars."
            )
    # Scope membership is intentionally testable without reading the container.
    # It never changes the actor scope of the root rows or their projections.
    relation_paths = tuple(path for path in relation_paths if path not in container_scopes)
    read_source = get_queryset or _model_queryset(model)
    source_aggregate = get_aggregate_queryset or _aggregate_queryset(read_source)

    def source_read_queryset(info: strawberry.Info) -> models.QuerySet[Any]:
        return _relation_scalar_queryset(read_source(info), relation_paths)

    if unknown := expressions.keys() - set(filterable):
        raise ImproperlyConfigured(f"Filter expressions must be declared filterable: {sorted(unknown)}")

    def prepare_queryset(queryset: models.QuerySet[Any]) -> models.QuerySet[Any]:
        queryset = _relation_scalar_queryset(queryset, relation_paths)
        if issubclass(node, RecordReferenceNode) or record_ref_requires_read:
            queryset = with_record_reference_access(queryset, select=False)
        return with_filter_aliases(queryset)

    def prepare_filter_aliases(queryset: models.QuerySet[Any], predicate: models.Q) -> models.QuerySet[Any]:
        """Build only expressions referenced by the native, resolved predicate."""
        selected = predicate.referenced_base_fields
        aliases: dict[str, BaseExpression] = {}
        for name, expression in expressions.items():
            if name not in selected or name in model_filter_aliases:
                continue
            if callable(expression):
                expression = expression(queryset)
            if record_ref_requires_read and name in (record_ref_filters or ()):
                expression = models.Case(
                    models.When(_angee_record_readable=True, then=expression),
                    default=models.Value(None),
                    output_field=expression.output_field,
                )
            aliases[name] = expression
        return queryset.alias(**aliases) if aliases else queryset

    def prepare_filters(queryset: models.QuerySet[Any], predicate: models.Q) -> models.QuerySet[Any]:
        """Hide trash by default; explicit trash facets require each row's delete permission."""

        if issubclass(model, TrashMixin):
            if TRASH_FLAG_FIELD not in predicate.referenced_base_fields:
                queryset = cast(TrashQuerySet, queryset).untrashed()
            else:
                queryset = queryset.filter(
                    models.Q(**{TRASH_FLAG_FIELD: False}) | models.Q(permission_expression(queryset, "delete")),
                )
        return prepare_filter_aliases(queryset, predicate)

    def read_queryset(info: strawberry.Info) -> models.QuerySet[Any]:
        return prepare_queryset(read_source(info))

    def aggregate_source(info: strawberry.Info) -> models.QuerySet[Any]:
        return prepare_queryset(source_aggregate(info))

    model_filters = tuple(field for field in filterable if field not in expressions)
    # Native Hasura aliases cannot shadow a model field (or contain path
    # separators). Keep the public relation name on the Strawberry input while
    # its Python name orders the same redacted key used by relation filters.
    relation_sort_aliases = {path: _relation_axis_alias(path) for path in _relation_axis_fields(model, sortable)}
    sortable_aliases = {**{alias: alias for alias in relation_sort_aliases.values()}, **sortable_aliases}
    if id_decode is None and id_column == "pk":
        id_decode = public_pk_decoder(model)
    active_write_backend = write_backend or AngeeHasuraWriteBackend(model, lines=lines)
    if isinstance(active_write_backend, AngeeHasuraWriteBackend):
        field_id_decode = {
            **{name: public_pk_decoder(related) for name, related in active_write_backend.public_id_fields.items()},
            **(field_id_decode or {}),
        }
    resource_write_backend = active_write_backend
    insert_arguments = None
    write_adapter = resolve_hook("ANGEE_GRAPHQL_WRITE_BACKEND_ADAPTER") if insert else None
    if write_adapter is not None:
        resource_write_backend, insert_arguments = write_adapter(model, active_write_backend)
    if update:
        updatable = _with_create_only_selectors(model, updatable if updatable is not None else writable)
    declared_writable = [seq for seq in (writable, insertable, updatable) if seq is not None]
    _check_writable_relations_decoded(
        model,
        writable=[name for seq in declared_writable for name in seq] if declared_writable else None,
        id_column=id_column,
        declared=field_id_decode or {},
        surface=f"resource {resource_name!r}",
    )
    if lines is not None:
        if not issubclass(model, AngeeModel):
            raise ImproperlyConfigured(f"{model._meta.label} must be an AngeeModel to own editable lines.")
        # The parent's own rule: a declared line column replace_lines cannot write fails here.
        line_relation = model.line_relation(lines.field, lines.writable or ())
        _check_writable_relations_decoded(
            lines.model,
            writable=lines.writable,
            id_column=PUBLIC_ID_FIELD_NAME,
            declared=lines.public_id_fields,
            exclude=(line_relation.field.name,),
            surface=f"resource {resource_name!r} lines",
        )
    # A filterable relation column is filtered by the related row's public id;
    # auto-derive its filter decoder so a bare read resource (no write surface,
    # no hand-declared field_id_decode) filters relations by sqid too. The
    # writable-relation guard above still runs on the caller's declaration, so
    # this never widens what a write may target.
    field_id_decode = _relation_filter_decoders(
        model,
        filterable=filterable,
        declared=field_id_decode,
    )
    relation_filter_aliases = {path: _relation_axis_alias(path) for path in _relation_axis_fields(model, filterable)}
    field_id_decode = {
        **(field_id_decode or {}),
        **{
            alias: field_id_decode[path]
            for path, alias in relation_filter_aliases.items()
            if field_id_decode is not None and path in field_id_decode
        },
    }
    if collisions := field_id_decode.keys() & expression_decoders.keys():
        raise ImproperlyConfigured(f"{model._meta.label} declares duplicate filter decoders: {sorted(collisions)}.")
    field_decoders = {**field_id_decode, **expression_decoders}
    active_json_paths = dict(json_paths or {})
    filter_lookups = resource_filter_lookups(model, model_filters)
    group_fields: dict[str, GroupField] | None = None
    if active_groupable:
        group_axes = {
            axis.field: axis
            for axis in hasura_query_axes(model, active_groupable, tuple(filterable), json_paths=active_json_paths)
        }

        def group_rows(batch: GroupFieldBatch, limit: int) -> list[list[Any]]:
            """Each group's first page through the list root's own read, filter and ordering.

            Rows carry one group axis (a relation with its riding label is one): drills
            over two axes select their buckets' cross product, and only a per-row bucket
            membership, which the grouping owner does not expose yet, reads exactly the
            page's buckets. Such a request is refused before any rows statement.
            """
            drills = _group_bucket_drills(model, group_axes, batch.group_by)
            if len(drills) > 1:
                raise BadRequest("Group rows carry one group axis; group by one field to page its rows.")
            predicate = where_to_q(
                batch.where,
                id_column=id_column,
                id_decode=id_decode,
                field_decoders=field_decoders,
                lookups=filter_lookups,
            )
            queryset = filter_queryset(read_queryset(batch.info), predicate, prepare_queryset=prepare_filters)
            order_by = batch.arguments.get("order_by")
            queryset = prepare_sort_aliases(
                queryset,
                order_by,
                info=batch.info,
                id_column=id_column,
                sortable_aliases=sortable_aliases,
            )
            queryset = apply_ordering(queryset, order_by, id_column=id_column, sortable_aliases=sortable_aliases)
            partition = _group_partition(model, drills, [group.key for group in batch.groups])
            # A drill through a declared filter expression reads that expression's alias.
            queryset = prepare_filter_aliases(queryset, partition.predicate)
            # A relation's bucket keeps an unreadable identity. A related scalar compares its guarded value,
            # also one the resource does not filter by, which the read itself never guards.
            for drill in drills:
                queryset = _relation_scalar_queryset(queryset, (drill.field,), render=drill.kind == "identity")
            return _first_rows_per_group(
                queryset,
                partition,
                groups=len(batch.groups),
                info=batch.info,
                limit=limit,
            )

        group_fields = {"rows": group_rows_field(node, group_rows)}
    resource = build_hasura_resource(
        node,
        model=model,
        name=name,
        filterable=list(model_filters),
        sortable=[relation_sort_aliases.get(path, path) for path in sortable],
        sortable_aliases=sortable_aliases,
        aggregatable=list(aggregatable),
        groupable=list(active_groupable) or None,
        json_paths=active_json_paths,
        group_key_encoders=_relation_group_key_encoders(model, active_groupable),
        get_group_by_expressions=partial(
            _group_by_expression_provider,
            labels=frozenset(relation_label_axes(model, active_groupable).values()),
        ),
        group_fields=group_fields,
        filter_lookups=filter_lookups,
        writable=list(writable) if writable is not None else None,
        insertable=list(insertable) if insertable is not None else None,
        updatable=list(updatable) if updatable is not None else None,
        nested=_nested_inserts(lines) if lines is not None else None,
        insert=insert,
        update=update,
        delete=delete,
        insert_arguments=insert_arguments,
        update_arguments={"expected_revision": int | None}
        if update and issubclass(model, OptimisticLockMixin)
        else None,
        field_id_decode=field_decoders,
        get_queryset=read_queryset,
        get_aggregate_queryset=aggregate_source,
        prepare_filter_queryset=prepare_filters,
        write_backend=resource_write_backend,
        id_decode=id_decode,
        id_column=id_column,
    )
    if update and create_only_selectors(model):
        resource = _attach_repair_choices(
            resource, model=model, write_backend=active_write_backend,
            write_permission_classes=tuple(write_permission_classes),
        )
    if lifecycle_fields:
        resource.types.append(
            strawberry_django.type(model, name=node_definition.name, extend=True, fields=lifecycle_fields)(
                type(f"{node_definition.name}ResourceLifecycle", (), {}),
            )
        )
    if contributed_filters:
        resource.types.append(
            _resource_filter_projection(
                node,
                model,
                tuple(contributed_filters.items()),
                source_read_queryset,
            )
        )
    if relation_sort_aliases:
        assert resource.order_by_type is not None
        wire_names = {alias: path for path, alias in relation_sort_aliases.items()}
        for graphql_field in get_object_definition(resource.order_by_type, strict=True).fields:
            if graphql_field.python_name in wire_names:
                graphql_field.graphql_name = wire_names[graphql_field.python_name]
    adapter = None
    donor = None
    non_null_filter_fields: tuple[str, ...] = ()
    if expressions:
        assert resource.filter_type is not None
        filter_name = get_object_definition(resource.filter_type, strict=True).name
        # Only the expressions' output fields are read; a gated field needs a scope to build one.
        empty = _composition_queryset(model).none()
        output_fields = {
            key: (expression(empty) if callable(expression) else expression).output_field
            for key, expression in expressions.items()
        }
        # Aliases and record references redact to NULL, so only declared expressions can be non-null.
        non_null_filter_fields = tuple(
            key for key in (*(filter_expressions or {}), *declared_expressions) if not output_fields[key].null
        )
        donor = type(
            f"{filter_name}Expressions",
            (),
            {
                "__annotations__": {
                    key: comparison_for_python_type(
                        field_type_map[type(output_field)],
                        public_id=key in (field_id_decode or {}),
                    )
                    | None
                    for key, output_field in output_fields.items()
                },
                **{key: strawberry.field(name=key, default=strawberry.UNSET) for key in expressions},
            },
        )
        donor = strawberry.input(donor, name=filter_name, extend=True)
        resource.types.append(donor)
    if filter_predicates:
        if unknown := filter_predicates.keys() - set(model_filters):
            raise ImproperlyConfigured(f"Filter predicates must name declared model filters: {sorted(unknown)}.")
    if expressions or filter_predicates:
        assert resource.filter_type is not None
        adapter = _FilterInputExtension(resource.filter_type, donor, {}, predicates=filter_predicates, model=model)
        for graphql_field in get_object_definition(resource.query, strict=True).fields:
            if any(argument.python_name == "where" for argument in graphql_field.arguments):
                graphql_field.extensions.insert(0, adapter)
    relation_filter = None
    if any(isinstance(decoder, _RelationIDDecoder) for decoder in (field_id_decode or {}).values()):
        assert resource.filter_type is not None
        filter_type = adapter.combined if adapter is not None else resource.filter_type
        relation_filter = _RelationFilterExtension(field_id_decode, read_source, filter_type, relation_filter_aliases)
        for graphql_field in get_object_definition(resource.query, strict=True).fields:
            if any(argument.python_name == "where" for argument in graphql_field.arguments):
                graphql_field.extensions.append(
                    relation_filter
                    if graphql_field.graphql_name == resource.list_root
                    else _RelationFilterExtension(
                        field_id_decode,
                        source_aggregate,
                        filter_type,
                        relation_filter_aliases,
                    )
                )
    if lines is not None:
        resource = _attach_lines_save(resource, node=node, lines=lines, write_backend=active_write_backend)
    if delete:
        resource = _attach_delete_preview(
            resource,
            node=node,
            model=model,
            write_backend=active_write_backend,
            model_label=model_label,
            public_id_field=public_id_field,
        )
    result_roots = {resource.insert_one_root, resource.update_by_pk_root}
    if lines is not None:
        result_roots.add(f"{resource.name}_save")
    for graphql_field in get_object_definition(resource.mutation, strict=True).fields:
        if graphql_field.python_name in result_roots:
            if write_permission_classes:
                graphql_field.extensions.insert(0, PermissionExtension(
                    permissions=[permission() for permission in write_permission_classes],
                ))
            graphql_field.extensions.append(_MutationResultExtension(read_queryset))

    def compile_filter(where: Any) -> Callable[[Any], Any]:
        """Share this resource's native filter wiring with non-request consumers."""
        if adapter is not None:
            where = adapter.map_arguments({"where": where})["where"]
        predicate = where_to_q(
            where,
            id_column=id_column,
            id_decode=id_decode,
            # Validate operators now; related identities require the executing
            # queryset's actor and are resolved afresh when the filter is used.
            field_decoders={
                name: decoder
                for name, decoder in field_decoders.items()
                if not isinstance(decoder, _RelationIDDecoder)
            },
            lookups=filter_lookups,
        )

        def apply(queryset: models.QuerySet[Any]) -> models.QuerySet[Any]:
            active = predicate
            if relation_filter is not None:
                active = where_to_q(
                    relation_filter.prepare_queryset(queryset, where),
                    id_column=id_column,
                    id_decode=id_decode,
                    field_decoders=field_decoders,
                    lookups=filter_lookups,
                )
            return filter_queryset(prepare_queryset(queryset), active, prepare_queryset=prepare_filters)

        return apply

    return attach_hasura_resource_metadata(
        resource,
        node=node,
        model=model,
        filterable=tuple(filterable),
        sortable=tuple(sortable),
        aggregatable=tuple(aggregatable),
        groupable=active_groupable,
        json_paths=active_json_paths,
        filter_operators=tuple(filter_lookups),
        non_null_filter_fields=non_null_filter_fields,
        lines=lines,
        model_label=model_label,
        public_id_field=public_id_field,
        subject_field=subject_field,
        row_model=row_model,
        subtitle=subtitle,
        record_representation=record_representation,
        record_search_fields=(tuple(record_search_fields) if record_search_fields is not None else None),
        context_fields=(tuple(context_fields) if context_fields is not None else None),
        summary_fields=(tuple(summary_fields) if summary_fields is not None else None),
        compile_filter=compile_filter,
    )


def _is_writable_relation(field: Any) -> bool:
    """Return whether a writable column is a forward relation (FK / one-to-one / M2M)."""

    if not isinstance(field, models.Field):
        return False  # a reverse accessor is never a client-settable column
    if not (is_to_one_relation(field) or field.many_to_many):
        return False
    return bool(field.many_to_many or field.editable)


def _check_writable_relations_decoded(
    model: type[models.Model],
    *,
    writable: Sequence[str] | None,
    id_column: str,
    declared: Iterable[str],
    exclude: Iterable[str] = (),
    surface: str,
) -> None:
    """Reject an *explicitly* writable relation column that declares no public-id decode.

    A relation column (FK / M2M) written raw bypasses the actor-scoped public-id
    decode (``_write_public_instance`` → ``write_queryset``), so a caller could set
    the relation to a target it cannot read — an escalation the §3.4 child-lines
    elevation would then persist under the parent's authority. Every relation a
    surface declares writable must name a decode (the parent's ``field_id_decode`` /
    write-backend public-id fields, a child's ``public_id_fields``) so the write
    resolves the target through the visible write owner. Fails the build, not the
    first write.

    ``writable is None`` means the surface exposes the framework's default editable
    set (server-managed audit relations like ``created_by`` included); that default
    is the framework's convention, not a per-surface declaration, so it is left to
    its owner rather than swept in here — only a *declared* writable column is
    guarded.
    """

    if writable is None:
        return
    known = set(declared)
    skip = {id_column, *exclude}
    for name in writable:
        if name in skip:
            continue
        try:
            field = model._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        if _is_writable_relation(field) and name not in known:
            raise ImproperlyConfigured(
                f"{surface} exposes writable relation column {name!r} on {model._meta.label} "
                "without a public-id decode; declare it (field_id_decode / public_id_fields) so the "
                "write resolves the target through the actor-scoped write owner."
            )


def _nested_inserts(lines: HasuraLines) -> list[NestedInsert]:
    """Return the upstream nested-insert declaration for a lines relation.

    ``public_id_columns`` names the child relation columns exposed as public ids
    (typed ``ID`` in the generated child input); the backend decodes them to
    native values before the parent writes its lines
    (:meth:`~angee.base.models.base.AngeeModel.replace_lines`), exactly like the
    parent write path. ``id_column`` is Angee's public-id column
    so the child's own sqid is excluded from the writable set, mirroring the
    parent resource's ``id_column``.
    """

    return [
        NestedInsert(
            relation=lines.field,
            model=lines.model,
            insertable=lines.writable,
            public_id_columns=lines.public_id_fields or None,
            id_column=PUBLIC_ID_FIELD_NAME,
        )
    ]


def _attach_repair_choices(
    resource: HasuraResource,
    *,
    model: type[models.Model],
    write_backend: WriteBackend,
    write_permission_classes: tuple[type[BasePermission], ...],
) -> HasuraResource:
    """Generate ``<res>_repair_choices(id, field)``, the resource's repair read, beside its update.

    What choosing each implementation of one of the model's create-only selectors sets on the record
    ``id`` (the config each carries over), gated as :func:`angee.graphql.impl.repair_impl_choices` says:
    the create flow's admission, this resource's ``write_permission_classes``, then its write backend's
    ``authorize_update``. It rides the resource's query type, so a schema exposes it where it takes the
    resource; composition refuses one that would expose it without the update root.
    """

    authorize_update = getattr(write_backend, "authorize_update", None)
    if not callable(authorize_update):
        raise ImproperlyConfigured(
            f"{model._meta.label} has a create-only selector and an update root, so its resource generates "
            f"a repair read: {type(write_backend).__name__} must implement authorize_update(info, pk)."
        )
    root = f"{resource.name}_repair_choices"

    def resolve_repair_choices(self: Any, info: strawberry.Info, id: PublicID, field: str) -> list[ImplChoice]:
        return repair_impl_choices(
            info, model, field, str(id),
            write_permission_classes=write_permission_classes, authorize_update=authorize_update,
        )

    holder = strawberry.type(
        type(
            f"{resource.name}__repair_choices_query",
            (),
            {root: strawberry.field(resolver=resolve_repair_choices, name=root, description=(
                "What choosing each implementation of this resource's create-only selector `field` sets on the "
                "record `id` (a repair): the config each carries over. Read by an actor the create flow's "
                "choices read admits who may update that record."
            ))},
        )
    )
    name = get_object_definition(resource.query, strict=True).name
    query = strawberry.type(type(f"{resource.name}__query", (resource.query, holder), {}), name=name)
    return dataclasses.replace(resource, query=query)


def _attach_delete_preview(
    resource: HasuraResource,
    *,
    node: type,
    model: type[models.Model],
    write_backend: WriteBackend,
    model_label: str | None,
    public_id_field: str,
) -> HasuraResource:
    """Attach the preview root to the backend that owns this resource's delete."""

    # This is the Angee extension of the native WriteBackend contract. Validate
    # the effective methods through the MRO, including inherited custom deletes.
    fix = (
        f"{model._meta.label} declares delete=True with {type(write_backend).__name__}; "
        "implement delete_preview(info, pk, *, confirm) on the write backend and "
        "make delete compose it, or declare delete=False."
    )
    if not callable(getattr(write_backend, "delete_preview", None)):
        raise ImproperlyConfigured(fix)
    for backend_class in type(write_backend).__mro__:
        if "delete_preview" in vars(backend_class):
            break
        if "delete" in vars(backend_class):
            raise ImproperlyConfigured(f"{fix} Its delete override has no matching delete_preview.")

    delete_preview = cast(_DeletePreviewBackend, write_backend).delete_preview
    delete_root = f"{resource.name}_delete"

    def resolve_delete(self: Any, info: strawberry.Info, id: PublicID, confirm: bool | None = False) -> DeletePreview:
        return delete_preview(info, str(id), confirm=confirm is True)

    holder = strawberry.type(
        type(
            f"{resource.name}__delete_preview_mutation",
            (),
            {delete_root: strawberry.mutation(resolver=resolve_delete, name=delete_root)},
        )
    )
    mutation = strawberry.type(type(f"{resource.name}__mutation", (resource.mutation, holder), {}))
    attach_delete_preview_metadata(
        mutation,
        model=model,
        node=node,
        field=delete_root,
        model_label=model_label,
        public_id_field=public_id_field,
    )
    return dataclasses.replace(resource, mutation=mutation)


def _attach_lines_save(
    resource: HasuraResource,
    *,
    node: type,
    lines: HasuraLines,
    write_backend: Any,
) -> HasuraResource:
    """Merge the authored ``<res>_save`` mutation into a built resource.

    The nested-insert shape rides the upstream builder; the diff-apply ``_save``
    operation is Angee dialect glue registered here, beside the CRUD roots — the
    frontend drives it to persist an edited document (parent patch + line diff)
    in one REBAC-checked transaction. The line argument reuses the upstream child
    input (an optional public ``id`` per row keys the diff).
    """

    res = resource.name or node.__name__.lower()
    line_input = resource.nested_input_types.get(lines.field)
    if line_input is None:
        raise ImproperlyConfigured(f"{res} declares lines but built no nested line input.")
    if not isinstance(write_backend, AngeeHasuraWriteBackend):
        raise ImproperlyConfigured(
            f"{res} declares lines but its write_backend {type(write_backend).__name__} is not "
            "lines-aware (it must extend AngeeHasuraWriteBackend)."
        )
    patch_type = resource.set_input_type
    if patch_type is None:
        raise ImproperlyConfigured(
            f"{res} declares lines but exposes no parent set-input (update=False); a document "
            "save patches the parent, so lines require the update surface."
        )
    save_root = f"{res}_save"

    revisioned = issubclass(django_model(node), OptimisticLockMixin)

    def save(info: strawberry.Info, pk: PublicID, patch: Any, lines: Any, **kwargs: Any) -> Any:
        patch_data = input_to_dict(patch) if patch is not None else {}
        rows = None if lines is None else [input_to_dict(row) for row in lines]
        return write_backend.save(info, str(pk), patch_data, rows, **kwargs)

    def resolve_save(self: Any, info: strawberry.Info, pk: PublicID, patch: Any = None, lines: Any = None) -> Any:
        return save(info, pk, patch, lines)

    def resolve_revisioned_save(
        self: Any,
        info: strawberry.Info,
        pk: PublicID,
        patch: Any = None,
        lines: Any = None,
        expected_revision: int | None = None,
    ) -> Any:
        return save(info, pk, patch, lines, expected_revision=expected_revision)

    resolver = resolve_revisioned_save if revisioned else resolve_save
    resolver.__annotations__.update(
        {
            "self": Any,
            "info": strawberry.Info,
            "pk": PublicID,
            "patch": patch_type | None,
            "lines": _types.GenericAlias(list, (line_input,)) | None,
            "return": node,
        }
    )
    if revisioned:
        resolver.__annotations__["expected_revision"] = int | None

    save_holder = strawberry.type(
        type(
            f"{res}__save_mutation",
            (),
            {save_root: strawberry.mutation(resolver=resolver, name=save_root)},
        )
    )
    combined_mutation = strawberry.type(type(f"{res}__mutation", (resource.mutation, save_holder), {}))
    return dataclasses.replace(resource, mutation=combined_mutation)


def attach_hasura_resource_metadata(
    resource: HasuraResource,
    *,
    node: type,
    model: type[models.Model],
    filterable: tuple[str, ...],
    sortable: tuple[str, ...],
    aggregatable: tuple[str, ...],
    groupable: tuple[str, ...] = (),
    json_paths: Mapping[str, str] | None = None,
    filter_operators: tuple[str, ...] = (),
    non_null_filter_fields: tuple[str, ...] = (),
    lines: HasuraLines | None = None,
    model_label: str | None = None,
    public_id_field: str = PUBLIC_ID_FIELD_NAME,
    subject_field: str | None = None,
    row_model: str = "server",
    subtitle: DataResourceSubtitleMetadata | None = None,
    record_representation: str | None = None,
    record_search_fields: tuple[str, ...] | None = None,
    context_fields: tuple[str, ...] | None = None,
    summary_fields: tuple[str, ...] | None = None,
    compile_filter: Callable[[Any], Callable[[Any], Any]] | None = None,
) -> HasuraResource:
    """Attach the native bundle and Angee-only policy for final projection."""

    active_json_paths = dict(json_paths or {})
    if resource.detail_root is None:
        raise ImproperlyConfigured(f"{model._meta.label} Hasura resource did not expose a detail root.")
    contribution = DataResourceContribution(
        model=model,
        model_label=model_label or model._meta.label,
        native_resource=resource,
        compile_filter=compile_filter,
        roots=DataResourceRoots(
            save_name=(
                resource_wire_field_name(resource.mutation, f"{resource.name}_save") if lines is not None else None
            )
        ),
        policy=DataResourcePolicy(
            filter_fields=filterable,
            filter_operators=filter_operators,
            non_null_filter_fields=non_null_filter_fields,
            order_fields=sortable,
            aggregate_fields=aggregatable,
            group_by_fields=groupable,
            query_axes=hasura_query_axes(model, groupable, filterable, json_paths=active_json_paths),
            aggregate_measures=_hasura_aggregate_measures(model, aggregatable),
            default_measures=(DataAggregateMeasureMetadata(op="count"),),
            public_id_field=public_id_field,
            subject_field=subject_field,
            row_model=row_model,
            subtitle=subtitle,
            record_representation=record_representation,
            record_search_fields=record_search_fields,
            context_fields=context_fields,
            summary_fields=summary_fields,
            lines_declaration=lines,
            save_argument_names=("expected_revision",) if lines is not None else (),
        ),
    )
    attach_data_resource_contribution(resource.query, contribution)
    attach_data_resource_contribution(resource.mutation, contribution)
    return resource


def line_metadata(
    lines: HasuraLines,
    resource: HasuraResource,
    schema: Any,
) -> DataLinesMetadata:
    """Return the frontend editable-lines contract for a document resource."""

    line_input = resource.nested_input_types.get(lines.field)
    input_name = resource_type_name(line_input)
    child_fields = final_input_wire_fields(
        schema,
        input_name,
        accepted=(
            *resource_wire_field_names(line_input, exclude=("id",)),
            *final_input_extension_fields(schema, line_input),
        ),
    )
    unknown_defaults = set(lines.defaults) - set(child_fields)
    if unknown_defaults:
        names = ", ".join(sorted(unknown_defaults))
        raise ImproperlyConfigured(
            f"editable lines {lines.model._meta.label}.{lines.field} declare defaults for non-writable fields: {names}."
        )
    return DataLinesMetadata(
        field=lines.field,
        model_label=lines.model._meta.label,
        input_type=input_name,
        fields=_line_child_fields(lines, child_fields, schema, input_name),
        position_field=lines.position_field if _has_model_field(lines.model, lines.position_field) else None,
        defaults=dict(lines.defaults),
        lock_field=_line_lock_field(lines, schema),
    )


def _line_lock_field(lines: HasuraLines, schema: Any) -> str | None:
    """Return the child node's ``locked_fields`` wire name when the child locks rows."""

    if not issubclass(lines.model, RowLockMixin):
        return None
    wire_name = resource_wire_field_name(lines.node, "locked_fields")
    node_name = resource_type_name(lines.node)
    node_type = schema.get_type(node_name) if node_name is not None else None
    # graphql-core exposes fields only on object, interface, and input-object types.
    if wire_name is None or node_type is None or wire_name not in getattr(node_type, "fields", {}):
        raise ImproperlyConfigured(
            f"editable lines {lines.model._meta.label}.{lines.field} lock rows; their node must project locked_fields."
        )
    return wire_name


def _line_child_fields(
    lines: HasuraLines,
    child_fields: tuple[str, ...],
    schema: Any,
    input_name: str | None,
) -> tuple[DataResourceFieldMetadata, ...]:
    """Return per-column metadata for a document's editable child fields.

    The child **node** surface owns each field's projected shape — an enum's
    values, a relation/list target — so the line cells read it there through the
    final composed node and input types instead of re-deriving enum members and
    item shapes from the model. An M2M child is a ``kind="list"`` relation whose
    target the frontend renders as a multi-select and persists as public ids; an
    enum child carries its final wire values. Accepted input-only fields retain
    Django relation and widget semantics with ``readable=False``.
    """

    required = final_required_input_wire_fields(
        schema,
        input_name,
        accepted=child_fields,
    )
    readable: tuple[DataResourceFieldMetadata, ...] = ()
    node_name = resource_type_name(lines.node)
    if node_name is not None and schema.get_type(node_name) is not None:
        readable = final_resource_fields(
            schema,
            node_name,
            lines.model,
            aggregate_fields=(),
            create_fields=child_fields,
            update_fields=child_fields,
            required_create_fields=required,
        )
    input_only = final_input_only_resource_fields(
        schema,
        create_input_name=input_name,
        update_input_name=input_name,
        model=lines.model,
        aggregate_fields=(),
        create_fields=child_fields,
        update_fields=child_fields,
        required_create_fields=required,
        readable_fields=readable,
    )
    wanted = set(child_fields)
    return tuple(
        field for field in (*readable, *input_only) if field.name in wanted or field.model_field_name in wanted
    )


def _has_model_field(model: type[models.Model], name: str) -> bool:
    """Return whether ``model`` declares a field named ``name``."""

    try:
        model._meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return True


def hasura_query_axes(
    model: type[models.Model],
    groupable: tuple[str, ...],
    filterable: tuple[str, ...],
    *,
    json_paths: Mapping[str, str] | None = None,
) -> tuple[DataQueryAxis, ...]:
    """Return typed-key group metadata using the aggregate builder's public contract.

    ``model`` is the Django model the aggregate builder groups: a resource's
    own model, or a run-query resource's upstream ``HasuraResource.row_model``.
    """

    active_json_paths = dict(json_paths or {})
    return tuple(_hasura_query_axis(model, path, filterable, json_paths=active_json_paths) for path in groupable)


def _hasura_query_axis(
    model: type[models.Model],
    path: str,
    filterable: tuple[str, ...],
    *,
    json_paths: Mapping[str, str] | None = None,
) -> DataQueryAxis:
    declared_json_type = (json_paths or {}).get(path)
    if declared_json_type is not None:
        key = group_by_alias(path, None)
        filter_metadata = _hasura_json_group_bucket_filter(model, path, key, filterable=filterable)
        return DataQueryAxis(
            field=path,
            server=DataQueryServerAxis(input=group_by_enum_member(path), key=key),
            kind="json",
            drill=filter_metadata,
            extractions=_hasura_group_extractions(
                path,
                declared_json_type=declared_json_type,
            ),
        )
    field = _require_group_field(model, path)
    key = group_by_alias(path, None, field)
    is_relation = is_to_one_relation(field)
    filter_metadata = _hasura_group_bucket_filter(
        field,
        path,
        key,
        filterable=filterable,
        is_relation=is_relation,
    )
    return DataQueryAxis(
        field=path,
        server=DataQueryServerAxis(input=group_by_enum_member(path), key=key),
        kind="relation"
        if is_relation
        else "date"
        if isinstance(field, (models.DateField, models.DateTimeField))
        else "column",
        drill=filter_metadata,
        extractions=_hasura_group_extractions(
            path,
            field=field,
            bucket_filter=filter_metadata,
        ),
    )


def _hasura_group_extractions(
    path: str,
    *,
    field: models.Field[Any, Any] | ForeignObjectRel | None = None,
    declared_json_type: str | None = None,
    bucket_filter: DataQueryDrill | None = None,
) -> tuple[DataQueryExtraction, ...]:
    if not (isinstance(field, (models.DateField, models.DateTimeField)) or declared_json_type in {"date", "datetime"}):
        return ()
    extractions: list[DataQueryExtraction] = []
    for granularity in (*TimeGranularity, *NumberGranularity):
        extraction_key = group_by_alias(path, granularity, field)
        range_key = group_by_range_alias(path, granularity) if isinstance(granularity, TimeGranularity) else None
        extractions.append(
            DataQueryExtraction(
                name=granularity.value,
                input=granularity.name,
                key=extraction_key,
                range_key=range_key,
                drill=(
                    _hasura_group_range_filter(
                        bucket_filter,
                        value_key=extraction_key,
                        range_key=range_key,
                    )
                    if range_key is not None
                    else None
                ),
            )
        )
    return tuple(extractions)


def _hasura_group_bucket_filter(
    field: models.Field[Any, Any] | ForeignObjectRel,
    path: str,
    key: str,
    *,
    filterable: tuple[str, ...],
    is_relation: bool,
) -> DataQueryDrill:
    """Return the drill-down filter a group dimension requires.

    The drill names the filter field it needs whether or not the resource declares
    it; the query projection fails the build when that filter is not executable.
    """

    filter_field = _group_filter_field(path, filterable)
    if is_relation:
        return DataQueryDrill(
            kind="identity",
            field=filter_field,
            value_key=key,
        )
    if isinstance(field, models.JSONField):
        return DataQueryDrill(
            kind="value",
            field=filter_field,
            value_key=key,
            value_transform="json",
        )
    return DataQueryDrill(
        kind="value",
        field=filter_field,
        value_key=key,
    )


def _hasura_json_group_bucket_filter(
    model: type[models.Model],
    path: str,
    key: str,
    *,
    filterable: tuple[str, ...] = (),
) -> DataQueryDrill | None:
    """Return the drill-down filter for an allowlisted JSON path.

    A resource that declares the path's exact filter under the path's name with
    underscores (``metadata_mailbox`` for ``metadata.mailbox``) drills through it,
    so the JSON document itself need not be filterable; otherwise the bucket
    drills by containment on the JSON field.
    """

    if (declared := path.replace(".", "_")) in filterable:
        return DataQueryDrill(kind="value", field=declared, value_key=key)
    root, *json_path = path.split(".")
    if not root or not json_path:
        return None
    try:
        field = model._meta.get_field(root)
    except FieldDoesNotExist:
        return None
    if not isinstance(field, models.JSONField):
        return None
    return DataQueryDrill(
        kind="json",
        field=root,
        value_key=key,
        json_path=".".join(json_path),
        null_mode="value",
    )


def _hasura_group_range_filter(
    bucket_filter: DataQueryDrill | None,
    *,
    value_key: str,
    range_key: str,
) -> DataQueryDrill | None:
    if bucket_filter is None:
        return None
    return DataQueryDrill(
        kind="range",
        field=bucket_filter.field,
        value_key=value_key,
        range_key=range_key,
        null_mode=bucket_filter.null_mode,
    )


def _group_filter_field(path: str, filterable: tuple[str, ...]) -> str:
    """Return the bool-exp field that filters one group path: as declared, else its normalized name."""

    return path if path in filterable else path.replace(".", "__")


def _hasura_aggregate_measures(
    model: type[models.Model],
    aggregatable: tuple[str, ...],
) -> tuple[DataAggregateMeasureMetadata, ...]:
    measures: list[DataAggregateMeasureMetadata] = []
    for path in aggregatable:
        field = _require_group_field(model, path)
        if isinstance(field, models.Field) and field.primary_key:
            continue
        for op in _measure_ops_for_field(field):
            measures.append(DataAggregateMeasureMetadata(op=op, field=path, input=path))
    return tuple(measures)


def _require_group_field(
    model: type[models.Model],
    path: str,
) -> models.Field[Any, Any] | ForeignObjectRel:
    """Resolve a groupable to-one Django field path for metadata emission."""

    try:
        return require_field_for_path(model, path)
    except FieldPathError:
        raise ImproperlyConfigured(
            f"hasura_model_resource({model._meta.label}) declares unknown groupable field path {path!r}."
        ) from None


#: The aggregate ops Angee advertises on the data surface, in metadata order
#: (``aggregate_measures`` JSON is order-sensitive for ``schema --check``). This
#: is Angee's curated subset; the op *vocabulary* per Django field type is owned
#: upstream by ``default_operators_for`` — intersecting the two keeps the
#: vocabulary from drifting while keeping the advertised subset an Angee decision.
_ANGEE_CURATED_OPS: tuple[str, ...] = ("sum", "avg", "min", "max")


def _measure_ops_for_field(field: models.Field[Any, Any] | ForeignObjectRel) -> tuple[str, ...]:
    """Return Angee's advertised aggregate ops for one measurable field.

    The valid-op vocabulary for the field's Django type is resolved upstream via
    ``default_operators_for`` and then clipped to :data:`_ANGEE_CURATED_OPS`,
    preserving curated order so emitted metadata stays byte-stable.
    """

    available = {op.value for op in default_operators_for(type(field).__name__)}
    return tuple(op for op in _ANGEE_CURATED_OPS if op in available)
