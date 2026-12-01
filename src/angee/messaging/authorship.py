"""The Message lock boundary for original authorship and its retained content."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from django.apps import apps
from django.db import models
from rebac import system_context

from angee.messaging.constants import ORIGINAL_AUTHOR_WRITE_REASON

PART_CONTENT_FIELDS = frozenset({
    "message", "message_id", "parent", "parent_id", "position", "type", "disposition",
    "role", "cid", "name", "fragment", "fragment_id", "file", "file_id",
})


_new_message: ContextVar[Any] = ContextVar("messaging_new_content", default=None)


@contextmanager
def _assemble_new_content(message_id: Any) -> Iterator[None]:
    """Mark an envelope being assembled in its initial insert transaction."""
    token = _new_message.set(message_id)
    try:
        yield
    finally:
        _new_message.reset(token)


def is_new_message_content(message_id: Any) -> bool:
    return message_id is not None and message_id == _new_message.get()


def lock_content_files(*, using: str, file_ids: Iterable[Any]) -> None:
    """Serialize carrier changes before taking their linked Message locks."""
    ids = {key for key in file_ids if key is not None}
    if ids:
        files = apps.get_model("storage", "File")._base_manager.using(using)
        list(files.filter(pk__in=ids).lock_if_supported(no_key=True).order_by("pk").values_list("pk", flat=True))


def invalidate_author_proof(
    *, using: str, message_ids: Iterable[Any], parent_ids: Iterable[Any] = (),
) -> None:
    """Clear current proof while holding the affected Message rows in key order."""
    ids = {key for key in message_ids if key is not None}
    parents = {key for key in parent_ids if key is not None}
    if parents:
        part = apps.get_model("messaging", "Part")
        ids.update(part._base_manager.using(using).filter(pk__in=parents).values_list("message_id", flat=True))
    if not ids:
        return
    message = apps.get_model("messaging", "Message")
    with system_context(reason=ORIGINAL_AUTHOR_WRITE_REASON):
        rows = message.system_queryset(lock=("self",)).using(using).filter(
            pk__in=ids, original_author__isnull=False,
        )
        proved = list(rows.order_by("pk").values_list("pk", flat=True))
        if proved:
            message.objects.using(using).filter(pk__in=proved).update(original_author=None)


def invalidate_removed_content(
    sender: type[models.Model],
    instance: models.Model,
    *,
    using: str,
    origin: models.Model | models.QuerySet | None = None,
    **kwargs: Any,
) -> None:
    """Clear proof for part deletion or a removed referent that nulls a Part FK."""
    label = (sender._meta.concrete_model or sender)._meta.label_lower
    if label == "messaging.part":
        if origin is not None:
            owner = origin.model if isinstance(origin, models.QuerySet) else type(origin)
            root = (owner._meta.concrete_model or owner)._meta.label_lower
            if root in {"messaging.message", "messaging.thread", "messaging.channel"}:
                return
        invalidate_author_proof(using=using, message_ids=(instance.serializable_value("message"),))
        return
    part = apps.get_model("messaging", "Part")
    relation = "fragment_id" if label == "messaging.fragment" else "file_id"
    if relation == "file_id":
        lock_content_files(using=using, file_ids=(instance.pk,))
    uses = part._base_manager.using(using).filter(**{relation: instance.pk})
    invalidate_author_proof(using=using, message_ids=uses.values_list("message_id", flat=True))
