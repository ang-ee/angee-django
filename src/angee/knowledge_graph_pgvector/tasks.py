"""Jobs dispatch to index owners; provider retries are explicitly classified."""

from celery import shared_task
from django.apps import apps

from angee.agents.backends import TransientInferenceError
from angee.base.locks import LockKey, task_lock
from angee.knowledge_graph_pgvector.constants import (
    EMBED_PAGE_TASK,
    EMBED_SOURCE_TASK,
    EXTRACT_PASSAGE_TASK,
    RECONCILE_TASK,
)
from angee.knowledge_graph_pgvector.sources import SourceKey


@shared_task(
    name=EMBED_SOURCE_TASK,
    autoretry_for=(TransientInferenceError,),
    retry_backoff=True,
    retry_jitter=True,
    retry_kwargs={"max_retries": 3},
)
def embed_source(model: str, pk: int) -> int:
    """Serialize index work per typed source, including independently retained copies."""

    with task_lock(LockKey("knowledge_graph_pgvector", ("embed_source", model, str(pk))), blocking=True):
        return apps.get_model("knowledge_graph_pgvector", "PassageEmbedding").objects.embed_source(SourceKey(model, pk))


@shared_task(name=EMBED_PAGE_TASK)
def embed_page(pk: int) -> int:
    """Dispatch formerly queued Markdown-page jobs through the generic index."""

    return embed_source("knowledge.markdownpage", pk)


@shared_task(
    name=EXTRACT_PASSAGE_TASK,
    autoretry_for=(TransientInferenceError,),
    retry_backoff=True,
    retry_jitter=True,
    retry_kwargs={"max_retries": 3},
)
def extract_passage(pk: int) -> int:
    """Only the reconciler schedules idle passages; the owner rechecks that gate."""

    with task_lock(LockKey("knowledge_graph_pgvector", ("extract_passage", str(pk)))) as acquired:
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
