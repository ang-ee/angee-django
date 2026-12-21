"""GraphQL public-id primitives for Angee schemas."""

from __future__ import annotations

from typing import Any, TypeVar, cast

import strawberry
import strawberry_django
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models
from strawberry.extensions import FieldExtension
from strawberry.types.base import StrawberryOptional
from strawberry.types.field import StrawberryField
from strawberry_django.fields.field import StrawberryDjangoField

from angee.base.models.identity import instance_from_public_id, public_id_for

PublicID = strawberry.ID
"""GraphQL ID scalar carrying an Angee public id, usually a model sqid."""

RECORD_NOT_FOUND_MESSAGE = "The requested record was not found."
"""Public-safe refusal shared by target lookup and confirm-time disappearance."""

_ModelT = TypeVar("_ModelT", bound=models.Model)


def public_id_value(value: Any) -> str:
    """Return ``value`` as the raw public id used at GraphQL boundaries."""

    return str(value or "")


def to_public_id(model: type[models.Model], fk_id: Any) -> PublicID | None:
    """Project a model foreign-key value to its public id, or ``None`` when unset."""

    if fk_id is None:
        return None
    return PublicID(public_id_for(model, fk_id))


def require_public_id(model: type[models.Model], fk_id: Any) -> PublicID:
    """Project a required (non-null) model foreign-key value to its public id."""

    public_id = to_public_id(model, fk_id)
    if public_id is None:
        raise ValueError(f"{model._meta.object_name} reference is unexpectedly unset")
    return public_id


def public_id_field(field_name: str, *, nullable: bool = False) -> Any:
    """Project a primary-key foreign key as a public id without loading or authorizing its target.

    Declare it where the containing row may disclose the reference whatever the
    reader may see of the target, for example ``company = public_id_field("company")``;
    ``actor_scoped_public_id`` in ``angee.graphql.relations`` redacts a reference
    to an unreadable target instead. ``nullable`` decides the GraphQL type; a
    class annotation may restate it but must agree. The resolver reads the loaded
    row's stored key, so a ``read__<field>`` gate that redacted the key reads as
    unset: declare a field-gated or optional key ``nullable=True``. A required
    projection of an unset key is an error. Schema build refuses two
    misdeclarations: a field that is not a forward foreign key to its target's
    primary key (only a primary-key value encodes as the target's public id), and
    an annotation that disagrees with ``nullable``.
    """

    def resolve(root: models.Model) -> PublicID | None:
        field = cast(models.ForeignKey[Any, Any], root._meta.get_field(field_name))
        value = field.value_from_object(root)
        return to_public_id(field.related_model, value) if nullable else require_public_id(field.related_model, value)

    resolve.__annotations__["return"] = PublicID | None if nullable else PublicID
    return strawberry_django.field(
        resolver=resolve, only=[field_name], extensions=[_PrimaryKeyReference(field_name, nullable)]
    )


class _PrimaryKeyReference(FieldExtension):
    """Refuse at schema build a ``public_id_field`` over anything but a primary-key foreign key."""

    def __init__(self, field_name: str, nullable: bool) -> None:
        self.field_name = field_name
        self.nullable = nullable

    def apply(self, field: StrawberryField) -> None:
        definition = cast(StrawberryDjangoField, field).origin_django_type
        if definition is None:
            raise ImproperlyConfigured(f"public_id_field({self.field_name!r}) belongs on a strawberry_django type.")
        model = definition.model
        relation = model._meta.get_field(self.field_name)
        label = f"{model._meta.label}.{self.field_name}"
        if not isinstance(relation, models.ForeignKey):
            raise ImproperlyConfigured(f"{label} must be a forward foreign key to project its public id.")
        if not relation.target_field.primary_key:
            raise ImproperlyConfigured(
                f"{label} must target its model's primary key to project a public id without loading it."
            )
        if isinstance(field.type, StrawberryOptional) is not self.nullable:
            raise ImproperlyConfigured(
                f"{label}: the {field.python_name!r} annotation disagrees with "
                f"public_id_field(nullable={self.nullable})."
            )


def optional_public_id(value: str | None) -> PublicID | None:
    """Wrap an optional already-resolved public id string as a GraphQL ID."""

    return None if value is None else PublicID(value)


def instance_for_id(
    model: type[_ModelT],
    value: Any,
    *,
    queryset: models.QuerySet[_ModelT] | None = None,
) -> _ModelT | None:
    """Return ``model`` row addressed by a GraphQL public id."""

    public_id = public_id_value(value)
    if public_id == "":
        return None
    return instance_from_public_id(model, public_id, queryset=queryset)


def require_instance_for_id(
    model: type[_ModelT],
    value: Any,
    *,
    queryset: models.QuerySet[_ModelT] | None = None,
    not_found: str | None = None,
) -> _ModelT:
    """Resolve within the supplied queryset or raise a typed validation refusal.

    ``not_found`` preserves a domain surface's established error wording. This
    helper never elevates; hidden and unknown rows have the same refusal when
    the caller supplies its authorized queryset. It is for required action and
    write targets. Nullable read roots use optional identity resolution and
    return null without errors for hidden, absent, or malformed identities.
    Action-specific authorization belongs to the action.
    """

    instance = instance_for_id(model, value, queryset=queryset)
    if instance is None:
        raise ValidationError(not_found or RECORD_NOT_FOUND_MESSAGE, code="not_found")
    return instance
