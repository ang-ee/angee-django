"""Frozen evidence facts, retained derivation links, and evidence readability."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Any, Self

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from pydantic import BaseModel, ConfigDict, JsonValue
from rebac.resources import model_resource_type

from angee.base.models.identity import instances_from_public_ids, public_id_for
from angee.base.permissions import reader_queryset, require_rebac_queryset
from angee.base.refs import generic_pointer_model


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

        pointer_model = generic_pointer_model(type(record))
        return cls(model=pointer_model._meta.label, id=public_id_for(pointer_model, record.pk), pointer=pointer)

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
    refs: Sequence[EvidenceReference], actor: Any, *,
    permission: str | Callable[[type[models.Model]], str], standing: bool,
    ignore_missing_models: bool = False,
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
                raise PermissionDenied("Referenced records require a standing permission.")
            continue
        ids = sorted({ref.id for ref in labelled})
        action = permission(model) if callable(permission) else permission
        queryset = require_rebac_queryset(model, actor=actor) if standing else reader_queryset(model, actor)
        found = instances_from_public_ids(
            model,
            ids,
            queryset=queryset.with_action(action),
        )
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
    permission: str | Callable[[type[models.Model]], str] = "read",
) -> list[Any]:
    """Admit references only when every actor holds ``permission`` on every record.

    A trusted owner may resolve the permission per referenced model. Bind any
    actor-specific policy before calling with that actor alone. References carry
    identity only; readers still use ordinary ``read`` projections.
    """

    if not actors:
        raise ValidationError("Evidence admission requires a reader.")
    wanted = {
        EvidenceReference(model=ref.model.lower(), id=ref.id, pointer=ref.pointer)
        for ref in refs
    }
    records: dict[EvidenceReference, Any] = {}
    for actor in actors:
        records = _readable(refs, actor, permission=permission, standing=True)
        if set(records) != wanted:
            raise PermissionDenied("Every participant requires the declared permission on every referenced record.")
    return [records[ref] for ref in sorted(wanted, key=lambda ref: (ref.model, ref.id, ref.pointer))]
