"""Field types shared by Angee models."""

from __future__ import annotations

from typing import Any

from django.db import models
from django_choices_field import TextChoicesField
from django_sqids import SqidsField


class SqidField(SqidsField):
    """A public id encoded from the integer primary key, prefixed per model.

    The field is virtual: it adds no column. A model states only its prefix, as
    ``sqid_prefix = "nte_"``, and the one field inherited from ``SqidMixin``
    reads it when Django binds the field to the concrete class.
    """

    def contribute_to_class(self, cls: type[models.Model], name: str, private_only: bool = False) -> None:
        super().contribute_to_class(cls, name)
        self.prefix = getattr(cls, f"{name}_prefix", "") or self.prefix

    def from_db_value(self, value: Any, expression: Any, connection: Any, *args: Any) -> Any:
        """Pass NULL through: a nullable join selects this column for a missing row."""

        if value is None:
            return None
        return super().from_db_value(value, expression, connection, *args)


class StateField(TextChoicesField):
    """A finite state stored as text and read back as its ``TextChoices`` member.

    Declared as ``StateField(choices_enum=Note.Status, default=Note.Status.DRAFT)``.
    The enum is the one source of the allowed values, and state columns are
    indexed because lists filter and group by them.
    """

    def __init__(self, *, choices_enum: type[models.TextChoices] | None = None, **kwargs: Any) -> None:
        kwargs.setdefault("db_index", True)
        super().__init__(choices_enum=choices_enum, **kwargs)
