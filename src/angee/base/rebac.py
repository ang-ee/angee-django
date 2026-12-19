"""Glue around ``django-zed-rebac``: declared schemas and public subject ids."""

from __future__ import annotations

from django.apps import AppConfig
from django.contrib.auth import get_user_model
from django.db import models
from rebac import SubjectRef, user_subject_type
from rebac.resources import model_for_resource_type, model_resource_type
from rebac.schema import Definition, Schema, parse_zed, resolve_schema_path

from angee.base.fields import SqidField


def declared_rebac_schema(app_config: AppConfig) -> Schema | None:
    """Return the app's parsed ``permissions.zed``, or ``None`` when it has none."""

    path = resolve_schema_path(app_config)
    return parse_zed(path.read_text(encoding="utf-8")) if path else None


def declared_rebac_definition(model: type[models.Model]) -> Definition | None:
    """Return the definition the model's own app declares for it, or ``None``."""

    resource_type = model_resource_type(model)
    schema = declared_rebac_schema(model._meta.app_config) if resource_type else None
    return schema.get_definition(resource_type) if schema else None


# REBAC stores a subject under its primary key (``auth/user:7``). Clients only
# ever see public ids (``auth/user:usr_Xk2...``). The two functions below sit on
# the API boundary so primary keys never cross it.


def _public_id_field(subject: SubjectRef) -> SqidField | None:
    """Return the public-id field of the subject's model; a wildcard or a table-less type has none."""

    if subject.subject_id in ("", "*"):
        return None
    # The user model is a subject whether or not it is also a permission-scoped resource.
    is_user = subject.subject_type == user_subject_type()
    model = get_user_model() if is_user else model_for_resource_type(subject.subject_type)
    field = getattr(model, "sqid", None)
    return field if isinstance(field, SqidField) else None


def canonical_subject_ref(value: str) -> SubjectRef:
    """Parse a subject a client sent and return it under its primary key.

    A subject already under its primary key is accepted as it is. Anything
    else raises ``ValueError``.
    """

    subject = SubjectRef.parse(value)
    field = _public_id_field(subject)
    if field is None:
        return subject
    pk = field.decode(subject.subject_id)
    if pk is None:
        try:
            pk = int(subject.subject_id)
        except ValueError:
            raise ValueError(f"Subject {value!r} has an invalid id.") from None
    return SubjectRef.of(subject.subject_type, str(pk), subject.optional_relation)


def public_subject_ref(subject: SubjectRef) -> SubjectRef:
    """Return a stored subject under its public id, ready to send to a client."""

    field = _public_id_field(subject)
    if field is None:
        return subject
    return SubjectRef.of(subject.subject_type, field.encode(int(subject.subject_id)), subject.optional_relation)
