"""Local graph ranking uses only readable current evidence and bounded hops."""

from unittest.mock import Mock

import networkx as nx
import pytest
from django.apps import apps
from django.db import connection
from rebac import actor_context, system_context

from angee.base.testing.permissions import grant_test_relation as _grant
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector import retrieval
from angee.knowledge_graph_pgvector.retrieval import PgvectorRetrievalBackend, RankedEvidence, search
from angee.knowledge_graph_pgvector.tests.support import graph_page

EntityEdge = apps.get_model("knowledge_graph_pgvector", "EntityEdge")
EntityMention = apps.get_model("knowledge_graph_pgvector", "EntityMention")
InferenceModel = apps.get_model("agents", "InferenceModel")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Vault = apps.get_model("knowledge", "Vault")
pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL phrase search"),
    pytest.mark.django_db(transaction=True),
]


def test_local_mode_reaches_two_hops_without_query_time_inference(graph_records, monkeypatch, settings):
    records = graph_records
    graph_page(records, "Seed", names=["Orion"])
    first, _, _ = graph_page(records, "First hop", body="Traversal only", edges=[("Orion", "Lyra")])
    second, _, _ = graph_page(records, "Second hop", body="Traversal only", edges=[("Lyra", "Atlas")])
    third, third_passage, _ = graph_page(records, "Third hop", body="Traversal only", edges=[("Atlas", "Quito")])
    infer = Mock(side_effect=AssertionError("Local queries do not call inference"))
    monkeypatch.setattr(InferenceModel, "infer", infer)
    captured = []
    pagerank = nx.pagerank

    def rank(graph, **kwargs):
        captured.append(graph.copy())
        return pagerank(graph, **kwargs)

    monkeypatch.setattr("angee.knowledge_graph_pgvector.graph.nx.pagerank", rank)
    settings.ANGEE_KNOWLEDGE_GRAPH = {"hops": 2}
    with actor_context(records.owner):
        result = search("Orion")
        assert {first.sqid, second.sqid} <= {row.citation.id for row in result.hits}
        assert len(captured[-1]) == 3  # Orion, Lyra, Atlas.
        assert all(row.text for row in result.hits)
        assert result == search("Orion")
    # Third-hop page may be evidence for reached Atlas, but its edge is never traversed.
    assert "Quito" not in {node.label for node in result.nodes}
    with system_context(reason="test.graph.hop_evidence"):
        third_edge = EntityEdge.objects.get(passage=third_passage)
    assert third_edge.pk not in {key for _, _, key in captured[-1].edges(keys=True)}
    assert third.sqid in {row.citation.id for row in result.hits}
    assert result.truncated
    infer.assert_not_called()


def test_name_seeds_and_each_hop_exclude_unreadable_trashed_or_stale_evidence(graph_records):
    records = graph_records
    reader = create_user("graph-local-reader")
    private = vault_for(records.owner, name="Private graph")
    visible, _, _ = graph_page(records, "Visible local", edges=[("Orion", "Lyra")])
    hidden, _, _ = graph_page(records, "Secret local", edges=[("Lyra", "Secret")], vault=private)
    trash, _, _ = graph_page(records, "Trashed local", edges=[("Lyra", "Trash")])
    stale, _, _ = graph_page(records, "Stale local", edges=[("Lyra", "Old")])
    with actor_context(records.owner):
        records.vault.grant_record_access("viewer", reader)
        trash.trash()
    with system_context(reason="test.pgvector.raw_graph_edit"):
        MarkdownPage.objects.filter(pk=stale.pk).update(body="New source without its old claims")
    with actor_context(reader):
        result = search("Orion")
        assert [hit.citation.id for hit in result.hits] == [visible.sqid]
        assert {hidden.sqid, trash.sqid, stale.sqid}.isdisjoint(hit.citation.id for hit in result.hits)
        assert {"Secret", "Trash", "Old"}.isdisjoint(node.label for node in result.nodes)
        assert search("Secret").hits == ()


def test_disabled_or_changed_extraction_selection_withholds_local_arm(graph_records):
    records = graph_records
    graph_page(records, "Selected graph", body="No lexical match", edges=[("Orion", "Lyra")])
    with system_context(reason="test.pgvector.graph_disable"):
        Vault.objects.filter(pk=records.vault.pk).update(extraction_model=None)
    with actor_context(records.owner):
        assert search("Orion").hits == ()
    with system_context(reason="test.pgvector.graph_changed_vocabulary"):
        Vault.objects.filter(pk=records.vault.pk).update(
            extraction_model=records.extraction_model, graph_entity_kinds=["concept"]
        )
    with actor_context(records.owner):
        assert search("Orion").hits == ()


def test_degree_and_node_budgets_bound_high_degree_hops(graph_records, monkeypatch, settings):
    records = graph_records
    for index in range(7):
        graph_page(records, f"Neighbour {index}", edges=[("Orion", f"Target {index}")])
    settings.ANGEE_KNOWLEDGE_GRAPH = {"hops": 1, "degree_cap": 2, "seed_limit": 1, "node_limit": 50}
    pagerank = nx.pagerank
    sizes = []

    def rank(graph, **kwargs):
        sizes.append((len(graph), graph.number_of_edges()))
        return pagerank(graph, **kwargs)

    monkeypatch.setattr("angee.knowledge_graph_pgvector.graph.nx.pagerank", rank)
    with actor_context(records.owner):
        result = search("Orion")
    assert sizes == [(3, 2)]
    assert result.truncated
    assert len(result.nodes) <= 50
    for node in result.nodes:
        assert sum(node.id in (edge.source, edge.target) for edge in result.edges) <= 2


def test_search_fuses_graph_arm_and_retains_its_passage_evidence(graph_records, monkeypatch):
    records = graph_records
    seed, passage, _ = graph_page(records, "Seed evidence", names=["Orion"])
    neighbour, _, _ = graph_page(records, "Graph discovery", edges=[("Orion", "Lyra")])
    monkeypatch.setattr(retrieval, "_lexical_arm", lambda *args, **kwargs: [RankedEvidence.from_passage(passage)])
    with actor_context(records.owner):
        rankings = PgvectorRetrievalBackend.rankings((records.vault,), "Orion", first=10)
        assert [row.page.pk for row in rankings["hybrid"].hits] == [seed.pk]
        assert neighbour.pk in {row.page.pk for row in rankings["hybrid+G1"].hits}
        assert PgvectorRetrievalBackend.search_many((records.vault,), "Orion", first=10) == rankings["hybrid+G1"]
        assert all(row.text for row in rankings["hybrid+G1"].hits)


def test_name_seeds_match_words_and_only_readable_mention_spelling(graph_records):
    records = graph_records
    graph_page(records, "A person", names=["Arthur"])
    with actor_context(records.owner):
        assert search("art").hits == ()
        assert search("Who is Arthur?").hits


def test_fuzzy_identity_never_projects_a_private_mention_name(graph_records):
    records = graph_records
    _, _, entities = graph_page(records, "Private spelling", names=["Secret Corporation"])
    visible, passage, _ = graph_page(records, "Public spelling", names=[])
    reader = create_user("mention-name-reader")
    _grant(visible, "viewer", reader)
    with system_context(reason="test.graph.shared_identity"):
        EntityMention.objects.create(passage=passage, entity=entities["Secret Corporation"], name="Public Company")
    with actor_context(reader):
        assert not EntityMention.objects.exists()
        result = search("Public Company")
        assert {node.label for node in result.nodes} == {"Public spelling", "Public Company"}
        assert search("Secret Corporation").hits == ()
