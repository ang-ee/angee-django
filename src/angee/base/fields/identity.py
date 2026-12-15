"""An opaque, queryable public name for an integer primary key."""

from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django_sqids import SqidsField


class SqidField(SqidsField):
    """Delegate projection and lookup to django-sqids. Require canonical wire IDs."""

    def __init__(self, real_field_name: str = "pk", *, prefix: str = "", **options: Any) -> None:
        self.declared_prefix = prefix
        super().__init__(real_field_name=real_field_name, prefix=prefix, **options)

    def contribute_to_class(self, cls: type[models.Model], name: str, private_only: bool = False) -> None:
        prefix = self.declared_prefix or getattr(cls, f"{name}_prefix", "")
        if not isinstance(prefix, str):
            raise ImproperlyConfigured(f"{cls.__name__}.{name}_prefix must be text.")
        self.prefix = f"{prefix.rstrip('_')}_" if prefix else ""
        super().contribute_to_class(cls, name)

    def deconstruct(self) -> tuple[str, str, Any, dict[str, Any]]:
        name, path, args, options = super().deconstruct()
        options.update(real_field_name=self.real_field_name, prefix=self.prefix)
        for attr in ("alphabet", "min_length"):
            if (value := getattr(self, attr)) is not None:
                options[attr] = value
        if self._explicit_sqids_instance is not None:
            options["sqids_instance"] = self._explicit_sqids_instance
        return name, path, args, options

    def from_db_value(self, value: Any, expression: Any, connection: Any) -> str | None:
        if value is None:
            return None
        return super().from_db_value(value, expression, connection)

    def public_id_from_value(self, value: Any) -> str:
        if value in (None, ""):
            return ""
        return self.from_db_value(int(value), None, None) or ""

    def public_id_to_value(self, public_id: Any) -> int | None:
        if not isinstance(public_id, str) or not public_id:
            return None
        try:
            number = super().get_prep_value(public_id)
            if number is None or self.public_id_from_value(number) != public_id:
                return None
        except (ValueError, OverflowError):
            return None
        return number
