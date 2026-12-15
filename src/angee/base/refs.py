"""Identity and display values for references to Django records."""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import batched
from typing import Any, Self

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import models, router
from rebac import ActorLike, ObjectRef, anonymous_actor, generic_target, to_object_ref, to_subject_ref
from rebac.display import deliver, is_display_row
from rebac.field_backing import canonical_model
from rebac.field_visibility import mark_denied_fields, redacted_fields
from rebac.resources import model_resource_type

from angee.base.batching import query_batch_size
from angee.base.identity import public_id_for
from angee.base.lineage import concrete_child_models


@dataclass(frozen=True, slots=True)
class RecordRef:
    """A structural identity. The reader decides whether it may be disclosed."""

    model_label: str
    object_id: Any
    public_id: str
    resource_type: str

    @classmethod
    def from_instance(cls, instance: models.Model) -> Self:
        return cls.from_model(type(instance), instance.pk)

    @classmethod
    def from_model(cls, model: type[models.Model], object_id: Any) -> Self:
        return cls(model._meta.label, object_id, public_id_for(model, object_id), model_resource_type(model) or "")


def render_reference(model_label: str, record_id: str, *, readable_label: str | None = None) -> str:
    """Use the caller's readable label or fall back to the public identity."""
    return readable_label if readable_label is not None else f"{model_label} {record_id}"


def record_display_label(record: models.Model) -> str:
    """Use Django's string representation only for a readable record."""
    if is_display_row(record):
        reference = RecordRef.from_instance(record)
        return render_reference(reference.model_label, reference.public_id)
    return str(record)


def redacted_reference(
    model: type[models.Model], pk: Any, *, actor: ActorLike | None = None, using: str | None = None,
) -> models.Model:
    """Create a display row from its key with every other column already redacted."""
    shared_keys = {owner._meta.pk for owner in _pk_lineage(model)}
    fields = model._meta.concrete_fields
    row = model.from_db(
        using,
        [field.attname for field in fields],
        [pk if field in shared_keys else None for field in fields],
    )
    reader = to_subject_ref(actor) if actor is not None else anonymous_actor()
    deliver((row,), model=model, actor=reader, field_mode="redact")
    hidden = {field.name for field in fields if field not in shared_keys}
    mark_denied_fields(row, hidden - redacted_fields(row), mode="redact")
    return row


def record_view_refs(*records: RecordRef, using: str | None = None) -> tuple[RecordRef, ...]:
    """Include existing concrete specializations of the given record identities."""
    result = dict.fromkeys(records)
    selections: dict[type[models.Model], set[Any]] = defaultdict(set)
    for record in result:
        if not record.model_label or record.object_id is None:
            continue
        try:
            model = apps.get_model(record.model_label)
        except (LookupError, ValueError):
            continue
        pending = list(concrete_child_models(model))
        while pending:
            child = pending.pop()
            selections[child].add(record.object_id)
            pending.extend(concrete_child_models(child))
    for model in sorted(selections, key=lambda child: child._meta.label_lower):
        rows = model._base_manager.db_manager(using).order_by("pk").values_list("pk", flat=True)
        for keys in batched(selections[model], query_batch_size(rows)):
            result.update(dict.fromkeys(RecordRef.from_model(model, pk) for pk in rows.filter(pk__in=keys)))
    return tuple(result)


def generic_pointer_model(model: type[models.Model]) -> type[models.Model]:
    """Use REBAC's canonical table for typed rows and Django's table for other rows."""
    return canonical_model(model) or model._meta.concrete_model


def generic_pointer_target(record: models.Model) -> tuple[ContentType, Any]:
    """Return the values a canonical generic pointer stores for this record."""
    if canonical_model(type(record)) is not None:
        target = generic_target(record)
        return target.content_type, target.object_id
    if record.pk is None:
        raise ValueError(f"An unsaved {record._meta.label} has no primary key to reference.")
    alias = record._state.db or router.db_for_read(type(record), instance=record)
    return ContentType.objects.db_manager(alias).get_for_model(record), record.pk


def _pk_lineage(model: type[models.Model]) -> Iterator[type[models.Model]]:
    """Follow only Django parent links that share the row's primary key."""
    owner = model._meta.concrete_model
    while True:
        yield owner
        link = owner._meta.pk
        if not isinstance(link, models.OneToOneField) or not link.remote_field.parent_link:
            return
        owner = link.related_model


def canonical_link_path(model: type[models.Model]) -> tuple[str, ...]:
    """Return the Django relation path from this model to its canonical table."""
    canonical = canonical_model(model)
    if canonical is None:
        return ()
    path = []
    for owner in _pk_lineage(model):
        if owner is canonical:
            return tuple(path)
        path.append(owner._meta.pk.name)
    raise ValueError(f"{model._meta.label} does not share the key of {canonical._meta.label}.")


def ancestor_object_refs(record: models.Model) -> tuple[ObjectRef, ...]:
    """Return the record and its shared-key REBAC ancestor identities."""
    ref = to_object_ref(record)
    ancestors = {ref.resource_type: ref}
    for model in _pk_lineage(type(record)):
        resource_type = model_resource_type(model)
        if resource_type:
            ancestors.setdefault(resource_type, ObjectRef(resource_type, ref.resource_id))
    return tuple(ancestors.values())
