"""Model write preflight using REBAC's candidate and save decisions.

The upstream candidate update and raising save APIs are tracked in
django-zed-rebac issues #147 and #146.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from django.db import models
from rebac import PermissionDenied, SubjectRef, check_new, proposed_forward_relationships, to_subject_ref
from rebac.backends import backend
from rebac.resources import model_resource_type
from rebac.schema import Definition
from rebac.schema.introspection import relation_dependencies


@dataclass(frozen=True, slots=True)
class CandidateRelationships:
    """The relations a row would carry for one action, as rebac's candidate preflight reads them.

    This adapter composes rebac's public field-backed candidate projection.
    A caller asks about a row that is not, or not yet, the stored one (an
    unsaved task's assignee, a retained history snapshot) and checks a subject
    against the relations its fields and ledger would give it.
    """

    resource_type: str
    definition: Definition
    required: frozenset[str]
    relationships: dict[str, tuple[SubjectRef, ...] | None]
    parents: tuple[CandidateRelationships, ...] = ()

    def allows(self, subject: Any, action: str, *, context: dict[str, Any] | None = None) -> bool:
        """Whether ``subject`` may perform ``action`` on the candidate these relations describe."""

        return all(parent.allows(subject, action, context=context) for parent in self.parents) and check_new(
            subject=to_subject_ref(subject), action=action, resource_type=self.resource_type,
            relationships=self.relationships, context=context,
        ).allowed


def candidate_relationships(instance: models.Model, action: str) -> CandidateRelationships | None:
    """Read the relations ``instance`` would carry for ``action``; ``None`` when its type has no definition."""

    resource_type = model_resource_type(type(instance))
    if resource_type is None:
        return None

    schema = backend().schema()
    definition = schema.get_definition(resource_type)
    if definition is None:
        return None
    required = frozenset(relation_dependencies(schema, resource_type, action))
    relationships = proposed_forward_relationships(instance, definition, required_relations=required)
    parents = []
    if action == "write":
        # A Django MTI save writes inherited columns on their owning tables too.
        # A child's root arrow otherwise reads the old persisted parent. Check
        # the proposed parent values as well, retaining the child's own gates.
        for parent in instance._meta.parents:
            proposed = parent(**{
                field.attname: getattr(instance, field.attname) for field in parent._meta.concrete_fields
            })
            proposed._state.db = instance._state.db
            if candidate := candidate_relationships(proposed, action):
                parents.append(candidate)
    return CandidateRelationships(resource_type, definition, required, relationships, tuple(parents))


def require_save_allowed(instance: models.Model, *, update_fields: Iterable[str] | None = None) -> None:
    """Refuse a save its REBAC gates deny, before anything validates or writes it.

    REBAC's ``check_save`` rehearses ``instance.save(update_fields=...)`` (the
    model's own ``save()``, then its gates) in a transaction it rolls back; a
    refused verdict raises ``PermissionDenied`` with the save's own denial text.
    A verb calls this before it validates the row, so a caller the save would
    refuse runs none of the row's field validators, ``clean()``, uniqueness or
    constraint checks.

    The rule's limit: validation a model performs in its own ``save()``,
    before the save gate, runs before the decision and answers the caller as
    it would from the save; a model that needs the guarantee moves that
    validation to ``clean()``. An unscoped instance (sudo, a system context)
    has no gate to ask, and a model without REBAC write gates no save to refuse.

    The raising form is REBAC's to own: it moves there with REBAC deciding a
    save before validating and writing it, which retires this rehearsal.
    """

    # This module loads before Django setup, and REBAC defines its mixins with its models.
    from rebac import RebacMixin, RebacTrackedMixin

    if not isinstance(instance, RebacTrackedMixin):
        return
    if isinstance(instance, RebacMixin) and instance.effective_actor()[1]:
        return
    verdict = instance.check_save(update_fields=update_fields)
    if not verdict.allowed:
        raise PermissionDenied(verdict.reason)
