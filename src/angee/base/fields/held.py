"""Let an unchanged legacy value survive a tightened column rule."""

from typing import Any, Protocol, runtime_checkable

from django.db import models


@runtime_checkable
class LoadedValues(Protocol):
    """A row that remembers the values its held-value columns were loaded with."""

    def loaded_value(self, field: models.Field) -> Any:
        """Return a loaded value, or None when no value was loaded."""
        ...


class HeldValueMixin(models.Field):
    """Apply an owner's current write rule without revalidating unchanged legacy data."""

    def refuses(self, value: Any) -> bool:
        """Return whether the field's write rule refuses a value."""
        raise NotImplementedError(f"{type(self).__name__} declares the values its write rule refuses.")

    def holds(self, instance: models.Model, value: Any) -> bool:
        """A refused value is held if a saved row was loaded with it or still stores it."""
        if instance._state.adding or instance.pk is None or not self.refuses(value):
            return False
        if isinstance(instance, LoadedValues):
            loaded = instance.loaded_value(self)
            if loaded is not None:
                return bool(value == loaded)
        rows = type(instance)._base_manager.using(instance._state.db)
        stored = rows.filter(pk=instance.pk).values_list(self.attname, flat=True).first()
        return stored is not None and stored == value

    def clean(self, value: Any, model_instance: models.Model | None) -> Any:
        if model_instance is not None and self.holds(model_instance, value):
            return value
        return super().clean(value, model_instance)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        value = super().pre_save(model_instance, add)
        if add or hasattr(value, "resolve_expression") or hasattr(value, "as_sql"):
            return value
        if self.holds(model_instance, value):
            # A stale row may hold a formerly persisted value. Preserve the column as it stands.
            return models.F(self.attname)
        return value
