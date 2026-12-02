"""Direct retrieval, bounded graph projection, and explicit graph evaluation."""

from unittest.mock import Mock

import networkx as nx
import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context

from angee.base.testing.permissions import grant_test_relation as _grant
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector.retrieval import PgvectorRetrievalBackend, search
from angee.knowledge_graph_pgvector.tests.support import graph_page

Entity = apps.get_model("knowledge_graph_pgvector", "Entity")
EntityEdge = apps.get_model("knowledge_graph_pgvector", "EntityEdge")
EntityMention = apps.get_model("knowledge_graph_pgvector", "EntityMention")
InferenceModel = apps.get_model("agents", "InferenceModel")
Link = apps.get_model("knowledge", "Link")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Vault = apps.get_model("knowledge", "Vault")
pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL phrase search"),
    pytest.mark.django_db(transaction=True),
]


def test_projection_reaches_two_hops_without_query_time_inference_or_pagerank(graph_records, monkeypatch, settings):
    records = graph_records
    seed, _, _ = graph_page(records, "Seed", body="Orion release record", names=["Orion"])
    first, _, _ = graph_page(records, "First hop", body="Traversal only", edges=[("Orion", "Lyra")])
    second, _, _ = graph_page(records, "Second hop", body="Traversal only", edges=[("Lyra", "Atlas")])
    graph_page(records, "Third hop", body="Traversal only", edges=[("Atlas", "Quito")])
    infer = Mock(side_effect=AssertionError("Projection does not call inference"))
    pagerank = Mock(side_effect=AssertionError("Projection does not rank graph evidence"))
    monkeypatch.setattr(InferenceModel, "infer", infer)
    monkeypatch.setattr(nx, "pagerank", pagerank)
    settings.ANGEE_KNOWLEDGE_GRAPH = {"hops": 2}
    with actor_context(records.owner):
        result = search("Orion", include_graph=True)
        assert [hit.citation.id for hit in result.hits] == [str(seed.sqid)]
        assert result == search("Orion", include_graph=True)
    labels = {node.id: node.label for node in result.nodes}
    assert "Quito" not in labels.values()
    assert {
        (labels[edge.source], labels[edge.target]): {citation.id for citation in edge.citations}
        for edge in result.edges
        if edge.predicate == "relates_to"
    } == {("Orion", "Lyra"): {str(first.sqid)}, ("Lyra", "Atlas"): {str(second.sqid)}}
    assert result.truncated
    infer.assert_not_called()
    pagerank.assert_not_called()


def test_projection_excludes_unreadable_trashed_or_stale_evidence_at_each_hop(graph_records):
    records = graph_records
    reader = create_user("graph-local-reader")
    private = vault_for(records.owner, name="Private graph")
    visible, _, _ = graph_page(records, "Visible local", edges=[("Orion", "Lyra")])
    graph_page(records, "Secret local", edges=[("Lyra", "Secret")], vault=private)
    trash, _, _ = graph_page(records, "Trashed local", edges=[("Lyra", "Trash")])
    stale, _, _ = graph_page(records, "Stale local", edges=[("Lyra", "Old")])
    with actor_context(records.owner):
        records.vault.grant_record_access("viewer", reader)
        trash.trash()
    with system_context(reason="test.pgvector.raw_graph_edit"):
        MarkdownPage.objects.filter(pk=stale.pk).update(body="New source without its old claims")
    with actor_context(reader):
        result = search("Orion", include_graph=True)
        assert [hit.citation.id for hit in result.hits] == [str(visible.sqid)]
        assert {node.label for node in result.nodes} == {visible.title, "Orion", "Lyra"}
        assert {citation.id for edge in result.edges for citation in edge.citations} == {str(visible.sqid)}
        assert search("Secret", include_graph=True).hits == ()


def test_disabled_or_changed_extraction_selection_withholds_stored_graph(graph_records):
    records = graph_records
    graph_page(records, "Selected graph", edges=[("Orion", "Lyra")])
    with actor_context(records.owner):
        assert search("Orion", include_graph=True).edges
    with system_context(reason="test.pgvector.graph_disable"):
        Vault.objects.filter(pk=records.vault.pk).update(extraction_model=None)
    with actor_context(records.owner):
        assert search("Orion", include_graph=True).edges == ()
    with system_context(reason="test.pgvector.graph_changed_vocabulary"):
        Vault.objects.filter(pk=records.vault.pk).update(
            extraction_model=records.extraction_model, graph_entity_kinds=["concept"]
        )
    with actor_context(records.owner):
        assert search("Orion", include_graph=True).edges == ()


def test_degree_budget_bounds_high_degree_projection(graph_records, settings):
    records = graph_records
    graph_page(records, "Seed", body="Orion release record", names=["Orion"])
    for index in range(7):
        graph_page(records, f"Neighbour {index}", body="Traversal only", edges=[("Orion", f"Target {index}")])
    settings.ANGEE_KNOWLEDGE_GRAPH = {"hops": 1, "degree_cap": 2, "seed_limit": 1, "node_limit": 50}
    with actor_context(records.owner):
        result = search("Orion", include_graph=True)
    assert result.truncated
    assert any(node.label.startswith("Target ") for node in result.nodes)
    for node in result.nodes:
        assert sum(node.id in (edge.source, edge.target) for edge in result.edges) <= 2


def test_evaluator_fuses_graph_arm_and_retains_its_passage_evidence(graph_records):
    records = graph_records
    seed, _, _ = graph_page(records, "Seed evidence", body="Orion release record", names=["Orion"])
    link, _, _ = graph_page(records, "Link discovery", body="[[Seed evidence]]")
    neighbour, _, _ = graph_page(records, "Graph discovery", body="Traversal only", edges=[("Orion", "Lyra")])
    with actor_context(records.owner):
        rankings = PgvectorRetrievalBackend.rankings((records.vault,), "Orion", first=10)
        assert [row.page.pk for row in rankings["hybrid"].hits] == [seed.pk]
        assert {row.page.pk for row in rankings["hybrid+G0"].hits} == {seed.pk, link.pk}
        assert neighbour.pk in {row.page.pk for row in rankings["hybrid+G1"].hits}
        assert all(row.text for row in rankings["hybrid+G1"].hits)


def test_evaluator_name_seeds_match_words(graph_records):
    records = graph_records
    graph_page(records, "A person", body="Registry evidence", names=["Arthur"])
    with actor_context(records.owner):
        assert not PgvectorRetrievalBackend.rankings((records.vault,), "art")["hybrid+G1"].hits
        assert PgvectorRetrievalBackend.rankings((records.vault,), "Who is Arthur?")["hybrid+G1"].hits


def test_projection_seeds_only_the_returned_passages(graph_records):
    records = graph_records
    seed, _, _ = graph_page(records, "A primary", body="Orion report for Atlas", names=["Atlas"])
    other, _, _ = graph_page(records, "Z candidate", body="Orion report for Vega", edges=[("Orion", "Vega")])
    with actor_context(records.owner):
        assert [hit.citation.id for hit in search("Orion").hits] == [str(seed.sqid), str(other.sqid)]
        direct = search("Orion", first=1)
        projected = search("Orion", first=1, include_graph=True)
    assert projected.hits == direct.hits
    assert {node.label for node in projected.nodes} == {seed.title, "Atlas"}
    assert projected.truncated


def test_projection_reports_when_its_seed_budget_omits_a_returned_hit(graph_records, settings):
    records = graph_records
    graph_page(records, "A primary", body="Orion release record")
    graph_page(records, "Z candidate", body="Orion release record", names=["Vega"])
    settings.ANGEE_KNOWLEDGE_GRAPH = {"seed_limit": 1}
    with actor_context(records.owner):
        direct = search("Orion", first=2)
        projected = search("Orion", first=2, include_graph=True)
    assert projected.hits == direct.hits
    assert len(direct.hits) == 2
    assert not direct.truncated
    assert projected.truncated
    assert "Vega" not in {node.label for node in projected.nodes}


def test_direct_search_and_empty_projection_do_not_read_graph_or_links(graph_records, monkeypatch):
    records = graph_records
    seed, _, _ = graph_page(records, "Seed", body="Orion release record", names=["Orion"])
    graph_page(records, "Reference", body="[[Seed]]")
    graph_page(records, "Graph evidence", body="Traversal only", edges=[("Orion", "Lyra")])
    rankings = Mock(side_effect=AssertionError("Knowledge search does not run the evaluator"))
    pagerank = Mock(side_effect=AssertionError("Direct search does not run PageRank"))
    monkeypatch.setattr(PgvectorRetrievalBackend, "rankings", rankings)
    monkeypatch.setattr(nx, "pagerank", pagerank)

    with actor_context(records.owner), CaptureQueriesContext(connection) as captured:
        direct = search("Orion")
        knowledge = Vault.objects.filter(pk=records.vault.pk).search_passages("Orion")
        empty = search("Lyra", include_graph=True)

    assert [hit.citation.id for hit in direct.hits] == [str(seed.sqid)]
    assert direct.nodes == direct.edges == ()
    assert [hit.page.pk for hit in knowledge.hits] == [seed.pk]
    assert empty.hits == empty.nodes == empty.edges == ()
    tables = {model._meta.db_table for model in (Entity, EntityMention, EntityEdge, Link)}
    assert not {table for row in captured for table in tables if table in row["sql"]}
    rankings.assert_not_called()
    pagerank.assert_not_called()


def test_fuzzy_identity_never_projects_a_private_mention_name(graph_records):
    records = graph_records
    _, _, entities = graph_page(records, "Private spelling", names=["Secret Corporation"])
    visible, passage, _ = graph_page(records, "Public spelling", body="Public Company evidence")
    reader = create_user("mention-name-reader")
    _grant(visible, "viewer", reader)
    with system_context(reason="test.graph.shared_identity"):
        EntityMention.objects.create(passage=passage, entity=entities["Secret Corporation"], name="Public Company")
    with actor_context(reader):
        assert not EntityMention.objects.exists()
        result = search("Public Company", include_graph=True)
        assert {node.label for node in result.nodes} == {"Public spelling", "Public Company"}
        assert search("Secret Corporation", include_graph=True).hits == ()
