"""Deliver non-field write inputs to the model contributors that own them."""

from typing import Any

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models


class InputExtensionsMixin(models.Model):
    """Terminal for cooperative model write-input handlers."""

    class Meta:
        abstract = True

    @classmethod
    def pop_input_extensions(cls, values: dict[str, Any]) -> dict[str, Any]:
        """Take names Django cannot resolve as fields, leaving native inputs in place."""

        extensions = {}
        for name in tuple(values):
            try:
                cls._meta.get_field(name)
            except FieldDoesNotExist:
                extensions[name] = values.pop(name)
        return extensions

    def apply_input_extensions(self, **values: Any) -> None:
        """Reject unhandled inputs after contributors consume their keyword arguments."""

        if values:
            names = ", ".join(sorted(values))
            raise ImproperlyConfigured(f"{self._meta.label} has no owner for input extension values: {names}.")
