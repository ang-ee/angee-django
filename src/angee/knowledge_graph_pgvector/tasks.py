"""Jobs dispatch to index owners; provider retries are explicitly classified."""

from collections.abc import Iterator
from contextlib import contextmanager

from celery import Task, shared_task
from django.apps import apps

from angee.base.locks import LockKey, task_lock
from angee.knowledge_graph_pgvector.constants import (
    EMBED_PAGE_TASK,
    EMBED_SOURCE_TASK,
    EXTRACT_PASSAGE_TASK,
    RECONCILE_TASK,
)
from angee.knowledge_graph_pgvector.sources import INDEX_TASK_RETRIES, IndexRetry, SourceKey


@contextmanager
def _retry_index_failure(task: Task) -> Iterator[None]:
    """Publish the persisted ETA after index locks release, without the initial expiry."""

    try:
        yield
    except IndexRetry as retry:
        # Passing the active exception makes Celery preserve its cause on exhaustion.
        raise task.retry(eta=retry.retry_at, exc=retry, expires=None)


def _embed_source(task: Task, key: SourceKey) -> int:
    with (
        _retry_index_failure(task),
        task_lock(LockKey("knowledge_graph_pgvector", ("embed_source", key.model, str(key.pk))), blocking=True),
    ):
        return apps.get_model("knowledge_graph_pgvector", "PassageEmbedding").objects.embed_source(key)


@shared_task(bind=True, name=EMBED_SOURCE_TASK, max_retries=INDEX_TASK_RETRIES)
def embed_source(self: Task, model: str, pk: int) -> int:
    """Serialize index work per typed source, including independently retained copies."""

    return _embed_source(self, SourceKey(model, pk))


@shared_task(bind=True, name=EMBED_PAGE_TASK, max_retries=INDEX_TASK_RETRIES)
def embed_page(self: Task, pk: int) -> int:
    """Dispatch formerly queued Markdown-page jobs through the generic index."""

    return _embed_source(self, SourceKey("knowledge.markdownpage", pk))


@shared_task(bind=True, name=EXTRACT_PASSAGE_TASK, max_retries=INDEX_TASK_RETRIES)
def extract_passage(self: Task, pk: int) -> int:
    """Only the reconciler schedules idle passages; the owner rechecks that gate."""

    with (
        _retry_index_failure(self),
        task_lock(LockKey("knowledge_graph_pgvector", ("extract_passage", str(pk)))) as acquired,
    ):
        if not acquired:
            return 0
        return apps.get_model("knowledge_graph_pgvector", "Passage").objects.extract_passage(pk)


@shared_task(name=RECONCILE_TASK)
def reconcile_index(
    *,
    vault_id: int | None = None,
    namespace_model: str | None = None,
    namespace_id: int | None = None,
) -> int:
    """Reconcile embeddings, idle graph extractions and mention-less entities."""

    namespace = SourceKey(namespace_model, namespace_id) if namespace_model and namespace_id is not None else None

    with task_lock(
        LockKey("knowledge_graph_pgvector", ("reconcile", str(vault_id), str(namespace_model), str(namespace_id)))
    ) as acquired:
        if not acquired:
            return 0
        return apps.get_model("knowledge_graph_pgvector", "Passage").objects.reconcile(
            vault_id=vault_id, namespace=namespace
        )
