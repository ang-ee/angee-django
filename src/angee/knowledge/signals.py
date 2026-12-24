"""Knowledge-owned derived-index lifecycle receiver.

A page's outgoing wikilinks are rebuilt from its markdown body on every
body save, so the backlinks panel is a SQL query over rows, not a body scan.
Target creation, renaming and trash changes refresh the affected incoming links.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.apps import apps
from django.db.models import Model
from django.db.models.signals import post_save

from angee.base.changes import bulk_updated

_MARKDOWN_LABEL = "knowledge.markdownpage"


def send_created_batch(
    *, sender: type[Model], instances: Iterable[Model], using: str,
) -> None:
    """Send every native creation event, carrying the immutable persisted batch.

    Batch-aware observers act on its final send; all ordinary receivers still
    receive each instance. Callers finish initialization and actor binding first.
    """

    rows = tuple(instances)
    for instance in rows:
        post_save.send(
            sender=sender, instance=instance, created=True, raw=False, using=using,
            update_fields=None, created_batch=rows, knowledge_backlinks_rebuilt=True,
        )


def connect() -> None:
    """Wire knowledge-owned receivers after app population."""

    # Django sends a save only for the class saved, so the MTI child MarkdownPage needs its own receivers.
    for page_model in (apps.get_model("knowledge", "Page"), apps.get_model(_MARKDOWN_LABEL)):
        post_save.connect(rebuild_backlinks, sender=page_model, dispatch_uid="angee.knowledge.backlinks")
        bulk_updated.connect(refresh_bulk_targets, sender=page_model, dispatch_uid="angee.knowledge.backlinks.bulk")


def rebuild_backlinks(
    sender: type[Any],
    instance: Any,
    using: str,
    raw: bool = False,
    update_fields: Iterable[str] | None = None,
    knowledge_backlinks_rebuilt: bool = False,
    **_: Any,
) -> None:
    """Keep outgoing links and incoming target resolution current after saves."""

    if raw or knowledge_backlinks_rebuilt or instance._meta.label_lower not in {_MARKDOWN_LABEL, "knowledge.page"}:
        return
    link_model = apps.get_model(instance._meta.app_label, "Link")
    if instance._meta.label_lower == _MARKDOWN_LABEL and (update_fields is None or "body" in update_fields):
        link_model._default_manager.db_manager(using).rebuild_for(instance)
    if update_fields is None or {"title", "is_trashed"}.intersection(update_fields):
        link_model._default_manager.db_manager(using).refresh_targets((instance,))


def refresh_bulk_targets(
    sender: type[Any], instances: Iterable[Any], update_fields: Iterable[str], **_: Any,
) -> None:
    """Bulk trash/restore uses the same index owner as individual target saves."""

    if (sender._meta.label_lower in {_MARKDOWN_LABEL, "knowledge.page"}
            and {"title", "is_trashed"}.intersection(update_fields)):
        apps.get_model("knowledge", "Link").objects.refresh_targets(instances)
