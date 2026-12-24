"""Frozen evidence facts, retained derivation links, and evidence readability."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, Self

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from pydantic import BaseModel, ConfigDict, JsonValue
from rebac import SubjectRef, to_subject_ref
from rebac.managers import RebacQuerySet
from rebac.resources import model_resource_type

from angee.base.models.base import AngeeModel
from angee.base.models.identity import instances_from_public_ids, public_id_for
from angee.base.permissions import reader_queryset, require_rebac_queryset
from angee.base.refs import generic_pointer_model
from angee.provenance.context import current_changeset

type ReferenceRole = Literal["subject", "input", "evidence", "asking"]
_AMBIENT_POLICY = object()


class ReferenceAdmissionDenied(PermissionDenied):
    """A reference was refused; an execution must discard its staged disclosures."""


@dataclass(frozen=True)
class ReferencePolicy:
    """Trusted reference permissions bound to one principal, never a reader grant.

    The workflow version supplies this value from its retained install map.
    Permission selection is repeated for each actor, with the canonical model's
    current allow-list and effective policy. No record instance selects policy.
    """

    principal: SubjectRef
    permissions: Mapping[str, str]

    def applies_to(self, actor: Any) -> bool:
        return actor is not None and to_subject_ref(actor) == self.principal

    def permission(self, model: type[models.Model], actor: Any, *, reference: bool, role: ReferenceRole) -> str:
        """Select a canonical permission; :meth:`queryset` enforces it on concrete views."""
        if role not in {"subject", "input", "evidence", "asking"}:
            raise ValidationError("Unknown reference role.")
        if not reference or not self.applies_to(actor):
            return "read"
        owner = generic_pointer_model(model)
        permission = self.permissions.get(owner._meta.label_lower)
        if permission is None:
            return "read"
        if not issubclass(owner, AngeeModel):
            raise ReferenceAdmissionDenied("The referenced model has no reference admission contract.")
        try:
            owner.validate_reference_permissions(permission)
        except ValidationError as error:
            raise ReferenceAdmissionDenied(str(error)) from error
        return permission

    def queryset[M: models.Model](self, model: type[M], actor: Any, *, role: ReferenceRole) -> RebacQuerySet[M]:
        """Admit canonical identities before exposing the requested concrete view.

        A same-named child permission cannot substitute for the owner's selected
        permission. Both scopes use native REBAC queries; the returned concrete
        query keeps its own access, default-manager filters and field redaction.
        """
        permission = self.permission(model, actor, reference=True, role=role)
        queryset = require_rebac_queryset(model, actor=actor).with_action(permission)
        owner = generic_pointer_model(model)
        if permission != "read" and owner is not model:
            canonical = require_rebac_queryset(owner, actor=actor).with_action(permission)
            queryset = queryset.filter(pk__in=canonical.values("pk"))
        return queryset


class ReferenceSource:
    """An attribution origin that supplies a trusted, principal-bound policy.

    This is a nominal contract on the origin, not a registry or a hook over
    caller-supplied records. Consumers still re-read every referenced row.
    """

    @property
    def reference_policy(self) -> ReferencePolicy | None:
        return None


def current_reference_policy() -> ReferencePolicy | None:
    """Use the existing changeset origin; an unrelated boundary grants nothing."""
    boundary = current_changeset()
    origin = boundary.origin if boundary is not None else None
    return origin.reference_policy if isinstance(origin, ReferenceSource) else None


class FactAuthority(StrEnum):
    """The closed provenance vocabulary of a frozen fact."""

    SOURCE = "source"
    CORRECTION = "correction"
    UNVERIFIED = "unverified"


class EvidenceFact(BaseModel):
    """A retained value and the authority asserted for it."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    pointer: str
    label: str
    value: JsonValue
    authority: FactAuthority


class EvidenceReference(BaseModel):
    """Frozen public identity of one origin record."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    model: str
    id: str
    pointer: str = ""

    @classmethod
    def of(cls, record: models.Model, *, pointer: str = "") -> Self:
        """Name a saved record by the model its generic pointers resolve to and its public id."""

        return cls.of_pk(type(record), record.pk, pointer=pointer)

    @classmethod
    def of_pk(cls, model: type[models.Model], pk: Any, *, pointer: str = "") -> Self:
        """Name the record of ``model`` with primary key ``pk`` as :meth:`of` does, without loading it."""

        pointer_model = generic_pointer_model(model)
        return cls(model=pointer_model._meta.label, id=public_id_for(pointer_model, pk), pointer=pointer)

    @property
    def named_record(self) -> tuple[str, str]:
        """The record this reference names: its model's label without case, and its public id.

        Two references name the same record when this is equal, however each
        writer cased the label. A ``pointer`` picks a part of that record and
        names no other, so it is left out. Ask whether references name the same
        record through this, never field by field.
        """

        return self.model.lower(), self.id


def _readable(
    refs: Sequence[EvidenceReference], actor: Any, *, permission: str, standing: bool,
    ignore_missing_models: bool = False,
    reference: bool = False, role: ReferenceRole = "evidence", policy: ReferencePolicy | None = None,
) -> dict[EvidenceReference, Any]:
    """Resolve the records ``actor`` holds ``permission`` on, one scoped query per model.

    An unknown model label fails fast unless a retained projection tolerates
    missing models. A model without a REBAC resource type has no standing
    permission: admission (``standing``)
    refuses it, display simply finds nothing readable there.
    Display without an explicit reader follows ambient scope. Admission always
    requires the named actor, even under system scope.
    """

    grouped: dict[str, list[EvidenceReference]] = {}
    for ref in refs:
        grouped.setdefault(ref.model.lower(), []).append(ref)
    resolved: dict[EvidenceReference, Any] = {}
    for label, labelled in sorted(grouped.items()):
        try:
            model = apps.get_model(label)
        except (LookupError, ValueError) as error:
            if ignore_missing_models:
                continue
            raise ValidationError({"context": "Unknown referenced model."}) from error
        if not model_resource_type(model):
            if standing:
                raise ReferenceAdmissionDenied("Referenced records require a standing permission.")
            continue
        ids = sorted({ref.id for ref in labelled})
        if reference and policy:
            queryset = policy.queryset(model, actor, role=role)
        else:
            queryset = require_rebac_queryset(model, actor=actor) if standing else reader_queryset(model, actor)
            queryset = queryset.with_action(permission)
        found = instances_from_public_ids(model, ids, queryset=queryset)
        resolved.update(
            (
                EvidenceReference(model=label, id=ref.id, pointer=ref.pointer),
                found[ref.id],
            )
            for ref in labelled
            if ref.id in found
        )
    return resolved


def readable_evidence(
    refs: Sequence[EvidenceReference],
    actor: Any,
    *,
    permission: str = "read",
    ignore_missing_models: bool = False,
) -> list[EvidenceReference]:
    """Return references the actor may read, optionally skipping retired models."""

    readable = _readable(
        refs, actor, permission=permission, standing=False, ignore_missing_models=ignore_missing_models,
    )
    return [
        ref
        for ref in refs
        if EvidenceReference(model=ref.model.lower(), id=ref.id, pointer=ref.pointer) in readable
    ]


def readable_evidence_records(
    refs: Sequence[EvidenceReference],
    actor: Any,
    *,
    permission: str = "read",
) -> list[tuple[EvidenceReference, models.Model]]:
    """Return readable references with their already batched records, in stored order."""

    readable = _readable(refs, actor, permission=permission, standing=False)
    result = []
    for ref in refs:
        normalized = EvidenceReference(model=ref.model.lower(), id=ref.id, pointer=ref.pointer)
        if record := readable.get(normalized):
            result.append((ref, record))
    return result


def readable_records(
    refs: Sequence[EvidenceReference],
    actors: Sequence[Any],
    *,
    permission: str = "read",
    reference: bool = False,
    role: ReferenceRole = "evidence",
    policy: ReferencePolicy | None | object = _AMBIENT_POLICY,
) -> list[Any]:
    """Re-read each reference under every participant's standing permission.

    Ordinary read remains the default. Explicit reference admission can use the
    trusted policy of the current attribution origin (or the starting version).
    Each actor is resolved independently; a human occupying another role keeps
    ordinary read. Returned rows are fresh, never the caller's instances, and
    retain the first occurrence order of the supplied references.
    """

    if not actors:
        raise ValidationError("Evidence admission requires a reader.")
    if reference and permission != "read":
        raise ValidationError("Reference admission cannot select an explicit permission.")
    if policy is _AMBIENT_POLICY:
        policy = current_reference_policy() if reference else None
    assert policy is None or isinstance(policy, ReferencePolicy)
    wanted = dict.fromkeys(
        EvidenceReference(model=ref.model.lower(), id=ref.id, pointer=ref.pointer)
        for ref in refs
    )
    records: dict[EvidenceReference, Any] = {}
    for actor in actors:
        records = _readable(
            refs, actor, permission=permission, standing=True, reference=reference, role=role, policy=policy,
        )
        if records.keys() != wanted.keys():
            raise ReferenceAdmissionDenied(
                "Every participant requires the declared permission on every referenced record."
            )
    return [records[ref] for ref in wanted]
