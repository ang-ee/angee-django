"""Registry-backed implementation choices for the console."""

from __future__ import annotations

from dataclasses import asdict, replace
from functools import partial
from typing import Any, Self

import strawberry
from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from rebac import PermissionDenied
from strawberry.scalars import JSON
from strawberry.utils.str_converters import to_snake_case
from strawberry_django.auth.utils import get_current_user

from angee.base.conf import get_callable
from angee.base.fields import ImplClassField, ModelLabelField
from angee.base.implementations import ImplChoice as BaseImplChoice
from angee.base.implementations import impl_choices as registry_impl_choices
from angee.base.models.implementations import readable_impl_defaults
from angee.graphql.mixins import ImplementationChoicesMixin

IMPL_CHOICES_ADMISSION = "ANGEE_IMPL_CHOICES_ADMISSION"


@strawberry.type
class ImplChoice:
    """One selectable implementation with actor-visible defaults."""

    key: str
    label: str
    icon: str
    category: str
    defaults: JSON
    config_schema: JSON | None
    summary: str

    @classmethod
    def from_choice(cls, choice: BaseImplChoice, **extra: Any) -> Self:
        """Project registry metadata with optional subtype fields."""
        return cls(**asdict(choice), **extra)


def _model_for_label(label: str) -> type[models.Model]:
    """Accept a qualified model label or an unambiguous object name."""
    label = label.strip()
    if "." in label:
        return ModelLabelField.get_model(label)
    matches = [model for model in apps.get_models() if model._meta.object_name == label]
    if len(matches) != 1:
        raise ValidationError({"model": f"Unknown or ambiguous model {label!r}. Use app.Model."})
    return matches[0]


def impl_choices(model: str | type[models.Model], field: str) -> list[ImplChoice]:
    """Project the selector for a caller that has already authorized the read."""
    owner = _model_for_label(model) if isinstance(model, str) else model
    name = to_snake_case(field)
    try:
        selector = owner._meta.get_field(name)
    except FieldDoesNotExist as error:
        raise ValidationError({"field": str(error)}) from error
    if not isinstance(selector, ImplClassField) or selector.base_class is None:
        raise ValidationError({"field": f"{owner._meta.label}.{name} is not an active ImplClassField."})
    include = partial(owner.include_impl_choice, name) if issubclass(owner, ImplementationChoicesMixin) else None
    return [
        ImplChoice.from_choice(replace(choice, defaults=readable_impl_defaults(owner, choice.defaults)))
        for choice in registry_impl_choices(selector.base_class, include=include)
    ]


@strawberry.type
class ConsoleImplChoicesQuery:
    @strawberry.field
    def impl_choices(self, info: strawberry.Info, model: str, field: str) -> list[ImplChoice]:
        """Offer choices only to signed-in actors admitted by the host or the model."""
        actor = get_current_user(info)
        if not actor.is_authenticated:
            raise PermissionDenied("Authentication required.")
        owner = _model_for_label(model)
        admission = get_callable(IMPL_CHOICES_ADMISSION)
        if not (admission and admission(actor)) and not (
            issubclass(owner, ImplementationChoicesMixin) and owner.can_read_impl_choices(to_snake_case(field), actor)
        ):
            raise PermissionDenied("This actor may not choose an implementation.")
        return impl_choices(owner, field)
