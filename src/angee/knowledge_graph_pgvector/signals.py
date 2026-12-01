"""Native migration preparation and commit-deferred passage indexing."""

from typing import Any

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, transaction
from django.db.models.signals import pre_delete, pre_save
from rebac import system_context

from angee.base.signals import ModelChange, change_published, changes_muted, connect_observers
from angee.jobs.enqueue import enqueue_task
from angee.knowledge_graph_pgvector.constants import EMBED_SOURCE_TASK, RECONCILE_SECONDS, RECONCILE_TASK
from angee.knowledge_graph_pgvector.sources import SourceKey, source_models


def prepare_vector_extension(sender: Any, using: str, **kwargs: Any) -> None:
    """Prepare vector storage and trigram resolution before host migrations.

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


_SELECTION_FIELDS = frozenset(
    {
        "retrieval_class",
        "graph_index_enabled",
        "embedding_model",
        "extraction_model",
        "graph_entity_kinds",
        "is_trashed",
        "backend_class",
    }
)
_PART_FIELDS = frozenset({"message", "parent", "position", "role", "type", "fragment"})


def connect() -> None:
    """Observe source views, their write parents, selection owners and native Parts."""

    sources = source_models()
    part = apps.get_model("messaging", "Part")
    parents = {source.graph_namespace_model for source in sources.values()}
    for label in sorted(parents):
        connect_observers(apps.get_model(label), include_parents=True)
    for source in sources.values():
        connect_observers(source, include_parents=True)
        for child in apps.get_models():
            if child is not source and issubclass(child, source):
                connect_observers(child)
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
    change_published.connect(observe_change, weak=False, dispatch_uid="knowledge_graph_pgvector.index_change")


def remove_channel_passages(sender: Any, instance: Any, using: str, **kwargs: Any) -> None:
    """A channel delete detaches Messages; their namespace evidence must die in place."""

    namespace = SourceKey(sender._meta.label_lower, instance.pk)
    with system_context(reason="knowledge_graph_pgvector.channel_deleted"):
        apps.get_model("knowledge_graph_pgvector", "Passage").objects.using(using).filter(
            namespace_content_type_id=namespace.content_type(using).pk,
            namespace_id=namespace.pk,
        ).delete()


def remember_previous_message(
    sender: Any, instance: Any, using: str, raw: bool, update_fields: Any, **kwargs: Any
) -> None:
    """Django's saved-row observation carries only the new Part parent."""

    if raw or changes_muted() or instance._state.adding or not instance.pk:
        return
    if update_fields is not None and not {"message", "message_id"}.intersection(update_fields):
        return
    previous = sender._base_manager.using(using).filter(pk=instance.pk).values_list("message_id", flat=True).first()
    if previous is not None and previous != instance.message_id:
        instance._graph_previous_message_id = previous


class _CommitWork:
    def __init__(self, using: str, sent: set[tuple[str, SourceKey]]) -> None:
        self.__qualname__ = "knowledge_graph_pgvector.enqueue_committed_work"
        self.using = using
        self.sent = sent
        self.work: set[tuple[str, SourceKey]] = set()

    def __call__(self) -> None:
        for task, key in sorted(self.work - self.sent):
            kwargs = {"model": key.model, "pk": key.pk}
            if task == RECONCILE_TASK:
                kwargs = {"namespace_model": key.model, "namespace_id": key.pk}
            self.sent.add((task, key))
            if task == EMBED_SOURCE_TASK:
                with system_context(reason="knowledge_graph_pgvector.source_changed"):
                    if not source_models()[key.model].graph_rows(using=self.using).filter(pk=key.pk).exists():
                        continue
            enqueue_task(task, kwargs=kwargs, expires=RECONCILE_SECONDS, robust=True)


def _after_commit(using: str, task: str, key: SourceKey) -> None:
    connection = connections[using]
    savepoints = set(connection.savepoint_ids)
    sent: set[tuple[str, SourceKey]] = set()
    # Django removes callbacks registered inside rolled-back savepoints.
    # Share only the sent set across savepoints; each callback owns its live work.
    for registered, callback, _ in reversed(connection.run_on_commit):
        if isinstance(callback, _CommitWork):
            if registered == savepoints:
                callback.work.add((task, key))
                return
            sent = callback.sent
            break
    callback = _CommitWork(using, sent)
    callback.work.add((task, key))
    transaction.on_commit(callback, using=using, robust=True)


def observe_change(sender: Any, payload: ModelChange, **kwargs: Any) -> None:
    """Reload complete committed sources; never use a partially rebuilt Part tree."""

    row = payload.instance
    label = row._meta.label_lower
    using = row._state.db or DEFAULT_DB_ALIAS
    fields = None if payload.changed_fields is None else {field.removesuffix("_id") for field in payload.changed_fields}
    sources = source_models()
    if label == "messaging.part":
        previous = getattr(row, "_graph_previous_message_id", None)
        if previous is not None:
            del row._graph_previous_message_id
        if fields is None or fields.intersection(_PART_FIELDS):
            for pk in {row.message_id, previous} - {None}:
                _after_commit(using, EMBED_SOURCE_TASK, SourceKey("messaging.message", pk))
        return
    for source_label, source in sources.items():
        if isinstance(row, source) or label == source.graph_source.citation_model:
            observed = {
                *source.graph_source.fields,
                source.graph_source.title_field,
                "vault",
                "channel",
                "status",
                "is_trashed",
                "merged_into",
                "parts",
                *_SELECTION_FIELDS,
            }
            if payload.action != "delete" and (fields is None or fields.intersection(observed)):
                _after_commit(using, EMBED_SOURCE_TASK, SourceKey(source_label, row.pk))
            return
    if label in {source.graph_namespace_model for source in sources.values()}:
        if payload.action != "delete" and (fields is None or fields.intersection(_SELECTION_FIELDS)):
            with system_context(reason="knowledge_graph_pgvector.namespace_changed"):
                if row.graph_enabled():
                    _after_commit(using, RECONCILE_TASK, SourceKey(label, row.pk))
