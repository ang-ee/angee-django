"""Fields for diagnostic text, registered Django model labels and hex colors."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models

from angee.base.serialization import strip_null_bytes
from angee.base.validators import HEX_COLOR_VALIDATOR


class DiagnosticTextField(models.TextField):
    """Strip NUL characters and cap diagnostic text before storage."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        limit = kwargs.setdefault("max_length", 8192)
        if not isinstance(limit, int) or limit < 1:
            raise ValueError("DiagnosticTextField requires a positive max_length.")
        super().__init__(*args, **kwargs)

    def get_prep_value(self, value: Any) -> Any:
        text = super().get_prep_value(value)
        if text is None:
            return None
        return strip_null_bytes(text)[:self.max_length]

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        value = super().pre_save(model_instance, add)
        if hasattr(value, "resolve_expression"):
            return value
        prepared = self.get_prep_value(value)
        setattr(model_instance, self.attname, prepared)
        return prepared


class ModelLabelField(models.CharField):
    """Persist Django's canonical app_label.ModelName and use the model picker."""

    angee_widget = "modelLabel"

    @staticmethod
    def get_model(value: str) -> type[models.Model]:
        """Find a registered model or raise ValueError with the supplied label."""
        try:
            return apps.get_model(value)
        except (LookupError, ValueError) as error:
            raise ValueError(f"Unknown model label {value!r}.") from error

    @classmethod
    def normalize(cls, value: str) -> str:
        """Return the registry's spelling, with Django errors for unknown labels."""
        if not value:
            return ""
        try:
            return cls.get_model(value)._meta.label
        except ValueError as error:
            raise ValidationError(str(error)) from error

    def get_prep_value(self, value: Any) -> Any:
        text = super().get_prep_value(value)
        if isinstance(text, str):
            try:
                return self.normalize(text)
            except ValidationError:
                # Substring lookups also prepare their operands through the field.
                pass
        return text

    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        if isinstance(value, str):
            value = self.normalize(value)
        return super().get_db_prep_save(value, connection)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        value = super().pre_save(model_instance, add)
        if (value is None and self.null) or hasattr(value, "resolve_expression"):
            return value
        label = self.normalize(value)
        setattr(model_instance, self.attname, label)
        return label


class ColorField(models.CharField):
    """Persist #rrggbb text selected through the shared color widget."""

    angee_widget = "color"
    default_validators = [HEX_COLOR_VALIDATOR]
    _hex_length = 7

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("max_length", self._hex_length)
        super().__init__(*args, **kwargs)

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        name, path, args, kwargs = super().deconstruct()
        if kwargs.get("max_length") == self._hex_length:
            kwargs.pop("max_length")
        return name, path, args, kwargs
