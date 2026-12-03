"""Source-addon records shared by passage index and PostgreSQL retrieval contracts."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.cache import cache
from django.db import connection
from pydantic_ai.embeddings import TestEmbeddingModel
from rebac import actor_context, system_context

from angee.agents.backends import InferenceBackend
from angee.agents.models import InferenceModelUse
from angee.iam.testing import create_user
from angee.integrate.testing.records import make_integration
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector.sources import SourceKey, snapshots_for

InferenceModel = apps.get_model("agents", "InferenceModel")
InferenceProvider = apps.get_model("agents", "InferenceProvider")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")
Vault = apps.get_model("knowledge", "Vault")


def _source_snapshot(key):
    with system_context(reason="test.pgvector.source_snapshot"):
        return snapshots_for([key])[key]


def page_snapshot(page):
    return _source_snapshot(SourceKey("knowledge.markdownpage", page.pk))


def rebuild_source(record):
    key = SourceKey(record._meta.label_lower, record.pk)
    return Passage.objects.rebuild_for(_source_snapshot(key))


def rebuild_page(page):
    return Passage.objects.rebuild_for(page_snapshot(page))


@pytest.fixture
def passage_records(db):
    cache.clear()
    owner = create_user("passage-owner")
    vault = vault_for(owner, name="Passages")
    provider = make_integration("passage-model", model=InferenceProvider, backend_class="manual")
    with system_context(reason="test.pgvector.model"):
        model = InferenceModel.objects.create(
            provider=provider,
            name="embedding-test",
            model_use=InferenceModelUse.EMBEDDING,
            capabilities={"embedding_dimensions": 2},
        )
        Vault.objects.filter(pk=vault.pk).update(retrieval_class="pgvector", embedding_model=model)
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Guide", body="# First\nAlpha evidence.\n\n# Second\nBeta evidence.")
        markdown = MarkdownPage.objects.get(pk=page.pk)
    vault.refresh_from_db()
    passages = rebuild_source(markdown)
    return SimpleNamespace(owner=owner, vault=vault, page=page, markdown=markdown, model=model, passages=passages)


class NativeEmbeddingBackend(InferenceBackend):
    """Exercise the real agents embedding contract through a native test adapter."""

    key = "native_embedding_test"
    calls = []

    def embedding_model(self, handle, *, credential=None):
        assert not connection.in_atomic_block
        type(self).calls.append(handle)

        @asynccontextmanager
        async def binding():
            yield TestEmbeddingModel(dimensions=2)

        return binding()
