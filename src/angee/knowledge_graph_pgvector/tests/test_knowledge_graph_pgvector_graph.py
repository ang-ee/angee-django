"""RRF is deterministic; one-hop links cannot lend unreadable evidence."""

import pytest
from django.apps import apps
from rebac import actor_context

from angee.base.testing.permissions import grant_test_relation as _grant
from angee.iam.testing import create_user
from angee.knowledge_graph_pgvector.retrieval import (
    PAGE_SOURCE,
    PgvectorRetrievalBackend,
    RankedEvidence,
    reciprocal_rank_fusion,
)
from angee.knowledge_graph_pgvector.sources import SourceKey

Page = apps.get_model("knowledge", "Page")


def _hit(pk, title, *, text=None):
    return RankedEvidence(SourceKey(PAGE_SOURCE, pk), title, passage=text)


def test_rrf_uses_k60_and_stable_title_and_page_id_ties():
    a, b, c = _hit(2, "Same"), _hit(1, "Same"), _hit(3, "C")
    hits = reciprocal_rank_fusion([a, b, c], [b, a], first=3)
    assert [hit.key.pk for hit in hits] == [1, 2, 3]
    assert hits[0].score == pytest.approx(1 / 61 + 1 / 62)
    assert [hit.rank for hit in hits] == [1, 2, 3]


def test_rrf_prefers_direct_support_on_tied_discovery_scores():
    direct = _hit(1, "Z Direct result")
    link = _hit(2, "A Linked result")
    evidence_graph = _hit(3, "B Graph result")

    hits = reciprocal_rank_fusion([direct], first=3, discovery_arms=([link], [evidence_graph]))

    assert [hit.key for hit in hits] == [direct.key, link.key, evidence_graph.key]
    assert [hit.score for hit in hits] == pytest.approx([1 / 61] * 3)


def test_rrf_keeps_evidence_and_deduplicates_each_arm():
    page, evidence = _hit(1, "Page"), _hit(1, "Page", text="Evidence")
    hits = reciprocal_rank_fusion([page, page], [evidence], first=1)
    assert hits[0].passage == "Evidence"
    assert hits[0].score == pytest.approx(2 / 61)


def test_rrf_keeps_colliding_primary_keys_from_different_models():
    page = _hit(1, "Same")
    party = RankedEvidence(SourceKey("parties.party", 1), "Same")
    assert {row.key for row in reciprocal_rank_fusion([page, party], first=2)} == {page.key, party.key}


def test_link_arm_skips_trashed_pages_and_stops_after_one_hop(passage_records, monkeypatch):
    monkeypatch.setattr(PgvectorRetrievalBackend, "require_database", staticmethod(lambda: None))
    records = passage_records
    reader = create_user("link-reader")
    with actor_context(records.owner):
        visible = Page.objects.create_in(records.vault, title="Visible", body="[[Guide]]")
        hidden = Page.objects.create_in(records.vault, title="Hidden", body="[[Guide]]")
        second_hop = Page.objects.create_in(records.vault, title="Two hops", body="[[Visible]]")
        hidden.trash()
        records.vault.grant_record_access("viewer", reader)
    with actor_context(reader):
        hits = PgvectorRetrievalBackend.related_to(records.page, first=10)
        assert [hit.page.pk for hit in hits] == [visible.pk]
        assert hidden.pk not in [hit.page.pk for hit in hits]
        assert second_hop.pk not in [hit.page.pk for hit in hits]
    with actor_context(records.owner):
        visible.trash()
    with actor_context(reader):
        assert PgvectorRetrievalBackend.related_to(records.page, first=10) == []


def test_related_to_requires_vault_read_even_with_direct_grants_on_both_pages(passage_records, monkeypatch):
    records = passage_records
    reader = create_user("related-direct-page-reader")
    with actor_context(records.owner):
        neighbour = Page.objects.create_in(records.vault, title="Linked page", body="[[Guide]]")
    for page in (records.page, neighbour):
        _grant(page, "viewer", reader)

    def require_database():
        pytest.fail("Related pages must check vault access before querying evidence")

    monkeypatch.setattr(PgvectorRetrievalBackend, "require_database", staticmethod(require_database))
    with actor_context(reader):
        assert Page.objects.filter(pk__in=[records.page.pk, neighbour.pk]).count() == 2
        assert not records.vault.with_actor(reader).has_access("read")
        assert PgvectorRetrievalBackend.related_to(records.page) == []
