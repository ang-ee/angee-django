"""Native migration preparation and commit-deferred passage indexing."""

from __future__ import annotations

from collections import defaultdict
from functools import partial
from typing import TYPE_CHECKING, Any

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, models, transaction
from django.db.models.signals import pre_delete, pre_save
from rebac import system_context

from angee.base.querysets import by_key
from angee.base.signals import ModelChange, change_published, changes_muted, connect_observers
from angee.jobs.enqueue import enqueue_task
from angee.knowledge_graph_pgvector.checks import require_database
from angee.knowledge_graph_pgvector.constants import EMBED_SOURCE_TASK, RECONCILE_SECONDS, RECONCILE_TASK
from angee.knowledge_graph_pgvector.models import SearchSelection
from angee.knowledge_graph_pgvector.sources import SearchSourceMixin, SourceKey, source_models
from angee.messaging.managers import PartQuerySet

if TYPE_CHECKING:
    from angee.messaging.models import Part


def prepare_vector_extension(sender: Any, using: str, **kwargs: Any) -> None:
    """Prepare vector storage and the trigram extension used by retained migrations.

    This native pre_migrate receiver is the single extension owner.
    A preinstalled extension needs no elevated role; a missing extension needs
    the server package and creation privileges. SQLite remains a no-op here.
    """

    connection = connections[using]
    if connection.vendor != "postgresql":
        return
    for extension in ("vector", "pg_trgm"):
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"CREATE EXTENSION IF NOT EXISTS {connection.ops.quote_name(extension)}")
        except DatabaseError as error:
            raise ImproperlyConfigured(
                f"Cannot prepare PostgreSQL extension '{extension}'. Install the extension on the server and grant "
                f"extension-creation privileges, or have an administrator CREATE EXTENSION {extension} before migrate."
            ) from error


def connect() -> None:
    """Observe source views, their write parents, selection owners and native Parts."""

    models = tuple(apps.get_models())
    namespaces: dict[str, set[str]] = defaultdict(set)
    for label, source in source_models().items():
        citation = apps.get_model(source.search_source.citation_model)
        watched = source.search_watches()
        for sender in models:
            if sender is citation or issubclass(sender, source):
                connect_observers(sender, include_parents=sender is source)
                change_published.connect(
                    partial(observe_source_change, label=label, watched=watched),
                    sender=sender,
                    weak=False,
                    dispatch_uid=("knowledge_graph_pgvector.source_change", label),
                )
        if source.search_namespace_model != label:
            namespaces[source.search_namespace_model].update(source.search_namespace_watches())

    for label, fields in namespaces.items():
        namespace = apps.get_model(label)
        if not issubclass(namespace, SearchSelection):
            raise ImproperlyConfigured(f"{label} does not declare a passage search selection.")
        watched = frozenset(fields)
        for sender in models:
            if issubclass(sender, namespace):
                connect_observers(sender, include_parents=sender is namespace)
                change_published.connect(
                    partial(observe_namespace_change, label=label, watched=watched),
                    sender=sender,
                    weak=False,
                    dispatch_uid=("knowledge_graph_pgvector.namespace_change", label),
                )

    part = apps.get_model("messaging", "Part")
    connect_observers(part)
    pre_save.connect(
        remember_previous_message,
        sender=part,
        weak=False,
        dispatch_uid="knowledge_graph_pgvector.previous_message",
    )
    pre_delete.connect(
        remove_channel_passages,
        sender=apps.get_model("messaging", "Channel"),
        weak=False,
        dispatch_uid="knowledge_graph_pgvector.channel_deleted",
    )
    change_published.connect(
        observe_part_change, sender=part, weak=False, dispatch_uid="knowledge_graph_pgvector.part_change"
    )


def remove_channel_passages(sender: Any, instance: Any, using: str, **kwargs: Any) -> None:
    """A channel delete detaches Messages; their namespace evidence must die in place."""

    namespace = SourceKey(sender._meta.label_lower, instance.pk)
    with system_context(reason="knowledge_graph_pgvector.channel_deleted"):
        apps.get_model("knowledge_graph_pgvector", "Passage").objects.using(using).filter(
            namespace_content_type_id=namespace.content_type(using).pk,
            namespace_id=namespace.pk,
        ).delete()


def remember_previous_message(
    sender: type[Part], instance: Part, using: str, raw: bool, update_fields: frozenset[str] | None,
    **kwargs: object,
) -> None:
    """Django's saved-row observation carries only the new Part parent."""

    if raw or changes_muted() or instance._state.adding or not instance.pk:
        return
    if update_fields is not None and not {"message", "message_id"}.intersection(update_fields):
        return
    previous = sender._base_manager.using(using).filter(pk=instance.pk).values_list("message_id", flat=True).first()
    if previous is not None and previous != instance.message_id:
        instance.__dict__["_search_previous_message_id"] = previous


class _CommitWork:
    def __init__(self, using: str, sent: set[tuple[str, SourceKey]]) -> None:
        self.__qualname__ = "knowledge_graph_pgvector.enqueue_committed_work"
        self.using = using
        self.sent = sent
        self.work: set[tuple[str, SourceKey]] = set()

    def __call__(self) -> None:
        pending = sorted(self.work - self.sent)
        if not pending:
            return
        try:
            require_database(self.using)
        except ImproperlyConfigured:
            return
        self.sent.update(pending)
        by_model: dict[str, list[int]] = defaultdict(list)
        for task, key in pending:
            if task == EMBED_SOURCE_TASK:
                by_model[key.model].append(key.pk)

        eligible: set[SourceKey] = set()
        with system_context(reason="knowledge_graph_pgvector.source_changed"):
            for label, ids in by_model.items():
                source = apps.get_model(label)
                if not issubclass(source, SearchSourceMixin):
                    raise ImproperlyConfigured(f"{label} does not declare a passage source.")
                selected = source.search_rows(using=self.using).order_by()
                for batch in by_key(selected, ids):
                    eligible.update(SourceKey(label, pk) for pk in batch.values_list("pk", flat=True))

        for task, key in pending:
            if task == RECONCILE_TASK:
                kwargs = {"namespace_model": key.model, "namespace_id": key.pk}
            elif key in eligible:
                kwargs = {"model": key.model, "pk": key.pk}
            else:
                continue
            enqueue_task(task, kwargs=kwargs, expires=RECONCILE_SECONDS, robust=True)


def _after_commit(using: str, task: str, key: SourceKey) -> None:
    connection = connections[using]
    savepoints = set(connection.savepoint_ids)
    sent: set[tuple[str, SourceKey]] = set()
    # Django removes callbacks registered inside rolled-back savepoints.
    # Share only the sent set across savepoints; each callback owns its live work.
    for registration in reversed(connection.run_on_commit):
        registered, callback = registration[:2]
        if isinstance(callback, _CommitWork):
            if registered == savepoints:
                callback.work.add((task, key))
                return
            sent = callback.sent
    callback = _CommitWork(using, sent)
    callback.work.add((task, key))
    transaction.on_commit(callback, using=using, robust=True)


def observe_part_change(sender: type[Part], payload: ModelChange, **kwargs: object) -> None:
    """Schedule complete committed messages for individual Part writes."""

    row = payload.instance
    assert isinstance(row, sender)
    using = row._state.db or DEFAULT_DB_ALIAS
    previous: int | None = row.__dict__.pop("_search_previous_message_id", None)
    if _touches(payload, PartQuerySet.BODY_FIELDS):
        for pk in {row.message_id, previous}:
            if pk is not None:
                _after_commit(using, EMBED_SOURCE_TASK, SourceKey("messaging.message", pk))


def _touches(payload: ModelChange, watched: frozenset[str]) -> bool:
    return payload.changed_fields is None or any(
        field in watched or field.removesuffix("_id") in watched for field in payload.changed_fields
    )


def observe_source_change(
    sender: type[models.Model], payload: ModelChange, *, label: str, watched: frozenset[str], **kwargs: object,
) -> None:
    if payload.action != "delete" and _touches(payload, watched):
        row = payload.instance
        _after_commit(row._state.db or DEFAULT_DB_ALIAS, EMBED_SOURCE_TASK, SourceKey(label, row.pk))


def observe_namespace_change(
    sender: type[SearchSelection], payload: ModelChange, *, label: str, watched: frozenset[str], **kwargs: object,
) -> None:
    row = payload.instance
    assert isinstance(row, sender)
    if payload.action != "delete" and _touches(payload, watched) and row.search_enabled():
        _after_commit(row._state.db or DEFAULT_DB_ALIAS, RECONCILE_TASK, SourceKey(label, row.pk))
