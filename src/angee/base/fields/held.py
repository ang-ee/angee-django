"""A column whose write rule refuses values a stored row may already hold, which an update keeps."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from django.db import models


@runtime_checkable
class LoadedValues(Protocol):
    """A row that remembers the values its held-value columns were loaded with (``ImplDefaultsMixin``)."""

    def loaded_value(self, field: models.Field) -> Any:
        """The value ``field`` held when the row was loaded, or ``None`` when it was not loaded."""
        ...


class HeldValueMixin(models.Field):
    """Keep a value the column's write rule refuses, on the row that already stores it.

    A rule that tightens (a registry that retires a key, a credential format that
    narrows) leaves stored rows holding values it now refuses. Such a row still
    saves its other fields: ``full_clean`` and a save that leave the column as it
    is do not judge it again (:meth:`holds`), and the update writes the column as
    itself (:meth:`pre_save`), so a stale read never writes the value back over
    one changed since. Writing a refused value the row does not hold, an insert,
    ``QuerySet.update`` and ``bulk_update`` are judged as any write is. The field
    declares its rule in :meth:`refuses`.

    A history copy records the value its live row stored: its owner turns
    :attr:`checks_writes` off, so the copy writes a value the rule now refuses.
    """

    checks_writes = True
    """Whether a write is judged by the column's rule; a history copy's owner turns it off."""

    def refuses(self, value: Any) -> bool:
        """Whether the column's write rule refuses ``value``; the field declares it."""

        raise NotImplementedError(f"{type(self).__name__} declares the values its write rule refuses.")

    def holds(self, instance: models.Model, value: Any) -> bool:
        """Whether ``instance``, a stored row, holds ``value``, one :meth:`refuses`, so an update keeps it.

        A row that remembers the values it was loaded with (:class:`LoadedValues`)
        answers from them, reading nothing: the value an update not changing it
        keeps, even once another save has moved the stored row, as the update then
        writes the column as itself. Any other row reads the column as it stands,
        structurally (the model's ``_base_manager``, unscoped and unaudited). A new
        row holds nothing.
        """

        if instance._state.adding or instance.pk is None or not self.refuses(value):
            return False
        held = self.held_value(instance)
        return held is not None and bool(held == value)

    def held_value(self, instance: models.Model) -> Any:
        """The value ``instance``'s stored row holds in this column; ``None`` for no row or an empty column.

        A row that remembers the values it was loaded with (:class:`LoadedValues`)
        answers from them, reading nothing; any other row reads the column as it
        stands, structurally (the model's ``_base_manager``, unscoped and unaudited).
        """

        if isinstance(instance, LoadedValues) and (loaded := instance.loaded_value(self)) is not None:
            return loaded
        return (
            type(instance)._base_manager.using(instance._state.db).filter(pk=instance.pk)
            .values_list(self.attname, flat=True).first()
        )

    def clean(self, value: Any, model_instance: models.Model | None) -> Any:
        """Clean ``value`` as input, except one the rule refuses that the stored row holds (:meth:`holds`)."""

        if model_instance is not None and self.holds(model_instance, value):
            return value
        return super().clean(value, model_instance)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Write a held value back as the column itself, on an update of the row holding it."""

        value = super().pre_save(model_instance, add)
        if not add and not hasattr(value, "as_sql") and self.holds(model_instance, value):
            return models.F(self.attname)
        return value
