"""Parties-specific statement row behavior."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from django.db import models

from angee.provenance.statements import (
    Statement,
    StatementsMixin,
)

if TYPE_CHECKING:
    from angee.parties.models import Party


class PartyAspectMixin(StatementsMixin):
    """Lock a Party's identity owner before its dependent aspect subject."""

    party: models.ForeignKey[Party]

    class Meta:
        abstract = True

    def statement_link_targets(self) -> tuple[models.Model, ...]:
        """An import link must name the aspect's persisted party."""

        model = type(self)
        return (model._base_manager.select_related(model.party.field.name).get(pk=self.pk).party,)

    def lock_subject(self, members: Mapping[str, Any] | None = None) -> Any:
        """Lock the owning Party before this dependent aspect subject."""

        self.party.lock_subject()
        return super().lock_subject(members)


class PartyStatementMixin(Statement):
    """Party stances break equal-trust ties toward the party with a human-given name."""

    statement_subject_model: type[Party]

    class Meta:
        abstract = True

    def tie_break(self) -> tuple[Any, ...]:
        return (not self.subject.has_real_name,)
