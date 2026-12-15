"""Convert transport identities at the boundary with REBAC."""

from typing import Any

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from rebac import SubjectRef
from rebac.resources import model_for_resource_type

from angee.base.fields.identity import SqidField


def public_data_id_field(model: type[models.Model]) -> SqidField | None:
    try:
        field = model._meta.get_field("sqid")
    except FieldDoesNotExist:
        return None
    return field if isinstance(field, SqidField) else None


def public_id_for(model: type[models.Model], pk: Any) -> str:
    if pk in (None, ""):
        return ""
    field = public_data_id_field(model)
    return field.public_id_from_value(pk) if field else str(pk)


def primary_key(model: type[models.Model], value: str) -> Any:
    """Resolve a public ID to its native key or return None for malformed input."""
    if not value:
        return None
    if field := public_data_id_field(model):
        return field.public_id_to_value(value)
    try:
        return model._meta.pk.to_python(value)
    except (ValidationError, TypeError, ValueError, OverflowError):
        return None


def _subject_field(subject: SubjectRef) -> SqidField | None:
    if subject.subject_id in {"", "*"}:
        return None
    model = model_for_resource_type(subject.subject_type)
    return public_data_id_field(model) if model and model._meta.managed else None


def canonical_subject_ref(value: str) -> SubjectRef:
    subject = SubjectRef.parse(value)
    field = _subject_field(subject)
    if field is None:
        return subject
    pk = field.public_id_to_value(subject.subject_id)
    if pk is None:
        raise ValueError("Invalid public subject identifier.")
    return SubjectRef.of(subject.subject_type, str(pk), subject.optional_relation)


def public_subject_ref(subject: SubjectRef) -> SubjectRef:
    field = _subject_field(subject)
    if field is None:
        return subject
    return SubjectRef.of(
        subject.subject_type, field.public_id_from_value(subject.subject_id), subject.optional_relation,
    )
