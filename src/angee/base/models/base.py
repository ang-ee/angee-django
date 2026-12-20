from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any, ClassVar, Self

from django.db import models
from django_compose.models import Composable
from rebac import ObjectRef, RebacMixin

from angee.base.managers import AngeeManager
from angee.base.models.identity import SqidMixin, actor_user_id
from angee.base.models.inputs import InputExtensionsMixin
from angee.base.models.timestamps import TimestampMixin


class AngeeModel(InputExtensionsMixin, TimestampMixin, RebacMixin, Composable):
    """A permission-scoped record.

    Reads go through ``objects`` and return only rows the acting user may read.
    Saves and deletes are checked against the model's ``permissions.zed``
    definition, named by ``Meta.rebac_resource_type``.
    """

    objects: ClassVar[AngeeManager[Self]] = AngeeManager()

    class Meta:
        abstract = True

    change_batch_targets: ClassVar[Callable[..., Iterable[models.Model]] | None] = None
    """Optional classmethod selecting full-update targets for an explicit bulk publication."""

    owned_relations: ClassVar[tuple[str, ...]] = ()
    """Reverse foreign-key collections whose rows are parts of this record."""

    @classmethod
    def retained_reference_exists(cls, lookup: Mapping[str, Any]) -> bool:
        """Override for a historical representation retaining a reference."""
        return False

    def retained(self) -> bool:
        """Keep a redirect while evidence or an access grant still names this record."""
        from angee.base.models.merge_references import named_in_relationships, references

        return named_in_relationships(self) or any(ref.retains(self) for ref in references(type(self)))

    def lock_for_delete(self, *, queryset: models.QuerySet | None = None) -> Self | None:
        """Allow owners to acquire domain locks before the final row lock."""
        if queryset is None:
            queryset = type(self)._base_manager.using(self._state.db)
        return queryset.select_for_update().filter(pk=self.pk).first()

    def change_read_resource(self) -> ObjectRef | None:
        """Override the resource governing change visibility. By default the row governs itself."""

        return None

    def change_related_records(self) -> tuple[object, ...]:
        """Return references to other records invalidated by this change."""

        return ()

    def acting_user_id(self) -> Any | None:
        """Return the primary key of the user acting on this row, or ``None``.

        The actor pinned on the instance wins over the request's actor. An
        anonymous or non-user actor has no user id.
        """

        return actor_user_id(self.actor())


class AngeeDataModel(SqidMixin, AngeeModel):
    """A record exposed through the API: it also carries a public id."""

    class Meta:
        abstract = True
