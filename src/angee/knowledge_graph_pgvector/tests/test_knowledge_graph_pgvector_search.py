"""Actor-scoped search and evidence across independently readable source models."""

import pytest
from django.apps import apps
from django.db import connection
from rebac import actor_context, system_context

from angee.base.testing.permissions import grant_test_relation
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_user
from angee.integrate.testing.records import make_integration
from angee.knowledge_graph_pgvector.retrieval import search
from angee.knowledge_graph_pgvector.tests.support import graph_page, graph_source, rebuild_page

Channel = apps.get_model("messaging", "Channel")
Fragment = apps.get_model("messaging", "Fragment")
Message = apps.get_model("messaging", "Message")
Page = apps.get_model("knowledge", "Page")
Part = apps.get_model("messaging", "Part")
Party = apps.get_model("parties", "Party")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL search and pgvector"),
    pytest.mark.django_db(transaction=True),
]


def test_mixed_source_graph_joins_visible_exact_aliases_and_keeps_public_citations(graph_records):
    records = graph_records
    page, _, _ = graph_page(records, "Runbook", body="# Deployment\nOrion release steps", edges=[("Orion", "Lyra")])
    channel = make_integration("graph-message-channel", model=Channel, backend_class="manual")
    reader = create_user("graph-mixed-reader")
    with system_context(reason="tests.pgvector.mixed_sources"):
        Channel.objects.filter(pk=channel.pk).update(
            graph_index_enabled=True,
            extraction_model=records.extraction_model,
        )
        message = Message.objects.create(channel=channel, external_id="graph-message", created_by=records.owner)
        title = Fragment.objects.upsert(text="Team mail")
        body = Fragment.objects.upsert(text="Calibration follows the evening allocation.")
        Part.objects.create(message=message, fragment=title, role=Part.PartRole.TITLE)
        root = Part.objects.create(message=message)
        part = Part.objects.create(message=message, parent=root, fragment=body)
        party = Party.objects.create(
            display_name="Contact profile",
            notes="Instrument owner memo",
            owner=records.owner,
            graph_index_enabled=True,
            extraction_model=records.extraction_model,
        )
    _, message_entities = graph_source(message, edges=[("LYRA", "Atlas")])
    graph_source(party, edges=[("Atlas", "Internal")])
    assert message_entities["LYRA"].namespace_id == channel.pk
    grant_test_relation(page, "viewer", reader)
    grant_test_relation(message, "reader", reader)
    grant_test_relation(party, "identity_reader", reader)

    with actor_context(reader):
        assert party.with_actor(reader).has_access("read")
        assert not party.with_actor(reader).has_access("read__notes")
        direct = search("Orion")
        result = search("Orion", include_graph=True)
        assert result.hits == direct.hits
        assert direct.nodes == direct.edges == ()
        (page_hit,) = direct.hits
        assert page_hit.kind == "page"
        assert page_hit.citation.model == "knowledge.page"
        assert page_hit.citation.id == str(page.sqid)
        assert page_hit.field == "body"
        assert page_hit.heading_path == ("Deployment",)
        (message_hit,) = search("Calibration").hits
        assert message_hit.kind == "message"
        assert message_hit.citation.id == str(message.sqid)
        assert message_hit.citation.model == "messaging.message"
        assert message_hit.text == body.text
        assert not search("Instrument owner memo").hits
        assert [node.label.casefold() for node in result.nodes].count("lyra") == 1
        assert "Internal" not in {node.label for node in result.nodes}
        assert {
            (citation.model, citation.id)
            for edge in result.edges
            if edge.predicate == "relates_to"
            for citation in edge.citations
        } == {("knowledge.page", str(page.sqid)), ("messaging.message", str(message.sqid))}

    schema = GraphQLSchemas.from_discovery().build("console")
    result = result_data(
        execute_schema(
            schema,
            """query {
      graph_search(query: "Instrument owner memo", first: 1) {
        hits { kind citation { model id } field text start end }
        nodes { id label citation { id } }
        edges { source target predicate citations { model id } }
        failures { message }
      }
    }""",
            {},
            user=records.owner,
        )
    )["graph_search"]
    (hit,) = result["hits"]
    assert hit == {
        "kind": "party",
        "citation": {"model": "parties.party", "id": str(party.sqid)},
        "field": "notes",
        "text": party.notes,
        "start": 0,
        "end": len(party.notes),
    }
    assert "Internal" in {node["label"] for node in result["nodes"]}
    assert {"model": "parties.party", "id": str(party.sqid)} in [
        citation for edge in result["edges"] if edge["predicate"] == "relates_to" for citation in edge["citations"]
    ]
    assert result["failures"] == []

    with system_context(reason="tests.pgvector.edit_part_without_reindex"):
        part.delete()
    with actor_context(reader):
        result = search("Orion", include_graph=True)
        assert result.hits == direct.hits
        assert {citation.id for edge in result.edges for citation in edge.citations} == {str(page.sqid)}
        assert search("Calibration").hits == ()


def test_passage_source_predicates_stay_actor_bound_under_lazy_system_read(graph_records):
    records = graph_records
    reader = create_user("graph-lazy-reader")
    visible, visible_passage, _ = graph_page(records, "Granted source", body="Alpha grant", names=["Alpha"])
    _, private_passage, _ = graph_page(records, "Withheld source", body="Alpha withheld", names=["Alpha"])
    grant_test_relation(visible, "viewer", reader)
    with actor_context(reader):
        bound = Passage.objects.current_readable().graph_current()
        # Actual evaluation takes place under the more powerful actor when
        # composing a nested evidence table read.
        with system_context(reason="tests.pgvector.lazy_nested_read"):
            assert set(bound.values_list("pk", flat=True)) == {visible_passage.pk}
            assert Passage.objects.current_readable().graph_current().filter(pk=private_passage.pk).exists()
        assert {hit.citation.id for hit in search("Alpha").hits} == {str(visible.sqid)}
    with actor_context(records.owner):
        visible.revoke_record_access("viewer", reader)
    with actor_context(reader):
        result = search("Alpha", include_graph=True)
        assert result.hits == result.nodes == result.edges == ()


def test_backlinks_project_source_nodes_without_entity_extraction(passage_records):
    records = passage_records
    with actor_context(records.owner):
        backlink = Page.objects.create_in(records.vault, title="A Reference", body="See [[Guide]]")
    rebuild_page(backlink)
    with actor_context(records.owner):
        direct = search("Alpha", first=2)
        result = search("Alpha", first=2, include_graph=True)
    assert result.hits == direct.hits
    assert [hit.citation.id for hit in result.hits] == [str(records.page.sqid)]
    (edge,) = result.edges
    nodes = {node.id: node for node in result.nodes}
    assert edge.predicate == "links_to"
    assert nodes[edge.source].citation.id == str(backlink.sqid)
    assert nodes[edge.target].citation.id == str(records.page.sqid)
    assert edge.citations == (nodes[edge.source].citation,)
