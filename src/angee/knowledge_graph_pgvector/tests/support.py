"""Source-addon records shared by passage index and PostgreSQL retrieval contracts."""

from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.cache import cache
from django.db import connection
from django.utils import timezone
from pydantic_ai.embeddings import TestEmbeddingModel
from rebac import actor_context, system_context

from angee.agents.backends import InferenceBackend
from angee.agents.models import InferenceModelUse
from angee.iam.testing import create_user
from angee.integrate.testing.records import make_integration
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector.extraction import entity_key

Entity = apps.get_model("knowledge_graph_pgvector", "Entity")
EntityEdge = apps.get_model("knowledge_graph_pgvector", "EntityEdge")
EntityMention = apps.get_model("knowledge_graph_pgvector", "EntityMention")
InferenceModel = apps.get_model("agents", "InferenceModel")
InferenceProvider = apps.get_model("agents", "InferenceProvider")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")
Vault = apps.get_model("knowledge", "Vault")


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
    passages = Passage.objects.rebuild_for(markdown)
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


@pytest.fixture
def graph_records(passage_records):
    records = passage_records
    with system_context(reason="test.pgvector.graph_selection"):
        records.extraction_model = InferenceModel.objects.create(
            provider=records.model.provider,
            name="graph-test",
            model_use=InferenceModelUse.CHAT,
        )
        Vault.objects.filter(pk=records.vault.pk).update(
            extraction_model=records.extraction_model, embedding_model=None
        )
        Page.objects.filter(pk=records.page.pk).update(updated_at=timezone.now() - timedelta(minutes=10))
    records.vault.refresh_from_db()
    return records


def graph_page(records, title, *, body=None, names=(), edges=(), vault=None):
    vault = vault or records.vault
    body = body or f"{title}: " + "; ".join(f"{left} relates to {right}" for left, right in edges)
    with actor_context(records.owner):
        page = Page.objects.create_in(vault, title=title, body=body)
        markdown = MarkdownPage.objects.get(pk=page.pk)
    passage = Passage.objects.rebuild_for(markdown)[0]
    with system_context(reason="test.pgvector.graph_evidence"):
        Passage.objects.filter(pk=passage.pk).update(
            graph_model=records.extraction_model,
            graph_kinds=vault.graph_entity_kinds,
        )
        entities = {}
        for name in sorted(set(names) | {name for edge in edges for name in edge}):
            entity, _ = Entity.objects.get_or_create(
                vault=vault,
                key=entity_key(name),
                kind="concept",
            )
            entities[name] = entity
            EntityMention.objects.create(passage=passage, entity=entity, name=name, description=body)
        for left, right in edges:
            EntityEdge.objects.create(
                passage=passage,
                subject=entities[left],
                object=entities[right],
                predicate="relates_to",
                description=body,
                weight=1,
            )
    return page, passage, entities
