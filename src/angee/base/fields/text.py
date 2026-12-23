"""Text, model-label and colour field value contracts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models

from angee.base.fields.held import HeldValueMixin
from angee.base.serialization import strip_null_bytes
from angee.base.validators import HEX_COLOR_VALIDATOR


class DiagnosticTextField(models.TextField):
    """Store bounded diagnostic text without database-invalid NUL characters."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        max_length = kwargs.setdefault("max_length", 8192)
        if not isinstance(max_length, int) or max_length < 1:
            raise ValueError("DiagnosticTextField requires a positive max_length.")
        super().__init__(*args, **kwargs)

    def get_prep_value(self, value: Any) -> Any:
        value = super().get_prep_value(value)
        return strip_null_bytes(value)[: self.max_length] if isinstance(value, str) else value

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        value = self.get_prep_value(super().pre_save(model_instance, add))
        setattr(model_instance, self.attname, value)
        return value


class ModelLabelField(HeldValueMixin, models.CharField):
    """Store Django's canonical ``app_label.ModelName`` for a configured model.

    Every write stores a label an installed model has, canonically spelled. A
    stored row whose model is no longer installed (its addon was removed) keeps
    the label through a save that leaves it, and its history copy records it
    (``HeldValueMixin``, :meth:`refuses`); setting or changing the label, an
    insert and ``QuerySet.update`` still refuse it.

    Resource metadata classifies the column to the shared ``modelLabel`` picker, so
    owners place the field and never name the widget.
    """

    angee_widget = "modelLabel"

    @staticmethod
    def get_model(value: str) -> type[models.Model]:
        """Return the configured model a label names; ``ValueError`` when none does."""

        try:
            return apps.get_model(value)
        except (LookupError, ValueError) as error:
            raise ValueError(f"Unknown model label {value!r}.") from error

    @classmethod
    def normalize(cls, value: str) -> str:
        if not value:
            return ""
        try:
            return cls.get_model(value)._meta.label
        except ValueError as error:
            raise ValidationError(str(error)) from error

    def refuses(self, value: Any) -> bool:
        """Whether ``value`` is a label no installed model has (``HeldValueMixin``)."""

        if not isinstance(value, str):
            return False
        try:
            self.normalize(value)
        except ValidationError:
            return True
        return False

    def written(self, value: Any) -> Any:
        """The label a write stores: canonically spelled, or, on a history copy, as its row stored it."""

        if not isinstance(value, str):
            return value
        try:
            return self.normalize(value)
        except ValidationError:
            if self.checks_writes:
                raise
            return value

    def get_prep_value(self, value: Any) -> Any:
        value = super().get_prep_value(value)
        if isinstance(value, str):
            try:
                return self.normalize(value)
            except ValidationError:
                # Django also passes substring operands through field prep.
                return value
        return value

    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        return super().get_db_prep_save(self.written(value), connection)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Store the canonical label; an update keeping a held label writes the column as itself."""

        value = super().pre_save(model_instance, add)
        if hasattr(value, "as_sql"):
            return value
        value = self.written(value)
        setattr(model_instance, self.attname, value)
        return value


class ColorField(models.CharField):
    """A ``#rrggbb`` colour column, chosen with the shared colour widget.

    Declared natively, e.g. ``ColorField(blank=True, default="")``; ``max_length``
    defaults to the seven characters of a hex colour. Blank means "no colour".
    Resource metadata classifies the column to the ``color`` widget, so owners
    place the field and never name the widget.
    """

    angee_widget = "color"
    default_validators = [HEX_COLOR_VALIDATOR]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("max_length", 7)
        super().__init__(*args, **kwargs)

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        name, path, args, kwargs = super().deconstruct()
        if kwargs.get("max_length") == 7:
            del kwargs["max_length"]
        return name, path, args, kwargs
