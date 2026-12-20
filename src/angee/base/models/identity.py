from __future__ import annotations

from collections.abc import Iterable
from typing import Any, ClassVar

from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import connections, models
from rebac import SubjectRef, current_actor, user_subject_type

from angee.base.fields import SqidField


def actor_user_id(actor: SubjectRef | None) -> Any | None:
    """Resolve a pinned or request actor to the local user key."""

    actor = actor or current_actor()
    if actor is None or actor.subject_type != user_subject_type() or actor.subject_id in ("", "*"):
        return None
    return get_user_model()._meta.pk.to_python(actor.subject_id)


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
        return {"pk": value}


class SqidMixin(PublicIdentity):
    """Give a record an opaque public id, so primary keys never leave the server."""

    sqid_prefix: ClassVar[str] = ""
    """The model's public-id prefix, for example ``"nte_"``."""

    sqid = SqidField(real_field_name="id", min_length=8)

    class Meta:
        abstract = True

    def public_id_value(self) -> str:
        return self.sqid

    @classmethod
    def public_id_from_pk(cls, value: Any) -> str:
        return "" if value in (None, "") else cls.sqid.encode(int(value))

    @classmethod
    def pk_from_public_id(cls, public_id: str) -> int | None:
        return cls.sqid.decode(public_id)

    @classmethod
    def public_id_lookup(cls, value: str) -> dict[str, Any]:
        return {"pk": cls.pk_from_public_id(value)}


def public_id_lookup(
    model: type[models.Model],
    value: str,
) -> dict[str, Any]:
    """Return the model-owned lookup for a generic or third-party public identity."""

    if issubclass(model, PublicIdentity):
        return model.public_id_lookup(value)
    return {"pk": value}


def instance_from_public_id[T: models.Model](
    model: type[T], value: str, *, queryset: models.QuerySet[T] | None = None,
) -> T | None:
    """Resolve one public identity within the supplied scope."""

    return instances_from_public_ids(model, (value,), queryset=queryset).get(value)


def instances_from_public_ids[T: models.Model](
    model: type[T], values: Iterable[str], *, queryset: models.QuerySet[T] | None = None,
) -> dict[str, T]:
    """Resolve distinct input strings on the caller's queryset, batching unique keys."""

    rows = queryset if queryset is not None else model._default_manager.all()
    resolved: dict[str, T] = {}
    batches: dict[str, dict[str, Any]] = {}
    for public_id in dict.fromkeys(values):
        if not public_id:
            continue
        try:
            lookup = public_id_lookup(model, public_id)
            if not lookup:
                continue
            if len(lookup) == 1:
                name, value = next(iter(lookup.items()))
                try:
                    field = model._meta.pk if name == "pk" else model._meta.get_field(name)
                except FieldDoesNotExist:
                    field = None  # A custom lookup may traverse a relation.
                if isinstance(field, models.Field) and field.unique and not field.is_relation:
                    key = field.to_python(value)
                    if key is None:
                        continue
                    if isinstance(field, models.IntegerField):
                        # A single oversized integer would otherwise abort the entire IN query.
                        lower, upper = connections[rows.db].ops.integer_field_range(field.get_internal_type())
                        if (lower is not None and key < lower) or (upper is not None and key > upper):
                            continue
                    batches.setdefault(field.name, {})[public_id] = key
                    continue
            row = rows.filter(**lookup).first()
            if row is not None:
                resolved[public_id] = row
        except TypeError, ValueError, ValidationError:
            continue
    for name, keys in batches.items():
        matches = rows.in_bulk(set(keys.values()), field_name=name)
        resolved.update((pid, matches[key]) for pid, key in keys.items() if key in matches)
    return resolved


def public_id_of(instance: models.Model) -> str:
    """Return the public id for a generic model instance."""

    if isinstance(instance, PublicIdentity):
        return instance.public_id
    return public_id_for(type(instance), instance.pk)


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
