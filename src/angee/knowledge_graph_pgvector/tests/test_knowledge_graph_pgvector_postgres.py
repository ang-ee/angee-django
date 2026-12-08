"""PostgreSQL exact distance, full-text fusion, and read boundaries."""

from unittest.mock import Mock

import pytest
from django.apps import apps
from django.db import connection
from rebac import actor_context, system_context

from angee.agents.backends import ManualInferenceBackend
from angee.graphql.schema import GraphQLSchemas
from angee.iam.testing import create_user
from angee.integrate.testing.records import make_integration
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector.retrieval import PgvectorRetrievalBackend, search
from angee.knowledge_graph_pgvector.sources import SourceKey, deployment_fingerprint
from angee.knowledge_graph_pgvector.tests.support import NativeEmbeddingBackend, rebuild_page
from angee.mcp.graphql import _execute_sync

InferenceModel = apps.get_model("agents", "InferenceModel")
InferenceProvider = apps.get_model("agents", "InferenceProvider")
Page = apps.get_model("knowledge", "Page")
PassageEmbedding = apps.get_model("knowledge_graph_pgvector", "PassageEmbedding")
Vault = apps.get_model("knowledge", "Vault")
pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL pgvector and full-text search"),
    pytest.mark.django_db(transaction=True),
]


def _indexed_page(records, *, title, body, vector, vault=None, model=None):
    with actor_context(records.owner):
        page = Page.objects.create_in(vault or records.vault, title=title, body=body)
    _add_vectors(rebuild_page(page), model or records.model, vector)
    return page


def _add_vectors(passages, model, vector=(1, 0)):
    with system_context(reason="test.pgvector.vector"):
        for passage in passages:
            PassageEmbedding.objects.create(
                passage=passage,
                model=model,
                deployment=deployment_fingerprint(model),
                embedding=list(vector),
            )


def test_exact_vector_rank_is_scoped_and_never_mixes_dimensions(passage_records, monkeypatch):
    records = passage_records
    near = _indexed_page(records, title="Near", body="Near evidence", vector=[1, 0])
    far = _indexed_page(records, title="Far", body="Far evidence", vector=[0, 1])
    private = vault_for(records.owner, name="Private")
    with system_context(reason="test.pgvector.other_space"):
        other = InferenceModel.objects.create(provider=records.model.provider, name="three", model_use="embedding")
        Vault.objects.filter(pk=private.pk).update(retrieval_class="pgvector", embedding_model=other)
    hidden = _indexed_page(
        records, title="Hidden", body="Private evidence", vector=[1, 0, 0], vault=private, model=other
    )
    embed = Mock(return_value=[[1.0, 0.0]])
    monkeypatch.setattr(InferenceModel, "embed", embed)
    reader = create_user("vector-reader")
    with actor_context(records.owner):
        records.vault.grant_record_access("viewer", reader)
    with actor_context(reader):
        hits = PgvectorRetrievalBackend.rankings((records.vault, private), "query", first=10)["vector"].hits
        assert [hit.page.pk for hit in hits] == [near.pk, far.pk]
        assert all(hit.page.pk != hidden.pk for hit in hits)
        assert hits[0].text == "Near evidence"
    embed.assert_called_once()


def test_search_and_related_centroid_ignore_unselected_vectors_on_the_same_passage(passage_records, monkeypatch):
    records = passage_records
    neighbour = _indexed_page(records, title="Vector neighbour", body="Unlinked evidence", vector=[1, 0])
    _add_vectors(records.passages, records.model)
    with system_context(reason="test.pgvector.unselected_space"):
        unselected = InferenceModel.objects.create(
            provider=records.model.provider, name="unselected-three", model_use="embedding",
        )
    _add_vectors([*records.passages, *rebuild_page(neighbour)], unselected, vector=[1, 0, 0])
    embed = Mock(return_value=[[1.0, 0.0]])
    monkeypatch.setattr(InferenceModel, "embed", embed)

    with actor_context(records.owner):
        result = search("unmatchedphrase")
        assert [hit.citation.id for hit in result.hits] == [str(records.page.sqid), str(neighbour.sqid)]
        assert result.failures == ()
        assert [hit.page.pk for hit in PgvectorRetrievalBackend.related_to(records.page)] == [neighbour.pk]
    embed.assert_called_once_with(["unmatchedphrase"], input_type="query", role="knowledge_embedding")


def test_vector_space_budget_counts_only_spaces_with_eligible_vectors(passage_records, monkeypatch):
    records = passage_records
    monkeypatch.setattr("angee.knowledge_graph_pgvector.retrieval.MAX_SEARCH_PAGE_SIZE", 1)
    for index in range(3):
        vault = vault_for(records.owner, name=f"Selected deployment {index}")
        with system_context(reason="test.pgvector.space_budget"):
            model = InferenceModel.objects.create(
                provider=records.model.provider, name=f"budget-{index}", model_use="embedding",
            )
            Vault.objects.filter(pk=vault.pk).update(retrieval_class="pgvector", embedding_model=model)
        vault.refresh_from_db()
        with actor_context(records.owner):
            page = Page.objects.create_in(vault, title=f"Selected source {index}", body="Selection evidence")
        passages = rebuild_page(page)

    # This last deployment sorts after all selected spaces without vectors.
    _add_vectors(passages, model)
    calls = []

    def embed(self, texts, **kwargs):
        calls.append(self.pk)
        return [[1.0, 0.0]]

    monkeypatch.setattr(InferenceModel, "embed", embed)
    with actor_context(records.owner):
        result = search("unmatchedphrase")
    assert [hit.citation.id for hit in result.hits] == [str(page.sqid)]
    assert not result.truncated
    assert result.failures == ()
    assert calls == [model.pk]

    _add_vectors(records.passages, records.model)
    with actor_context(records.owner):
        result = search("anotherunmatchedphrase")
    assert [hit.citation.id for hit in result.hits] == [str(records.page.sqid)]
    assert result.truncated
    assert result.failures == ()
    assert calls == [model.pk, records.model.pk]


def test_full_text_uses_simple_websearch_and_returns_best_passage(passage_records, monkeypatch):
    records = passage_records
    page = _indexed_page(
        records, title="Instructions", body="# Other\nUnrelated\n# Motion\nRunning daily", vector=[1, 0]
    )
    monkeypatch.setattr(InferenceModel, "embed", Mock(return_value=[[1.0, 0.0]]))
    with actor_context(records.owner):
        hits = PgvectorRetrievalBackend.rankings((records.vault,), '"running daily"', first=10)["lexical"].hits
        assert [hit.page.pk for hit in hits] == [page.pk]
        assert hits[0].heading_path == ("Motion",)
        assert "Running daily" in hits[0].text
        assert PgvectorRetrievalBackend.rankings((records.vault,), "run", first=10)["lexical"].hits == []


def test_direct_hybrid_fuses_vector_and_lexical_rankings(passage_records, monkeypatch):
    records = passage_records
    vector_only = _indexed_page(records, title="Near", body="Vector evidence", vector=[1, 0])
    _add_vectors(records.passages, records.model, vector=[0, 1])
    embed = Mock(return_value=[[1.0, 0.0]])
    monkeypatch.setattr(InferenceModel, "embed", embed)

    with actor_context(records.owner):
        direct = search("Alpha")
        knowledge = Vault.objects.search_passages("Alpha")

    assert [hit.citation.id for hit in direct.hits] == [str(records.page.sqid), str(vector_only.sqid)]
    assert [hit.page.pk for hit in knowledge.hits] == [records.page.pk, vector_only.pk]
    assert [hit.score for hit in knowledge.hits] == pytest.approx([1 / 61 + 1 / 62, 1 / 61])
    embed.assert_called_once()


def test_query_embeds_once_per_model_for_reader_without_catalogue_grants(passage_records, monkeypatch):
    records = passage_records
    _indexed_page(records, title="Vector match", body="Evidence", vector=[1, 0])
    second = vault_for(records.owner, name="Another vault")
    with system_context(reason="test.pgvector.same_model"):
        Vault.objects.filter(pk=second.pk).update(retrieval_class="pgvector", embedding_model=records.model)
    second.refresh_from_db()
    _indexed_page(records, title="Second vector", body="Evidence", vector=[0, 1], vault=second)
    reader = create_user("query-reader")
    with actor_context(records.owner):
        records.vault.grant_record_access("viewer", reader)
        second.grant_record_access("viewer", reader)
    embed = Mock(return_value=[[1.0, 0.0]])
    monkeypatch.setattr(InferenceModel, "embed", embed)
    monkeypatch.setattr(InferenceModel, "embedding_dimensions", property(lambda self: 2))
    with actor_context(reader):
        assert not records.model.with_actor(reader).has_access("read")
        assert len(Vault.objects.search_passages("query", first=10).hits) == 2
    embed.assert_called_once_with(["query"], input_type="query", role="knowledge_embedding")


def test_provider_failure_is_visible_even_when_full_text_matches(passage_records, monkeypatch):
    _add_vectors(passage_records.passages, passage_records.model)
    monkeypatch.setattr(InferenceModel, "embed", Mock(side_effect=RuntimeError("provider unavailable")))
    with actor_context(passage_records.owner):
        result = Vault.objects.search_passages("Alpha")
    assert result.hits and result.hits[0].page.pk == passage_records.page.pk
    assert len(result.failures) == 1
    assert result.failures[0].arm == "vector"
    assert "provider unavailable" not in result.failures[0].message


def test_query_rechecks_deployment_approval(passage_records, settings, monkeypatch):
    _add_vectors(passage_records.passages, passage_records.model)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"knowledge_embedding": []}
    embed = Mock()
    monkeypatch.setattr(InferenceModel, "embed", embed)
    with actor_context(passage_records.owner):
        result = Vault.objects.search_passages("Alpha")
        assert result.failures and result.hits
    embed.assert_not_called()


def test_related_pages_fuses_centroid_and_links_without_provider_call(passage_records, monkeypatch):
    records = passage_records
    _add_vectors(records.passages, records.model)
    vector = _indexed_page(records, title="Vector neighbour", body="Unlinked", vector=[1, 0])
    link = _indexed_page(records, title="Linked neighbour", body="[[Guide]]", vector=[0, 1])
    embed = Mock(side_effect=AssertionError("related_pages needs no provider"))
    monkeypatch.setattr(InferenceModel, "embed", embed)
    with actor_context(records.owner):
        hits = PgvectorRetrievalBackend.related_to(records.page, first=5)
        assert {hit.page.pk for hit in hits} == {vector.pk, link.pk}
        assert hits[0].page.pk == link.pk  # Appears in both arms.
        link.trash()
        assert [hit.page.pk for hit in PgvectorRetrievalBackend.related_to(records.page)] == [vector.pk]
    embed.assert_not_called()


def test_native_embedding_backend_indexes_and_searches_without_embed_monkeypatch(passage_records):
    records = passage_records
    NativeEmbeddingBackend.calls.clear()
    provider = make_integration(
        "native-embedding",
        model=InferenceProvider,
        backend_class=NativeEmbeddingBackend.key,
    )
    with system_context(reason="test.pgvector.native_backend"):
        records.model.provider = provider
        records.model.save(update_fields=["provider"])
    source = SourceKey("knowledge.markdownpage", records.page.pk)
    assert PassageEmbedding.objects.embed_source(source) == 2
    with actor_context(records.owner):
        first = _execute_sync(
            lambda: GraphQLSchemas.from_discovery().build("public"),
            """query {
          search_passages(query: "Alpha") { hits { page { id title } } failures { message } }
        }""",
            {},
        )
        second = Vault.objects.search_passages("Alpha")
    assert not first.errors
    assert first.data["search_passages"] == {
        "hits": [{"page": {"id": str(records.page.sqid), "title": records.page.title}}],
        "failures": [],
    }
    assert not second.failures
    assert [hit.page.pk for hit in second.hits] == [records.page.pk]
    assert len(NativeEmbeddingBackend.calls) == 2  # Document batch, then one cached query.


def test_one_failed_model_group_does_not_drop_other_vector_groups(passage_records, monkeypatch):
    records = passage_records
    _add_vectors(records.passages, records.model)
    other_vault = vault_for(records.owner, name="Healthy provider")
    with system_context(reason="test.vector.healthy_group"):
        other_model = InferenceModel.objects.create(
            provider=records.model.provider,
            name="healthy",
            model_use="embedding",
        )
        Vault.objects.filter(pk=other_vault.pk).update(retrieval_class="pgvector", embedding_model=other_model)
    other_vault.refresh_from_db()
    healthy = _indexed_page(
        records, title="Healthy vector", body="Different evidence", vector=[1, 0], vault=other_vault, model=other_model
    )

    def embed(self, texts, **kwargs):
        if self.pk == records.model.pk:
            raise RuntimeError("unavailable")
        return [[1.0, 0.0]]

    monkeypatch.setattr(InferenceModel, "embed", embed)
    with actor_context(records.owner):
        result = Vault.objects.search_passages("no lexical match")
    assert [hit.page.pk for hit in result.hits] == [healthy.pk]
    assert [failure.vaults for failure in result.failures] == [(str(records.vault.sqid),)]


def test_query_failure_is_reported_even_without_hits(passage_records, monkeypatch):
    _add_vectors(passage_records.passages, passage_records.model)
    monkeypatch.setattr(InferenceModel, "embed", Mock(side_effect=RuntimeError("unavailable")))
    with actor_context(passage_records.owner):
        result = Vault.objects.search_passages("absent term")
        direct = search("absent term")
    assert result.hits == []
    assert len(result.failures) == 1
    assert direct.hits == ()
    (failure,) = direct.failures
    assert failure.arm == result.failures[0].arm == "vector"
    assert failure.message == result.failures[0].message
    assert "unavailable" not in failure.message


def test_stale_vector_only_source_cannot_send_query_to_changed_deployment(passage_records, monkeypatch):
    records = passage_records
    _add_vectors(records.passages, records.model)
    embed = Mock(return_value=[[1.0, 0.0]])
    monkeypatch.setattr(InferenceModel, "embed", embed)
    with actor_context(records.owner):
        assert search("Alpha").hits
    embed.assert_called_once()
    with system_context(reason="test.pgvector.change_fingerprint"):
        InferenceModel.objects.filter(pk=records.model.pk).update(name="new-deployment")
    with actor_context(records.owner):
        result = search("Alpha")
    assert result.hits == result.failures == ()
    embed.assert_called_once()


def test_changed_embedding_input_contract_invalidates_old_vector_spaces_and_query_cache(
    passage_records, monkeypatch,
):
    records = passage_records
    _add_vectors(records.passages, records.model)
    initial = deployment_fingerprint(records.model)
    embed = Mock(side_effect=lambda texts, **kwargs: [[1.0, 0.0] for _ in texts])
    monkeypatch.setattr(InferenceModel, "embed", embed)
    with actor_context(records.owner):
        assert search("Alpha").hits
    embed.assert_called_once_with(["Alpha"], input_type="query", role="knowledge_embedding")

    monkeypatch.setattr(
        ManualInferenceBackend, "embedding_task_prefixes",
        lambda self, handle: {"document": "search_document: ", "query": "search_query: "},
    )
    assert deployment_fingerprint(records.model) != initial
    with actor_context(records.owner):
        assert search("Alpha").hits == ()
    assert embed.call_count == 1

    key = SourceKey("knowledge.markdownpage", records.page.pk)
    assert PassageEmbedding.objects.embed_source(key) == len(records.passages)
    with actor_context(records.owner):
        assert search("Alpha").hits
    assert [call.kwargs["input_type"] for call in embed.call_args_list] == ["query", "document", "query"]
