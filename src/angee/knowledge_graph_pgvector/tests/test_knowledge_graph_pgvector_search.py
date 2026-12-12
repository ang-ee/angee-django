"""Actor-scoped search and citations across independently readable source models."""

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
from angee.knowledge_graph_pgvector.tests.support import rebuild_page, rebuild_source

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


def test_mixed_source_search_respects_access_and_keeps_public_citations(passage_records):
    records = passage_records
    with actor_context(records.owner):
        page = Page.objects.create_in(records.vault, title="Runbook", body="# Deployment\nOrion release steps")
    rebuild_page(page)
    channel = make_integration("search-message-channel", model=Channel, backend_class="manual")
    reader = create_user("search-mixed-reader")
    with system_context(reason="fixtures.load"):
        Channel.objects.filter(pk=channel.pk).update(search_index_enabled=True)
        message = Message.objects.create(channel=channel, external_id="search-message", created_by=records.owner)
        title = Fragment.objects.upsert(text="Team mail")
        body = Fragment.objects.upsert(text="Calibration follows the evening allocation.")
        Part.objects.create(message=message, fragment=title, role=Part.PartRole.TITLE)
        root = Part.objects.create(message=message)
        part = Part.objects.create(message=message, parent_part=root, fragment=body)
        party = Party.objects.create(
            display_name="Contact profile",
            notes="Instrument owner memo",
            owner=records.owner,
            search_index_enabled=True,
        )
    rebuild_source(message)
    rebuild_source(party)
    with actor_context(records.owner):
        page.grant_record_access("viewer", reader)
        party.grant_record_access("viewer", reader)
    channel.integration_ptr.with_actor(channel.owner).grant_record_access("viewer", reader)

    with actor_context(reader):
        assert party.with_actor(reader).has_access("read")
        assert not party.with_actor(reader).has_access("read__notes")
        (page_hit,) = search("Orion").hits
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

    schema = GraphQLSchemas.from_discovery().build("console")
    result = result_data(
        execute_schema(
            schema,
            """query {
      search_sources(query: "Instrument owner memo", first: 1) {
        hits { kind citation { model id } field text start end }
        truncated
        failures { message }
      }
    }""",
            {},
            user=records.owner,
        )
    )["search_sources"]
    (hit,) = result["hits"]
    assert hit == {
        "kind": "party",
        "citation": {"model": "parties.party", "id": str(party.sqid)},
        "field": "notes",
        "text": party.notes,
        "start": 0,
        "end": len(party.notes),
    }
    assert result["truncated"] is False
    assert result["failures"] == []

    with system_context(reason="fixtures.load"):
        part.delete()
    with actor_context(reader):
        assert search("Orion").hits == (page_hit,)
        assert search("Calibration").hits == ()


def test_passage_source_predicates_stay_actor_bound_under_lazy_system_read(passage_records):
    records = passage_records
    reader = create_user("search-lazy-reader")
    with actor_context(records.owner):
        visible = Page.objects.create_in(records.vault, title="Granted source", body="Alpha grant")
        private = Page.objects.create_in(records.vault, title="Withheld source", body="Alpha withheld")
    (visible_passage,) = rebuild_page(visible)
    (private_passage,) = rebuild_page(private)
    grant_test_relation(visible, "viewer", reader)
    with actor_context(reader):
        bound = Passage.objects.current_readable()
        # Actual evaluation takes place under the more powerful actor when
        # composing a nested evidence table read.
        with system_context(reason="tests.pgvector.lazy_nested_read"):
            assert set(bound.values_list("pk", flat=True)) == {visible_passage.pk}
            assert Passage.objects.current_readable().filter(pk=private_passage.pk).exists()
        assert {hit.citation.id for hit in search("Alpha").hits} == {str(visible.sqid)}
    with actor_context(records.owner):
        visible.revoke_record_access("viewer", reader)
    with actor_context(reader):
        assert search("Alpha").hits == ()


def test_public_title_only_passage_cites_the_title_text(passage_records):
    owner = passage_records.owner
    title = "Lighthouse rendezvous é"
    with system_context(reason="tests.pgvector.title_only"):
        party = Party.objects.create(display_name=title, owner=owner, search_index_enabled=True)
    rebuild_source(party)

    schema = GraphQLSchemas.from_discovery().build("console")
    result = result_data(execute_schema(
        schema,
        """query {
          search_sources(query: "Lighthouse rendezvous") {
            hits { citation { id title } field text start end }
            failures { message }
          }
        }""",
        {},
        user=owner,
    ))["search_sources"]
    assert result["failures"] == []
    assert result["hits"] == [{
        "citation": {"id": str(party.sqid), "title": title},
        "field": "title",
        "text": title,
        "start": 0,
        "end": len(title),
    }]


def test_source_search_ranks_hits_without_adding_linked_pages(passage_records):
    records = passage_records
    with actor_context(records.owner):
        backlink = Page.objects.create_in(records.vault, title="A Reference", body="See [[Guide]]")
    rebuild_page(backlink)
    with actor_context(records.owner):
        result = search("Alpha", first=2)
    assert [hit.citation.id for hit in result.hits] == [str(records.page.sqid)]
