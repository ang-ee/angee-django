"""Model-owned generic record edges, accepted targets and deletion policy.

**Placement invariant.** Every polymorphic edge and every reverse
``GenericRelation`` onto one (``messaging.ThreadedModelMixin.chatter_threads``,
``projects.ProjectBindingsMixin.project_bindings``) must be declared on, and any
mixin owning it composed onto, the *same* topmost REBAC-typed MTI ancestor the
canonical write keys on. A reverse ``GenericRelation`` filters at its declaring
model's own content type, so composing the mixin on a child while its canonical
ancestor does not splits the write content type from the collect content type
and orphans edge rows on delete.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from itertools import batched
from types import MappingProxyType
from typing import Any, ClassVar, Protocol, Self, cast

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connections, models
from django.db.models import BooleanField, ExpressionWrapper
from django.db.models.deletion import ProtectedError
from django.utils.text import capfirst
from rebac import RebacQuerySet, system_context
from rebac.backends import backend
from rebac.field_backing import canonical_model
from rebac.relation_loading import relation_actor
from rebac.resources import model_for_resource_type, model_resource_type
from rebac.schema import Definition, FieldBinding, Schema
from rebac.schema.cache import schema_operation

from angee.base.models.identity import public_id_for, public_id_lookup
from angee.base.models.merge import MergeableMixin, MergeableQuerySet
from angee.base.models.merge_references import (
    MergePolicy,
    RecordRefMergeContract,
    generic_pointer_model,
    generic_pointer_target,
)


def effective_rebac_definition(model: type[models.Model]) -> Definition | None:
    """Read the synced policy including its stored overrides."""
    resource_type = model_resource_type(model)
    return backend().schema().get_definition(resource_type) if resource_type else None


@dataclass(frozen=True, slots=True)
class RecordRef:
    """Frozen public identity for a model row reached through a generic pointer."""

    model_label: str
    object_id: Any | None
    public_id: str
    resource_type: str

    @classmethod
    def from_instance(cls, instance: models.Model) -> Self:
        """Project an instance through this value's canonical model/primary-key constructor."""

        return cls.from_model(type(instance), instance.pk)

    @classmethod
    def from_model(cls, model: type[models.Model], object_id: Any) -> Self:
        """Build a public reference from an already resolved model and primary key."""

        return cls(
            model_label=model._meta.label,
            object_id=object_id,
            public_id=public_id_for(model, object_id),
            resource_type=model_resource_type(model) or "",
        )

    @staticmethod
    def format_label(
        model_label: str, record_id: str, *, readable_label: str | None = None,
    ) -> str:
        """Render a permitted label, or only type and id for an unreadable reference.

        The caller owns its read decision and supplies the model's public identity.
        """

        if readable_label is not None:
            return readable_label
        return f"{model_label} {record_id}"


def _reader_queryset(model: type[models.Model], actor: Any) -> RebacQuerySet:
    rows = model._default_manager.all()
    if not isinstance(rows, RebacQuerySet):
        raise ImproperlyConfigured(f"{model._meta.label} requires a RebacQuerySet default manager.")
    return (rows.with_actor(actor) if actor is not None else rows).with_action("read")


class _TargetTeardown(Protocol):
    def __call__(self, target: models.Model) -> None: ...


_HOLDS_TARGET = "_angee_holds_deleted_target"
"""The annotation marking a blocking edge's row live while its target is deleted."""


class _RecordTargets:
    """A generic pointer's readable targets, one read per referenced type, read as the hint reads.

    Django's generic prefetch reads a type it has no queryset for through the
    target's base manager. Here every type is read as the hint's queryset reads
    (``relation_read_queryset``), so a hidden, missing or stale-typed target
    answers ``None``. Pointer ids are coerced to the target's primary key type,
    so the read is a plain key lookup; an id the key cannot hold names no row.
    """

    def get_prefetch_querysets(
        self, instances: list[Any], querysets: list[models.QuerySet[Any]] | None = None,
    ) -> tuple[Any, ...]:
        if not querysets or len(querysets) != 1:
            raise ValueError("Use record_targets_prefetch with a reader and to_attr.")
        return (*self.related(instances, querysets[0]), True, "_record_targets", False)

    def related(
        self, instances: list[Any], queryset: models.QuerySet[Any],
    ) -> tuple[list[models.Model], Callable[[models.Model], object], Callable[[Any], object]]:
        keys = {id(instance): instance.record_ref for instance in instances}
        wanted: dict[str, set[Any]] = {}
        for reference in keys.values():
            if reference.model_label:
                wanted.setdefault(reference.model_label, set()).add(reference.object_id)
        targets: list[models.Model] = []
        sources: dict[int, tuple[str, str]] = {}
        for model_label in sorted(wanted):
            model = apps.get_model(model_label)
            pks = _target_pks(model, wanted[model_label])
            if not pks:
                continue
            rows = _reader_queryset(model, relation_actor(queryset)).using(instances[0]._state.db)
            for target in rows.filter(pk__in=pks):
                targets.append(target)
                sources[id(target)] = (model_label, str(target.pk))
        return (
            targets,
            lambda target: sources[id(target)],
            lambda instance: (keys[id(instance)].model_label, str(keys[id(instance)].object_id)),
        )


def _target_pks(model: type[models.Model], ids: set[Any]) -> set[Any]:
    """The pointer ids ``model``'s primary key can hold, in its own type."""

    pk = model._meta.pk
    assert pk is not None
    pks = set()
    for value in ids:
        try:
            pks.add(pk.to_python(value))
        except ValidationError:
            continue
    return pks


class RecordRefMixin(RecordRefMergeContract):
    """Project a row reference from the model's declared generic foreign key.

    Its collision declarations (``merge_identity``, ``merge_collapse``) are the
    pointing model's own, on :class:`~angee.base.models.merge_references.MergeContractMixin`.
    A model with multiple pointers names its record edge with ``record_ref_name``;
    otherwise its single generic foreign key is the edge.
    """

    record_ref_name: ClassVar[str | None] = None
    """The record edge when another generic pointer carries a different fact."""

    merge_policy: ClassVar[MergePolicy] = MergePolicy.BLOCK
    """What merging the referenced record does to this edge's rows; an edge that declares none blocks."""
    on_target_delete: ClassVar[Any] = models.PROTECT
    """What deleting the referenced record does to this edge's rows."""
    accepts_any_record_target: ClassVar[bool] = False
    """Whether this infrastructure edge may point at every canonical record type."""
    record_identity_read: ClassVar[bool] = False
    """Compile source-read gates on an open edge's pointer columns, retaining its row policy.

    Native REBAC field visibility batches delivery and guards raw projections.
    The composer derives the gates from installed typed models; target admission
    remains ``accepted_target_models``. Callers maintain neither a second target
    roster nor a runtime permission implementation. Requires ``accepts_any_record_target``;
    closed edges author native field gates alongside their declared target relations.
    """
    teardown_for_target: ClassVar[_TargetTeardown | None] = None
    """Optional class hook replacing ``on_target_delete`` with the edge owner's cleanup.

    It runs before each collected target instance is deleted, whether the target
    names the edge through a reverse ``GenericRelation`` or the edge's schema
    declares the target's type. An MTI child's deletion collects its canonical
    parent too, so a teardown is idempotent. A teardown never blocks its target's
    deletion: an edge whose owner declares rows that do (``blocks_target_delete``,
    narrowed by ``live_reference_filter``) has them refuse first
    (:func:`delete_record_refs`), and then runs its teardown only while a row of it
    names the target.
    """

    class Meta:
        """Django model options for record-ref-only abstract inheritance."""

        abstract = True

    _record_targets = _RecordTargets()

    @classmethod
    def record_targets_prefetch(cls, actor: Any, *, to_attr: str) -> models.Prefetch:
        """Batch the targets ``actor`` reads into ``to_attr``, one read per referenced type.

        Each type is read through ``actor``'s own read scope; without an actor,
        REBAC's ambient scope answers (``reader_queryset``). A hidden,
        missing or stale-typed target lands as ``None``.
        """

        rows = _reader_queryset(cls, actor)
        return models.Prefetch("_record_targets", queryset=rows, to_attr=to_attr)

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """Reject ambiguous generic pointers and invalid deletion policy."""

        errors = super().check(**kwargs)
        references = [field for field in cls._meta.private_fields if isinstance(field, GenericForeignKey)]
        try:
            reference = cls.record_ref_field()
        except ImproperlyConfigured as error:
            errors.append(
                checks.Error(
                    str(error) if cls.record_ref_name is not None else (
                        f"{cls._meta.label} must declare exactly one GenericForeignKey for RecordRefMixin; "
                        f"found {len(references)}."
                    ),
                    obj=cls,
                    id="angee.E029",
                )
            )
            reference = None
        if cls.on_target_delete not in (models.CASCADE, models.PROTECT, models.SET_NULL):
            errors.append(
                checks.Error(
                    f"{cls._meta.label}.on_target_delete must be CASCADE, PROTECT, or SET_NULL.",
                    obj=cls,
                    id="angee.E039",
                )
            )
        elif cls.on_target_delete is models.SET_NULL and reference is not None:
            pointer = reference
            if not cls._meta.get_field(pointer.ct_field).null or not cls._meta.get_field(pointer.fk_field).null:
                errors.append(
                    checks.Error(
                        f"{cls._meta.label}.on_target_delete = SET_NULL requires nullable pointer fields.",
                        obj=cls,
                        id="angee.E039",
                    )
                )
        return errors

    @property
    def record_ref(self) -> RecordRef:
        """Return this row's referenced record identity without loading the target."""

        reference = self.record_ref_field()
        content_type_id = getattr(self, reference.ct_field_attname)
        object_id = getattr(self, reference.fk_field)
        model = (
            ContentType.objects.db_manager(self._state.db).get_for_id(content_type_id).model_class()
            if content_type_id not in (None, "") and object_id not in (None, "") else None
        )
        if model is None:
            return RecordRef(model_label="", object_id=object_id, public_id="", resource_type="")
        return RecordRef.from_model(model, object_id)

    @classmethod
    def blocks_target_delete(cls, target: type[models.Model]) -> bool:
        """Use the same owned edge policy for ordinary deletion and creation undo.

        An edge controlling ``target`` (its schema declares the type, or the target
        names it through a retained reverse relation and it has a teardown) blocks
        only as a PROTECT edge without a teardown; any other edge blocks. The
        declared edges are an index lookup, and the target's reverse relations are
        read only for an edge with a teardown its schema does not declare.
        """

        canonical = canonical_model(target)
        declared = record_edges_by_target().get(canonical, ()) if canonical is not None else ()
        if cls.teardown_for_target is None:
            return cls.on_target_delete is models.PROTECT or cls not in declared
        return cls not in declared and cls not in record_ref_cleanup_edges_for_target(target)

    @classmethod
    def record_ref_field(cls) -> GenericForeignKey:
        """Return the generic pointer that owns this model's record reference."""

        references = [field for field in cls._meta.private_fields if isinstance(field, GenericForeignKey)]
        if cls.record_ref_name is not None:
            for reference in references:
                if reference.name == cls.record_ref_name:
                    return reference
            raise ImproperlyConfigured(
                f"{cls._meta.label}.record_ref_name must name a GenericForeignKey; got {cls.record_ref_name!r}."
            )
        if len(references) != 1:
            raise ImproperlyConfigured(f"{cls._meta.label} must declare exactly one GenericForeignKey.")
        return references[0]

    @classmethod
    def record_filter(cls, record: models.Model) -> models.Q:
        """Select this edge's canonical target, including retained merge references.

        KEEP edges preserve historical identities. Their record reads include
        the survivor's native redirect group without rewriting the evidence.
        Other policies already move or refuse references at merge time.
        """
        content_type, pk = generic_pointer_target(record)
        reference = cls.record_ref_field()
        model = generic_pointer_model(type(record))
        scope: dict[str, object] = {reference.ct_field: content_type}
        if cls.merge_policy == MergePolicy.KEEP and issubclass(model, MergeableMixin):
            assert isinstance(record, MergeableMixin)
            group = model._base_manager.using(record._state.db).filter(
                MergeableQuerySet.group_filter(record)
            ).order_by()
            scope[f"{reference.fk_field}__in"] = group.values("pk")
        else:
            scope[reference.fk_field] = pk
        return models.Q(**scope)

    @classmethod
    def declared_target_models(
        cls, *, definition_for: Callable[[type[models.Model]], Definition | None] = effective_rebac_definition,
    ) -> dict[str, type[models.Model]]:
        """Return the target models this edge's effective schema declares, by ``label_lower``.

        One relation per target type, backed by the generic pointer
        (``// rebac:field=target``), names the types the edge may hold under an
        actor. Owners derive their accepted-target sets from this one
        declaration instead of listing the types again.
        """

        definition = definition_for(cls)
        if definition is None:
            raise ImproperlyConfigured(f"{cls._meta.label} declares no REBAC definition to read target types from.")
        return cls._declared_target_models(definition)

    @classmethod
    def _declared_target_models(cls, definition: Definition) -> dict[str, type[models.Model]]:
        """Project one already-resolved effective definition through its pointer field."""

        pointer = cls.record_ref_field().name
        targets: dict[str, type[models.Model]] = {}
        for relation in definition.relations:
            backing = relation.backing
            if not isinstance(backing, FieldBinding) or backing.path != pointer:
                continue
            model = model_for_resource_type(relation.allowed_subjects[0].type)
            if model is not None:
                targets[model._meta.label_lower] = model
        return targets

    @classmethod
    def declared_target_model(cls, model_label: str) -> type[models.Model]:
        """Return the declared target a ``app_label.model`` label names, or a ``ValidationError``.

        A label names its canonical type, as :meth:`declares_target` decides: a
        multi-table child (a person) addresses its typed parent (a party).
        """

        try:
            model = apps.get_model(str(model_label).strip())
        except (LookupError, ValueError) as error:
            raise cls._undeclared_target(cls.declared_target_models()) from error
        if not cls.declares_target(model):
            raise cls._undeclared_target(cls.declared_target_models())
        return cast(type[models.Model], canonical_model(model))

    @classmethod
    def accepted_target_models(
        cls, *, definition_for: Callable[[type[models.Model]], Definition | None] = effective_rebac_definition,
    ) -> dict[str, type[models.Model]]:
        """Return the complete target set from the schema or the explicit open edge."""

        if not cls.accepts_any_record_target:
            return cls.declared_target_models(definition_for=definition_for)
        targets = {
            target._meta.label_lower: target
            for model in cls._meta.apps.get_models()
            if (target := canonical_model(model)) is not None
        }
        return dict(sorted(targets.items()))

    @classmethod
    def record_edge_roles(cls, target: type[models.Model]) -> tuple[str, ...]:
        """Return the roles of this edge that records of ``target`` carry, beyond the edge itself.

        An edge whose rows play more than one role (a thread attached as a record's
        chatter or as a related conversation) names each role a target type admits.
        The target's resource lists them as ``<edge label>:<role>`` beside the edge
        label, so a surface gates on the role it serves. The default declares none.
        """

        del target
        return ()

    @classmethod
    def declares_target(cls, model: type[models.Model]) -> bool:
        """Whether this edge's schema declares ``model``'s canonical type a target.

        A record of an undeclared type cannot carry the edge under an actor: the
        edge's ``create`` has no arm for it and :meth:`validate_target` refuses it.
        """

        target = canonical_model(model)
        return target is not None and target._meta.label_lower in cls.accepted_target_models()

    @classmethod
    def validate_target(cls, target: models.Model) -> None:
        """Reject a target whose canonical model the edge's schema does not declare."""

        if not cls.declares_target(type(target)):
            raise cls._undeclared_target(cls.declared_target_models())

    @classmethod
    def _undeclared_target(cls, declared: dict[str, type[models.Model]]) -> ValidationError:
        names = ", ".join(sorted(str(model._meta.verbose_name) for model in declared.values()))
        return ValidationError({"target": f"{capfirst(str(cls._meta.verbose_name))} may target only: {names}."})

    @classmethod
    def record_public_id_operand(cls, value: str) -> models.Case:
        """Decode a public ID to a SQL operand bound to the pointer's model.

        Generic references carry both a content type and an object ID. Decode
        through each target's existing identity field, retaining its content type
        in a native CASE expression so equal numeric keys on different models
        cannot alias. No target rows or content types are fetched to filter rows.
        """

        reference = cls.record_ref_field()
        candidates = []
        for model in sorted(cls._meta.apps.get_models(), key=lambda item: item._meta.label_lower):
            try:
                pk = model._meta.pk.to_python(public_id_lookup(model, value).get("pk"))
                if pk is None or public_id_for(model, pk) != value:
                    continue
            except TypeError, ValueError, ValidationError:
                continue
            candidates.append(
                models.When(
                    **{
                        f"{reference.ct_field}__app_label": model._meta.app_label,
                        f"{reference.ct_field}__model": model._meta.model_name,
                    },
                    then=models.Value(str(pk)),
                )
            )
        return models.Case(*candidates, default=models.Value(""), output_field=models.CharField())

    @property
    def record_model_label(self) -> str:
        """Return the referenced record's ``app_label.ModelName`` label."""

        return self.record_ref.model_label

    @property
    def record_public_id(self) -> str:
        """Return the referenced record's stable public id."""

        return self.record_ref.public_id


type RecordEdgeIndex = Mapping[type[models.Model], tuple[type[RecordRefMixin], ...]]
"""Installed record edges by the canonical target they accept."""

_effective_edges: tuple[Schema, list[type[models.Model]], RecordEdgeIndex] | None = None
"""The last effective index, with the schema revision and installed-model set it was read from."""


@schema_operation
def record_edges_by_target(
    *, definition_for: Callable[[type[models.Model]], Definition | None] = effective_rebac_definition,
) -> RecordEdgeIndex:
    """Index installed edges by every canonical target they accept, in label order.

    The inverse of :meth:`RecordRefMixin.accepted_target_models`: the polymorphic
    edges a record can carry, keyed by the canonical model
    :func:`rebac.generic_target` names it by. Infrastructure edges can explicitly
    accept every canonical target without declaring an independent row policy.
    The effective policy's index is read once per schema revision and installed
    model set, so a deletion reads the policy once rather than once per edge;
    the shared index is read-only.
    """

    global _effective_edges
    if definition_for is not effective_rebac_definition:
        return _index_record_edges(definition_for)
    schema = backend().schema()
    installed = apps.get_models()
    cached = _effective_edges
    if cached is not None and cached[0] is schema and cached[1] is installed:
        return cached[2]
    index = _index_record_edges(effective_rebac_definition)
    _effective_edges = (schema, installed, index)
    return index


def _index_record_edges(definition_for: Callable[[type[models.Model]], Definition | None]) -> RecordEdgeIndex:
    index: dict[type[models.Model], list[type[RecordRefMixin]]] = {}
    for edge in sorted(apps.get_models(), key=lambda model: model._meta.label):
        if not issubclass(edge, RecordRefMixin):
            continue
        if not edge.accepts_any_record_target and definition_for(edge) is None:
            continue
        targets = edge.accepted_target_models(definition_for=definition_for)
        for target in targets.values():
            index.setdefault(target, []).append(edge)
    return MappingProxyType({target: tuple(edges) for target, edges in index.items()})


def record_ref_cleanup_edges_for_target(
    target: type[models.Model],
) -> tuple[type[RecordRefMixin], ...]:
    """Return cleanup edges named by ``target``'s retained reverse relations."""

    edges: set[type[RecordRefMixin]] = set()
    for field in target._meta.private_fields:
        if not isinstance(field, GenericRelation):
            continue
        related = field.remote_field.model
        if isinstance(related, str):
            try:
                related = target._meta.apps.get_model(related)
            except LookupError, ValueError:
                continue
        if issubclass(related, RecordRefMixin) and related.teardown_for_target is not None:
            edges.add(related)
    return tuple(sorted(edges, key=lambda edge: edge._meta.label))


def record_refs_for_delete(
    instances: Iterable[models.Model], using: str,
) -> list[tuple[type[RecordRefMixin], models.QuerySet[Any]]]:
    """Read targets' controlled edges, refusing any live rows that hold them.

    Reads are batched per blocking edge and concrete target type, bounded by the
    database's parameter budget. Each target keeps its first blocking edge, as a
    singleton does. An edge's ``live_reference_filter`` owns the refusal, as for
    creation undo; no rows naming a target means no teardown. This admission is
    read-only: previews pass their cascade and :func:`delete_record_refs` passes
    its singleton before any teardown or deletion policy runs.
    """

    grouped: dict[type[models.Model], list[models.Model]] = {}
    for instance in instances:
        grouped.setdefault(type(instance), []).append(instance)
    references = []
    blockers: set[models.Model] = set()
    message = ""
    batch_size = min(500, (connections[using].features.max_query_params or 1000) // 2)
    for model, targets in grouped.items():
        cleanup_edges = record_ref_cleanup_edges_for_target(model)
        target = canonical_model(model)
        declared = record_edges_by_target().get(target, ()) if target is not None else ()
        edges = (*cleanup_edges, *(edge for edge in declared if edge not in cleanup_edges))
        if not edges:
            continue
        content_type, _object_id = generic_pointer_target(targets[0])
        remaining = {str(generic_pointer_target(row)[1]): row for row in targets}
        for edge in edges:
            pointer = edge.record_ref_field()
            rows = edge._base_manager.using(using).filter(**{pointer.ct_field: content_type})
            if edge.blocks_target_delete(model):
                live = ExpressionWrapper(edge.live_reference_filter(principal=None), output_field=BooleanField())
                marked = rows.only("pk", pointer.fk_field).annotate(**{_HOLDS_TARGET: live})
                for chunk in batched(tuple(remaining), batch_size):
                    naming = list(marked.filter(**{f"{pointer.fk_field}__in": chunk}))
                    held = {row for row in naming if getattr(row, _HOLDS_TARGET)}
                    held_ids = {str(getattr(row, pointer.fk_field)) for row in held}
                    if held and not message:
                        first = next(key for key in chunk if key in held_ids)
                        message = f"{edge._meta.label} rows still refer to {remaining[first]}."
                    blockers.update(held)
                    for key in held_ids:
                        remaining.pop(key, None)
                    named_ids = {str(getattr(row, pointer.fk_field)) for row in naming} - held_ids
                    if named_ids:
                        references.append((edge, rows.filter(**{f"{pointer.fk_field}__in": sorted(named_ids)})))
            else:
                for chunk in batched(tuple(remaining), batch_size):
                    references.append((edge, rows.filter(**{f"{pointer.fk_field}__in": chunk})))
    if blockers:
        raise ProtectedError(message, blockers)
    return references


def delete_record_refs(instance: models.Model, using: str, **kwargs: Any) -> None:
    """Admit the collected target, then apply its edges' teardowns or deletion policies.

    :func:`record_refs_for_delete` owns the refusal shared with previews. Each
    edge's ``teardown_for_target`` replaces its ``on_target_delete`` policy;
    a teardown never blocks.
    """

    del kwargs
    for edge, rows in record_refs_for_delete([instance], using):
        if edge.teardown_for_target is not None:
            edge.teardown_for_target(instance)
            continue
        policy = edge.on_target_delete
        if policy is models.PROTECT:
            # Its live rows refused above; any other row is evidence its owner keeps.
            continue
        with system_context(reason="record_ref.target_delete"):
            if policy is models.CASCADE:
                rows.delete()
            elif policy is models.SET_NULL:
                pointer = edge.record_ref_field()
                rows.update(**{pointer.ct_field: None, pointer.fk_field: None})
