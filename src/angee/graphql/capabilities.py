"""Typed permission answers composed from REBAC's native query scopes."""

from __future__ import annotations

from collections.abc import Iterable
from enum import Enum
from functools import cache, partial
from types import GenericAlias
from typing import Any, cast

import strawberry
import strawberry_django
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from rebac import current_actor
from rebac import permission_expression as native_permission_expression
from rebac.relation_loading import relation_actor
from strawberry.extensions import FieldExtension
from strawberry.types.field import StrawberryField
from strawberry_django.fields.field import StrawberryDjangoField

from angee.base.models.homed import HomedModelMixin
from angee.base.permissions import declared_rebac_definition, require_rebac_queryset

_ACTOR = "_angee_permission_actor"


def permission_annotations(model: type[models.Model], names: Iterable[str]) -> dict[str, Any]:
    """Batch named permission answers in the list query through native SQL scopes.

    Strawberry fields add these as optimizer hints. Authored collection resolvers
    can use the same annotations before materializing rows for held_permissions.
    No result cache outlives the returned rows, and the actor stamp prevents reuse
    of a projection under another identity.
    """

    actor = current_actor()
    annotations: dict[str, Any] = {_ACTOR: models.Value(str(actor))}
    for name in names:
        annotations[f"_angee_permission_{name}"] = _permission_annotation(model, name)
        annotations[f"_angee_permission_owner_{name}"] = models.Value(model._meta.label_lower)
    return annotations


def held_permissions(
    record: models.Model, names: Iterable[str], *, model: type[models.Model] | None = None,
) -> frozenset[str]:
    """Return declared permission names held by the ambient actor on this row.

    List projections reuse SQL annotations; single records use the same
    annotations on a one-row queryset read through the actor's own scope, so a
    row the actor cannot read holds nothing. Neither instance-local nor ambient
    elevation grants a capability. Without an actor no capabilities are granted.
    ``model`` may name an MTI ancestor owning the requested permission; its row
    shares the record's primary key.
    """

    actor = current_actor()
    if actor is None:
        return frozenset()
    owner = _permission_model(type(record), model)
    names = tuple(names)
    values = record.__dict__
    if values.get(_ACTOR) != str(actor) or any(
        f"_angee_permission_{name}" not in values
        or values.get(f"_angee_permission_owner_{name}", record._meta.label_lower) != owner._meta.label_lower
        for name in names
    ):
        annotations = permission_annotations(owner, names)
        values = (
            require_rebac_queryset(owner, actor=actor)
            .filter(pk=record.pk).scoped().annotate(**annotations).values(*annotations).first()
            or {}
        )
    return frozenset(name for name in names if values.get(f"_angee_permission_{name}"))


@cache
def permission_enum(names: tuple[str, ...]) -> Any:
    """Return the GraphQL enum of the Zed permission names ``names``, in their order.

    Values on the wire keep their zed spelling. The type is named after its
    members, so one name tuple is one type wherever a schema declares it; a
    projection of a composed set (an open set of account actions) gets the
    composition's own type. It validates nothing: ``permissions_field``
    validates its names at schema build, and a composed set's owner validates
    its own, as IAM's ``angee.iam.E005`` does.
    """

    # Lengths preserve name boundaries even when a permission contains underscores.
    enum_name = "Permissions_" + "_".join(f"{len(name)}_{name}" for name in names)
    return strawberry.enum(cast(Any, Enum(enum_name, {name: name for name in names})))


class PermissionsExtension(FieldExtension):
    """Add native permission projections to a computed field's optimizer hints."""

    def __init__(self, names: tuple[str, ...], *, model: type[models.Model] | None = None) -> None:
        self.names = names
        self.model = model

    def apply(self, field: StrawberryField) -> None:
        django_field = cast(StrawberryDjangoField, field)
        django_definition = django_field.origin_django_type
        if django_definition is None:
            raise ImproperlyConfigured("Permission projections require a strawberry_django field.")
        model = _permission_model(django_definition.model, self.model)
        definition = declared_rebac_definition(model)
        declared = {permission.name for permission in definition.permissions} if definition is not None else set()
        if unknown := set(self.names) - declared:
            raise ImproperlyConfigured(
                f"{model._meta.label} declares unknown permissions: {', '.join(sorted(unknown))}"
            )
        django_field.store.annotate.update(
            {
                _ACTOR: lambda info: models.Value(str(current_actor())),
                **{f"_angee_permission_{name}": partial(_permission_annotation, model, name) for name in self.names},
                **{f"_angee_permission_owner_{name}": models.Value(model._meta.label_lower) for name in self.names},
            }
        )


def _permission_model(model: type[models.Model], owner: type[models.Model] | None) -> type[models.Model]:
    """Require a permission owner on the record's concrete MTI parent chain."""

    if owner is None or owner is model:
        return model
    if owner not in model._meta.get_parent_list():
        raise ImproperlyConfigured(f"{owner._meta.label} is not an MTI ancestor of {model._meta.label}.")
    return owner


def _permission_annotation(model: type[models.Model], name: str, info: Any = None) -> Any:
    """Project ``name`` for the ambient actor the projection is stamped with.

    The actor is ``current_actor()`` even inside ``system_context``: elevation grants
    no capability, and the actor's own rights stay its own.
    """
    del info
    return _actor_permission(model, name, current_actor())


def permission_expression(queryset: models.QuerySet[Any], name: str) -> models.Expression:
    """Project one permission per row for the target queryset's actor.

    This is viewer-identity policy, not a relation read: elevation grants no
    capability without a viewer. REBAC's native projection decides it inside the row query; a queryset
    without an actor holds nothing, as does an unpinned queryset inside
    ``system_context``, whose relation actor REBAC leaves unset.
    """
    return _actor_permission(queryset.model, name, queryset.actor() or relation_actor(queryset))


def _actor_permission(model: type[models.Model], name: str, actor: Any) -> models.Expression:
    if actor is None:
        return models.Value(False)
    if issubclass(model, HomedModelMixin) and name in model.homed_permissions:
        rows = model._default_manager.filter(pk=models.OuterRef("pk")).through_home(actor=actor, permission=name)
        return models.Exists(rows)
    return native_permission_expression(model, name, actor=actor)


def permissions_field(names: Iterable[str]) -> Any:
    """Declare a typed ``permissions`` field, validating zed names at schema build.

    Example: ``permissions = permissions_field(("write", "share"))`` on a
    strawberry-django type. Enum values on the wire keep their zed spelling.
    """

    names = tuple(sorted(set(names)))
    if not names:
        raise ImproperlyConfigured("A permissions field must declare at least one permission.")
    enum = permission_enum(names)

    def resolve(root: models.Model) -> Any:
        held = held_permissions(root, names)
        return [enum(name) for name in names if name in held]

    resolve.__annotations__["return"] = GenericAlias(list, (enum,))
    return strawberry_django.field(resolver=resolve, extensions=[PermissionsExtension(names)])
