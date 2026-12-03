"""Canonical offsets, source freshness and evidence-preserving passage diffs."""

from dataclasses import replace

import pytest
from django.apps import apps
from django.db import connection
from rebac import actor_context, system_context

from angee.knowledge_graph_pgvector.sources import SourceKey, snapshots_for

MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")
PassageEmbedding = apps.get_model("knowledge_graph_pgvector", "PassageEmbedding")
Vault = apps.get_model("knowledge", "Vault")


def snapshot(records):
    key = SourceKey("knowledge.markdownpage", records.page.pk)
    with system_context(reason="test.current_page_snapshot"):
        return snapshots_for((key,))[key]


def write_body(records, text):
    with actor_context(records.owner):
        MarkdownPage.objects.write_body(records.page, text)
    return snapshot(records)


def test_outline_chunking_preserves_unicode_crlf_offsets_and_provider_budget(passage_records):
    body = (
        "Intro é🙂\u2028still prose\r\n\r\n# First\r\n" + "Unicode é🙂 evidence. " * 60 + "\r\n## Child\r\nChild text."
    )
    source = write_body(passage_records, body)
    rows = Passage.objects.passages(source, max_input_tokens=160)
    assert len(rows) > 3
    assert {tuple(row.heading_path) for row in rows} == {(), ("First",), ("First", "Child")}
    assert rows[0].text(source) == "Intro é🙂\u2028still prose"
    assert rows[-1].text(source) == "## Child\r\nChild text."
    assert rows[-1].start == body.index("## Child")
    assert rows[-1].end == len(body)
    for row in rows:
        assert len(row.embedding_text(source).encode("utf-8")) <= 160


def test_empty_body_has_a_title_passage(passage_records):
    source = write_body(passage_records, "")
    rows = Passage.objects.passages(source)

    assert len(rows) == 1
    assert (rows[0].start, rows[0].end, rows[0].text(source)) == (0, 0, source.title)


def test_passage_source_uses_knowledge_body_hash_and_title(passage_records):
    source = write_body(passage_records, "Body")
    row = Passage.objects.passages(source)[0]

    assert row.source_body_hash == MarkdownPage.hash_body("Body")
    assert row.source_title == passage_records.page.title
    assert not row.matches_source(replace(source, title="Changed"))


def test_duplicate_heading_paths_do_not_make_indexing_ambiguous(passage_records):
    source = write_body(passage_records, "# Repeated\nOne\n# Repeated\nTwo")
    rows = Passage.objects.passages(source)

    assert [row.heading_path for row in rows] == [["Repeated"], ["Repeated"]]
    assert rows[0].text(source) != rows[1].text(source)


def test_diff_reorders_survivors_and_cascades_vanished_vectors(passage_records):
    records = passage_records
    first, second = records.passages
    with system_context(reason="test.pgvector.seed_vector"):
        vector = PassageEmbedding.objects.create(
            passage=first,
            model=records.model,
            embedding=[1.0, 0.0],
            deployment=first.embedding_deployment,
        )
    current = write_body(records, "# Second\nBeta evidence.\n\n# First\nAlpha evidence.")
    changed = Passage.objects.rebuild_for(current)
    assert [row.pk for row in changed] == [second.pk, first.pk]
    with system_context(reason="test.pgvector.assert_vector"):
        assert PassageEmbedding.objects.get(pk=vector.pk).passage_id == first.pk
    current = write_body(records, "# Second\nBeta evidence.")
    assert [row.pk for row in Passage.objects.rebuild_for(current)] == [second.pk]
    with system_context(reason="test.pgvector.assert_cascade"):
        assert not PassageEmbedding.objects.filter(pk=vector.pk).exists()


def test_lower_budget_rechunks_only_oversized_existing_passages(passage_records):
    records = passage_records
    current = write_body(records, "# Small\nFitting text.\n\n# Large\n" + "Existing long passage. " * 35)
    existing = Passage.objects.rebuild_for(current)
    oversize = {row.pk for row in existing if len(row.embedding_text(current).encode("utf-8")) > 80}
    fitting = {row.pk for row in existing} - oversize
    assert fitting and oversize

    rows = Passage.objects.rebuild_for(current, max_input_tokens=80)

    assert fitting <= {row.pk for row in rows}
    assert not oversize.intersection(row.pk for row in rows)
    assert all(len(row.embedding_text(current).encode("utf-8")) <= 80 for row in rows)


def test_stale_source_is_excluded_and_late_rebuild_cannot_overwrite_it(passage_records):
    records = passage_records
    old = snapshot(records)
    current = write_body(records, "Changed completely")

    with actor_context(records.owner):
        current_evidence = Passage.objects.current_readable()
    with system_context(reason="test.pgvector.check_current_offsets"):
        assert not current_evidence.exists()
    assert Passage.objects.rebuild_for(old) == []
    Passage.objects.rebuild_for(current)
    with pytest.raises(ValueError, match="stale"):
        records.passages[0].text(current)


def test_bulk_body_writes_maintain_the_knowledge_hash_and_invalidate_passages(passage_records):
    with system_context(reason="test.pgvector.bulk"):
        MarkdownPage.objects.filter(pk=passage_records.page.pk).update(body="Bulk replacement")
        assert not Passage.objects.current_readable().filter(source_id=passage_records.page.pk).exists()
        row = MarkdownPage.objects.get(pk=passage_records.page.pk)
        assert row.body_hash == MarkdownPage.hash_body("Bulk replacement")


def test_lexical_only_selection_indexes_without_an_embedding_model(passage_records, monkeypatch):
    records = passage_records
    monkeypatch.setattr("angee.knowledge_graph_pgvector.managers.require_database", lambda using: None)
    with system_context(reason="test.pgvector.lexical"):
        Vault.objects.filter(pk=records.vault.pk).update(embedding_model=None)
        Passage.objects.filter(pk__in=[row.pk for row in records.passages]).delete()
    assert PassageEmbedding.objects.embed_source(snapshot(records).key) == 0
    with system_context(reason="test.pgvector.lexical.assert"):
        assert Passage.objects.current_readable().filter(source_id=records.page.pk).count() == 2
        if connection.vendor == "sqlite":
            assert not Passage.objects.exclude(search=None).exists()
