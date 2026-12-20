"""Register concrete field subclasses for Strawberry Django's exact-class lookup."""

from datetime import datetime
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db import models
from strawberry_django.fields.types import field_type_map

from angee.base.fields import ColorField, CreatedAtField, EmailField, FractionalRankField, ModelLabelField


def register_field_type(field_class: type[models.Field[Any, Any]], wire_type: type) -> None:
    """Allow addons to declare a scalar for their own field without replacing another mapping."""
    existing = field_type_map.setdefault(field_class, wire_type)
    if existing != wire_type:
        raise ImproperlyConfigured(f"{field_class} already maps to {existing!r}, cannot register {wire_type!r}.")


register_field_type(CreatedAtField, datetime)
register_field_type(FractionalRankField, float)
register_field_type(ColorField, str)
register_field_type(EmailField, str)
register_field_type(ModelLabelField, str)
