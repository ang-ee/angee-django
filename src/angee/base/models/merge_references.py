"""Find, inspect and move the native references to a mergeable row."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from itertools import chain
from typing import Any, ClassVar

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import DO_NOTHING, Exists, OuterRef, Q
from django.db.models.deletion import get_candidate_relations_to_delete
from django.db.models.functions import Cast
from django.utils import timezone
from rebac import SubjectRef, model_identities
from rebac.actors import model_can_resolve_subject
from rebac.models import active_relationship_model
from rebac.resources import model_resource_type

from angee.base.lineage import concrete_lineage
from angee.base.models.append_only import AppendOnlyModel
from angee.base.models.audit import AuditMixin
from angee.base.models.persistence import PersistenceMixin
from angee.base.models.timestamps import auto_now_stamps
from angee.base.refs import generic_pointer_model, generic_pointer_target


class MergePolicy(StrEnum):
    """Whether a reference moves, keeps its original target or prevents merging."""

    MOVE = "move"
    KEEP = "keep"
    BLOCK = "block"


def unique_field_sets(model: type[models.Model]) -> Iterator[tuple[tuple[str, ...], Q]]:
    """Yield Django's field-based unique identities and their conditions."""

    for field in model._meta.concrete_fields:
        if field.unique and not field.primary_key:
            yield (field.name,), Q()
    for fields in model._meta.unique_together:
        yield tuple(fields), Q()
    for constraint in model._meta.constraints:
        if isinstance(constraint, models.UniqueConstraint) and constraint.fields:
            yield tuple(constraint.fields), constraint.condition or Q()


class MergeContractMixin(models.Model):
    """Declare a referencing row's move, retention and collision policy."""

    merge_contract: ClassVar[Callable[..., Any] | None] = None
    """An owner callback for moves. Return NotImplemented to use the ordinary mover."""

    merge_identity: ClassVar[tuple[tuple[str, ...], ...]] = ()
    """Unique field sets whose identical rows express one fact."""

    merge_policies: ClassVar[Mapping[str, Any]] = {}

    class Meta:
        abstract = True

    @classmethod
    def declared_merge_policies(cls) -> dict[str, Any]:
        policies: dict[str, Any] = {}
        for owner in reversed(cls.__mro__):
            policies.update(owner.__dict__.get("merge_policies", {}))
        return policies

    def merge_collapse(self, duplicate: Any) -> bool:
        """Preserve differing duplicate details and report whether the move may delete its row."""

        return False

    @classmethod
    def blocks_target_delete(cls, target: type[models.Model]) -> bool:
        return True

    @classmethod
    def live_reference_filter(cls, *, principal: SubjectRef | None) -> Q:
        """Narrow evidence considered a live reference for a proposed removal."""

        return Q()

    def retained(self) -> bool:
        """Return whether a current or historical reference still names this row."""

        return named_in_relationships(self) or any(reference.retains(self) for reference in references(type(self)))

    def revert_removal(self, *, reason: str = "") -> None:
        """Undo a creation after its owned parts and outside references are gone."""

        if next(owned_reference_parts(self), None) is not None or has_live_references(self):
            raise ValidationError(f"{self._meta.label} {self.pk}: live references or grants prevent removal.")
        self.delete()

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        declared = {fields for fields, _condition in unique_field_sets(cls)}
        for fields in cls.merge_identity:
            if tuple(fields) not in declared:
                errors.append(checks.Error(
                    f"{cls._meta.label}.merge_identity names {fields}, which no unique field set declares.",
                    hint="Declare the identity as a unique field, unique_together or a UniqueConstraint.",
                    obj=cls,
                    id="angee.E037",
                ))
        return errors


class RecordRefMergeContract(MergeContractMixin):
    """Bind a record-edge model's declared generic pointer to the merge inventory."""

    merge_policy: ClassVar[MergePolicy] = MergePolicy.BLOCK

    class Meta:
        abstract = True

    @classmethod
    def record_ref_field(cls) -> GenericForeignKey:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class Reference:
    """A pointing field and the model that owns its rows."""

    model: type[models.Model]
    policy: MergePolicy

    @property
    def name(self) -> str:
        raise NotImplementedError

    @property
    def columns(self) -> tuple[str, ...]:
        raise NotImplementedError

    @property
    def label(self) -> str:
        return f"{self.model._meta.verbose_name_plural} ({self.name})"

    def lookup(self, record: models.Model) -> dict[str, Any]:
        raise NotImplementedError

    def pointing_rows(self, target: type[models.Model]) -> models.QuerySet[Any]:
        raise NotImplementedError

    def pointing(self, target: type[models.Model]) -> Exists:
        return Exists(self.pointing_rows(target))

    def rows(self, record: models.Model) -> models.QuerySet[Any]:
        return self.model._base_manager.filter(**self.lookup(record))

    def holds(self, survivor: models.Model) -> bool:
        return True

    def retains(self, record: models.Model) -> bool:
        """Read current and historical references through their persistence owner."""

        keys = self.lookup(record)
        return self.model._base_manager.filter(**keys).exists() or (
            issubclass(self.model, PersistenceMixin) and self.model.retained_reference_exists(keys)
        )

    def blocks_target_delete(self, target: type[models.Model]) -> bool:
        return not issubclass(self.model, MergeContractMixin) or self.model.blocks_target_delete(target)

    def is_owned(self, target: type[models.Model]) -> bool:
        return False

    def live_rows(self, record: models.Model, *, principal: SubjectRef | None = None) -> models.QuerySet[Any]:
        return self._live(self.rows(record), type(record), principal=principal)

    def live_pointing(self, target: type[models.Model], *, principal: SubjectRef | None = None) -> Exists:
        return Exists(self._live(self.pointing_rows(target), target, principal=principal))

    def _live(
        self, rows: models.QuerySet[Any], target: type[models.Model], *, principal: SubjectRef | None,
    ) -> models.QuerySet[Any]:
        if self.is_owned(target) or not self.blocks_target_delete(target):
            return rows.none()
        if issubclass(self.model, MergeContractMixin):
            return rows.filter(self.model.live_reference_filter(principal=principal))
        return rows

    @property
    def merge_contract(self) -> Callable[..., Any] | None:
        return self.model.merge_contract if issubclass(self.model, MergeContractMixin) else None

    def move(self, rows: models.QuerySet[Any], *, survivor: models.Model) -> None:
        """Re-point this selection, allowing only declared identity duplicates to collapse."""

        if not self.holds(survivor):
            raise ValidationError(f"The record that is kept cannot hold {self.label}.")
        contract = self.merge_contract
        if contract is not None and contract(self, rows, survivor=survivor) is not NotImplemented:
            return

        target = self.lookup(survivor)
        self._resolve_collisions(rows, self.model._base_manager.filter(**target))
        try:
            with transaction.atomic():
                rows.update(**target, **auto_now_stamps(self.model, timezone.now()))
        except IntegrityError as error:
            raise ValidationError(
                f"Moving {self.label} to the record that is kept breaks one of their rules; resolve that before merging."
            ) from error

    def _resolve_collisions(self, incoming: models.QuerySet[Any], held: models.QuerySet[Any]) -> None:
        pointers = set(self.columns)
        identities = _merge_identity(self.model)
        for fields, condition in unique_field_sets(self.model):
            if not pointers.issubset(fields):
                continue
            keys = []
            for name in fields:
                if name not in pointers:
                    field = self.model._meta.get_field(name)
                    assert isinstance(field, models.Field)
                    keys.append(field.attname)
            peers = held.filter(condition)
            clashing = incoming.filter(condition, Exists(peers.filter(**{key: OuterRef(key) for key in keys})))
            identity = ", ".join(fields)
            if fields not in identities:
                if clashing.exists():
                    raise ValidationError(
                        f"Both records already have {self.label} with the same {identity}; resolve that before merging."
                    )
                continue
            for duplicate in clashing:
                kept = peers.get(**{key: getattr(duplicate, key) for key in keys})
                if _state(kept, fields) == _state(duplicate, fields):
                    continue
                if isinstance(kept, MergeContractMixin) and kept.merge_collapse(duplicate):
                    continue
                raise ValidationError(
                    f"Both records have {self.label} for the same {identity} with different details; "
                    "resolve that before merging."
                )
            clashing.delete()


@dataclass(frozen=True, slots=True)
class ForeignKeyReference(Reference):
    """A stored key to the row or one table of its multi-table identity."""

    field: models.ForeignObject[Any, Any]

    @property
    def name(self) -> str:
        return self.field.name

    @property
    def columns(self) -> tuple[str, ...]:
        return (self.name,)

    def lookup(self, record: models.Model) -> dict[str, Any]:
        field = self.field.target_field
        value = record.pk if field.primary_key else field.value_from_object(record)
        return {self.field.attname: value}

    def pointing_rows(self, target: type[models.Model]) -> models.QuerySet[Any]:
        field = self.field.target_field
        return self.model._base_manager.filter(**{
            self.field.attname: OuterRef("pk" if field.primary_key else field.attname),
        })

    def holds(self, survivor: models.Model) -> bool:
        related = self.field.related_model
        return isinstance(survivor, related) or related._base_manager.filter(pk=survivor.pk).exists()

    def blocks_target_delete(self, target: type[models.Model]) -> bool:
        # An edge's generic deletion policy applies only to its pointer.
        return issubclass(self.model, RecordRefMergeContract) or Reference.blocks_target_delete(self, target)

    def is_owned(self, target: type[models.Model]) -> bool:
        return issubclass(target, PersistenceMixin) and any(
            isinstance(relation := target._meta.get_field(name), models.ManyToOneRel)
            and relation.field is self.field
            for name in target.owned_relations
        )


@dataclass(frozen=True, slots=True)
class EdgeReference(Reference):
    """A generic pointer stored as a content type and object key."""

    pointer: GenericForeignKey

    @property
    def name(self) -> str:
        return self.pointer.name

    @property
    def columns(self) -> tuple[str, ...]:
        return (self.model._meta.get_field(self.pointer.ct_field).name, self.pointer.fk_field)

    def lookup(self, record: models.Model) -> dict[str, Any]:
        content_type, pk = generic_pointer_target(record)
        return {self.pointer.ct_field: content_type, self.pointer.fk_field: pk}

    def pointing_rows(self, target: type[models.Model]) -> models.QuerySet[Any]:
        field = self.model._meta.get_field(self.pointer.fk_field)
        assert isinstance(field, models.Field)
        return self.model._base_manager.filter(**{
            self.pointer.ct_field: ContentType.objects.get_for_model(generic_pointer_model(target)),
            self.pointer.fk_field: Cast(OuterRef("pk"), output_field=field),
        })


def _declared_policies(model: type[models.Model]) -> Mapping[str, Any]:
    return model.declared_merge_policies() if issubclass(model, MergeContractMixin) else {}


def _foreign_keys(model: type[models.Model]) -> Iterator[ForeignKeyReference]:
    lineage = concrete_lineage(model)
    excluded: set[tuple[str, str]] = set()
    for owner in lineage:
        for relation in owner._meta.local_many_to_many:
            through = relation.remote_field.through
            assert through is not None
            label = through._meta.label
            excluded.add((label, relation.m2m_field_name()))
            if relation.remote_field.symmetrical:
                excluded.add((label, relation.m2m_reverse_field_name()))

    for owner in lineage:
        relations = sorted(
            get_candidate_relations_to_delete(owner._meta),
            key=lambda relation: (relation.related_model._meta.label, relation.field.name),
        )
        for relation in relations:
            source = relation.related_model
            name = relation.field.name
            key = (source._meta.label, name)
            if relation.parent_link or key in excluded:
                continue
            excluded.add(key)
            policy = _declared_policies(source).get(name)
            if policy is None:
                if relation.on_delete == DO_NOTHING:
                    policy = MergePolicy.KEEP
                elif issubclass(source, AppendOnlyModel):
                    policy = MergePolicy.BLOCK
                else:
                    policy = MergePolicy.MOVE
            yield ForeignKeyReference(source, MergePolicy(policy), relation.field)


def _edges() -> Iterator[EdgeReference]:
    for model in sorted(apps.get_models(), key=lambda item: item._meta.label):
        primary = None
        if issubclass(model, RecordRefMergeContract):
            primary = model.record_ref_field()
            yield EdgeReference(model, model.merge_policy, primary)
        for pointer in model._meta.private_fields:
            if isinstance(pointer, GenericForeignKey) and pointer is not primary:
                policy = _declared_policies(model).get(pointer.name, MergePolicy.BLOCK)
                yield EdgeReference(model, MergePolicy(policy), pointer)


@cache
def references(model: type[models.Model]) -> tuple[Reference, ...]:
    """Inventory Django's reverse keys and every installed polymorphic pointer."""

    return (*_foreign_keys(model), *_edges())


def named_in_relationships(record: models.Model, *, exclude: Collection[str] = ()) -> bool:
    """Check stored REBAC grants across the physical rows of this Django identity."""

    identities = set()
    for owner in concrete_lineage(type(record)):
        if model_resource_type(owner) or model_can_resolve_subject(owner):
            row = owner._base_manager.filter(pk=record.pk).first()
            if row is not None:
                identities.update(model_identities(owner, row))
    if not identities:
        return False
    rows = active_relationship_model().objects.referencing(identities)
    return rows.exclude(relation__in=exclude).exists()


def owned_reference_parts(record: models.Model) -> Iterator[models.Model]:
    """Traverse the document's declared owned collections once per concrete row."""

    seen = {(record._meta.concrete_model, record.pk)}
    pending = [record]
    while pending:
        owner = pending.pop()
        model = type(owner)
        for reference in references(model):
            if reference.is_owned(model):
                for part in reference.rows(owner).order_by("pk"):
                    identity = (part._meta.concrete_model, part.pk)
                    if identity not in seen:
                        seen.add(identity)
                        pending.append(part)
                        yield part


def has_live_references(
    record: models.Model,
    *,
    principal: SubjectRef | None = None,
    exclude_relations: Collection[str] = (),
) -> bool:
    """Check live outside references and stored grants for the row and its parts."""

    return any(
        named_in_relationships(row, exclude=exclude_relations)
        or any(reference.live_rows(row, principal=principal).exists() for reference in references(type(row)))
        for row in chain((record,), owned_reference_parts(record))
    )


_AUDIT_FIELDS = frozenset(field.name for field in AuditMixin._meta.local_fields)


def _state(row: models.Model, identity: tuple[str, ...]) -> dict[str, Any]:
    return {
        field.attname: getattr(row, field.attname)
        for field in row._meta.concrete_fields
        if not field.primary_key
        and field.name not in identity
        and field.name not in _AUDIT_FIELDS
        and not getattr(field, "auto_now", False)
        and not getattr(field, "auto_now_add", False)
    }


def _merge_identity(model: type[models.Model]) -> frozenset[tuple[str, ...]]:
    if issubclass(model, MergeContractMixin):
        return frozenset(model.merge_identity)
    if model._meta.auto_created:
        return frozenset(tuple(fields) for fields in model._meta.unique_together)
    return frozenset()
