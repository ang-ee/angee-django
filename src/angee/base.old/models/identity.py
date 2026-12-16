"""Abstract public identity and native model-owned identity lookup."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, ClassVar, Self, TypeVar, cast

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from rebac import ObjectRef, SubjectRef, current_actor, to_object_ref, to_subject_ref, user_subject_type
from rebac.backends import backend
from rebac.resources import model_for_resource_type, model_resource_type

from angee.base.fields.identity import SqidField, public_data_id_field
from angee.base.fields.relations import primary_key_lineage

_ModelT = TypeVar("_ModelT", bound=models.Model)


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

    @classmethod
    def inherited_views(cls, *records: RecordRef) -> tuple[RecordRef, ...]:
        """Include existing MTI child rows with one primary-key query per child model."""

        distinct = {record: None for record in records}
        grouped: dict[type[models.Model], set[Any]] = {}

        def collect_children(parent: type[models.Model], keys: set[Any]) -> None:
            children = []
            for relation in parent._meta.get_fields(include_hidden=True):
                if not isinstance(relation, models.OneToOneRel) or not relation.parent_link:
                    continue
                child = relation.related_model
                if (
                    child._meta.managed and not child._meta.proxy
                    and tuple(child._meta.parents) == (parent,) and child._meta.pk is relation.field
                ):
                    children.append(child)
            for child in sorted(children, key=lambda model: model._meta.label_lower):
                grouped.setdefault(child, set()).update(keys)
                collect_children(child, keys)

        for record in distinct:
            collect_children(apps.get_model(record.model_label), {record.object_id})
        for child, keys in grouped.items():
            for pk in child._base_manager.filter(pk__in=keys).values_list("pk", flat=True):
                distinct.setdefault(cls.from_model(child, pk), None)
        return tuple(distinct)

    @staticmethod
    def rebac_identities(obj: models.Model) -> tuple[ObjectRef, ...]:
        """Return every REBAC identity ``obj`` IS-A, nearest identity first.

        The **read/grant fan-out** dual of :func:`rebac.generic_target`: ``obj``'s own
        identity first (raises :class:`TypeError` if its model declares no
        ``rebac_resource_type``), then each REBAC-registered concrete MTI ancestor it shares
        a primary key with (``parties.Person`` IS-A ``parties.Party``). Every identity shares
        ``obj``'s REBAC id, so a grant or read on any ancestor type reaches the same row —
        the reason a foreign key typed to a parent still scopes the child in. Returned
        eagerly as a tuple, so the fail-fast fires at the call rather than on first iteration.
        """

        own = to_object_ref(obj)
        refs = [own]
        seen = {own.resource_type}
        for ancestor in primary_key_lineage(type(obj)._meta.concrete_model or type(obj)):
            resource_type = model_resource_type(ancestor)
            if resource_type is not None and resource_type not in seen:
                seen.add(resource_type)
                refs.append(ObjectRef(resource_type, own.resource_id))
        return tuple(refs)


class PublicIdentity(models.Model):
    """Model-owned public identity, shared without importing composed model bases."""

    class Meta:
        abstract = True

    @property
    def public_id(self) -> str:
        """Return the stable public identifier for this model instance."""

        value = self.public_id_value()
        return "" if value in (None, "") else str(value)

    def public_id_value(self) -> Any:
        """Return the raw public identifier value owned by this instance."""

        return self.pk

    @classmethod
    def public_id_from_pk(cls, value: Any) -> str:
        """Return the public id encoded from this model's primary-key value."""

        return "" if value in (None, "") else str(value)

    @classmethod
    def public_id_lookup(cls, value: str) -> dict[str, Any]:
        """Return the primary-key lookup; public-id fields override this contract."""
        return {cls._meta.pk.name: value}


class SqidMixin(PublicIdentity, models.Model):
    """Add an opaque public identifier backed by the model primary key.

    A model sets only the varying fact — its prefix — as ``sqid_prefix``
    (e.g. ``sqid_prefix = "nte_"``); the shared ``sqid`` column reads it (see
    ``SqidField.contribute_to_class``), so no model re-declares the field.
    """

    sqid_prefix: ClassVar[str] = ""
    """Public-id prefix for ``sqid`` (e.g. ``"nte_"``); empty means no prefix."""

    sqid = SqidField(real_field_name="id", min_length=8)
    """Opaque public identifier encoded from the integer primary key."""

    class Meta:
        """Django model options for sqid-only abstract inheritance."""

        abstract = True

    def public_id_value(self) -> Any:
        """Return the raw public identifier value for this instance."""

        return self.sqid

    @classmethod
    def public_id_lookup(cls, value: str) -> dict[str, Any]:
        """Return the Django lookup for this model's public identifier."""

        return {"sqid": value}

    @classmethod
    def public_id_from_pk(cls, value: Any) -> str:
        """Return the public id encoded from this model's primary-key value."""

        # SqidMixin declares ``sqid = SqidField(...)`` unconditionally, so the column
        # is always a SqidField on any subclass.
        field = cast(SqidField, cls._meta.get_field("sqid"))
        return field.public_id_from_value(value)


def public_id_lookup(
    model: type[models.Model],
    value: str,
) -> dict[str, Any]:
    """Return the model-owned lookup for a generic or third-party public identity."""

    if issubclass(model, PublicIdentity):
        return model.public_id_lookup(value)
    pk = model._meta.pk
    return {pk.name: value} if pk is not None else {}


def instance_from_public_id(
    model: type[_ModelT],
    value: str,
    *,
    queryset: models.QuerySet[_ModelT] | None = None,
) -> _ModelT | None:
    """Resolve one public identity through the shared batch owner."""

    return instances_from_public_ids(
        model,
        (value,),
        queryset=queryset,
    ).get(value)


def instances_from_public_ids(
    model: type[_ModelT],
    values: Iterable[str],
    *,
    queryset: models.QuerySet[_ModelT] | None = None,
) -> dict[str, _ModelT]:
    """Resolve public ids with field-owned decoding and native batched retrieval.

    Preserve the supplied ids as keys; missing or malformed values are omitted.
    Single unique-field lookups use ``in_bulk``; other lookups retain native
    per-id filtering. Sqid fields own decoding and declare their backing field;
    ordinary native fields own their PK conversion. The optional queryset
    retains its database and permission scope.
    """

    active_queryset = queryset if queryset is not None else model._default_manager.all()
    resolved: dict[str, _ModelT] = {}
    lookups: dict[str, tuple[str, Any]] = {}
    values_by_field: dict[str, set[Any]] = defaultdict(set)
    for public_id in values:
        if not public_id:
            continue
        try:
            lookup = public_id_lookup(model, public_id)
            field = None
            value: Any = None
            if len(lookup) == 1:
                field_name = next(iter(lookup))
                value = lookup[field_name]
                try:
                    field = model._meta.pk if field_name == "pk" else model._meta.get_field(field_name)
                except FieldDoesNotExist:
                    pass
                if isinstance(field, SqidField):
                    value = field.public_id_to_value(value)
                    field = field.real_col
            if not isinstance(field, models.Field) or not field.unique or field.is_relation:
                instance = active_queryset.filter(**lookup).first()
                if instance is not None:
                    resolved[public_id] = instance
                continue
            value = field.to_python(value)
            if value is not None:
                lookups[public_id] = (field.name, value)
                values_by_field[field.name].add(value)
        except TypeError, ValueError, ValidationError:
            continue
    instances = {
        (field_name, value): instance
        for field_name, field_values in values_by_field.items()
        for value, instance in active_queryset.in_bulk(field_values, field_name=field_name).items()
    }
    resolved.update((public_id, instances[lookup]) for public_id, lookup in lookups.items() if lookup in instances)
    return resolved


def public_id_of(instance: models.Model) -> str:
    """Return the public id for a generic model instance."""

    if isinstance(instance, PublicIdentity):
        return instance.public_id
    pk = instance.pk
    if pk in (None, ""):
        return ""
    return str(pk)


def public_id_for(
    model: type[models.Model],
    pk: Any,
) -> str:
    """Return a generic model's public id when only its primary key is known."""

    if pk in (None, ""):
        return ""
    if issubclass(model, PublicIdentity):
        return model.public_id_from_pk(pk)
    return str(pk)


def instance_actor(instance: models.Model) -> SubjectRef | None:
    """Return the instance's pinned actor, falling back to the ambient actor.

    Instance verbs and audit defaults share this resolution, including during
    elevated writes. Plain Django models have only the ambient actor.
    """

    # Schema declarations also load before Django setup; the native mixin is model-defined.
    from rebac import RebacMixin

    actor = instance.actor() if isinstance(instance, RebacMixin) else None
    return actor if actor is not None else current_actor()


def _subject_public_id_field(subject: SubjectRef) -> tuple[type[models.Model], SqidField] | None:
    if subject.subject_id in {"", "*"}:
        return None
    model = model_for_resource_type(subject.subject_type)
    if model is None or not model._meta.managed:
        return None
    field = public_data_id_field(model)
    return (model, field) if field is not None else None


def canonical_subject_ref(value: str) -> SubjectRef:
    """Decode a transport subject into its canonical REBAC identity."""

    subject = SubjectRef.parse(value)
    binding = _subject_public_id_field(subject)
    if binding is None:
        return subject
    model, field = binding
    pk = field.public_id_to_value(subject.subject_id)
    if pk is None:
        if not field.prefix:
            raise ValueError(f"Subject {value!r} has an invalid public id.")
        model_pk = model._meta.pk
        if model_pk is None:
            raise ValueError(f"Subject {value!r} has no model identity.")
        try:
            pk = model_pk.to_python(subject.subject_id)
        except (TypeError, ValueError, ValidationError) as error:
            raise ValueError(f"Subject {value!r} has an invalid canonical id.") from error
    return SubjectRef.of(subject.subject_type, str(pk), subject.optional_relation)


def public_subject_ref(subject: SubjectRef) -> SubjectRef:
    """Encode a canonical model-backed subject for a transport boundary."""

    binding = _subject_public_id_field(subject)
    if binding is None:
        return subject
    _, field = binding
    return SubjectRef.of(
        subject.subject_type,
        field.public_id_from_value(subject.subject_id),
        subject.optional_relation,
    )


def user_subject_ref(*, user: models.Model | None = None, user_id: Any = None) -> SubjectRef:
    """Return a user's canonical subject identity without loading a bare primary key.

    A supplied row uses REBAC's native conversion. A bare key uses REBAC's user
    subject type, the inverse of :func:`actor_user_id`. Callers requiring proof
    that the user exists must read that row explicitly before constructing its ref.
    """

    if user is not None:
        return to_subject_ref(user)
    if user_id is None:
        raise ValueError("A user or user_id is required to build a subject reference.")
    return SubjectRef.of(user_subject_type(), str(user_id))


def actor_user_id(actor: Any) -> Any | None:
    """Return ``actor``'s user primary key, or ``None`` when no user backs it.

    Model-backed REBAC subjects use the database primary key, so the canonical
    actor id is already the value required by user foreign-key columns.
    Non-user subjects return ``None``.
    """

    if actor is None or not actor.subject_id:
        return None
    if actor.subject_type != user_subject_type():
        return None
    pk = get_user_model()._meta.pk
    if pk is None:
        return None
    try:
        return pk.to_python(actor.subject_id)
    except (TypeError, ValueError, ValidationError):
        return None


def subject_reaches_user(subject: models.Model | SubjectRef, user_id: Any) -> bool:
    """Return whether ``subject`` resolves to, or contains, the user with ``user_id``.

    A subject reaches a user when it is that user's own reference, a wildcard,
    or a userset such as ``auth/group:7#member`` whose relation the user holds on
    the referenced object. A record invariant that keeps one user out of its
    holders composes this before a grant, an assignment, or an admission and
    raises :class:`angee.base.exceptions.RecordAccessSubjectRefused` on ``True``.
    ``user_id`` of ``None`` names nobody and is never reached.
    """

    if user_id is None:
        return False
    reference = to_subject_ref(subject)
    if reference.subject_id == "*":
        return True
    user = user_subject_ref(user_id=user_id)
    if reference == user:
        return True
    if not reference.optional_relation:
        return False

    return backend().check_access(subject=user, action=reference.optional_relation, resource=reference.object).allowed
