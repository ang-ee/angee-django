"""PostgreSQL's native trigram resolver stays within a vault and entity kind."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.apps import apps
from django.db import connection
from pydantic_ai.exceptions import UnexpectedModelBehavior
from rebac import system_context

from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector.extraction import EXTRACTION_REVISION
from angee.knowledge_graph_pgvector.options import GraphOptions
from angee.knowledge_graph_pgvector.sources import SourceKey

Entity = apps.get_model("knowledge_graph_pgvector", "Entity")
Mention = apps.get_model("knowledge_graph_pgvector", "EntityMention")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")
Page = apps.get_model("knowledge", "Page")
InferenceModel = apps.get_model("agents", "InferenceModel")
pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL pg_trgm"),
    pytest.mark.django_db(transaction=True),
]


def support(passage, *entities):
    Passage.objects.filter(pk=passage.pk).update(
        graph_model_id=passage.extraction_model_id,
        graph_deployment=passage.extraction_deployment,
        graph_kinds=passage.entity_kinds,
        graph_input_revision=EXTRACTION_REVISION,
    )
    for entity in entities:
        Mention.objects.create(passage=passage, entity=entity, name=entity.key)


def test_resolution_prefers_normalized_exact_then_same_kind_trigrams_in_one_vault(graph_records):
    records = graph_records
    other = vault_for(records.owner, name="Other resolver boundary")
    options = GraphOptions()
    # pg_trgm pads each word by two leading spaces and one trailing space,
    # then divides shared unique trigrams by their union: 15 / 18 here.
    with connection.cursor() as cursor:
        cursor.execute("SELECT similarity('acme corporation', 'acme corporatio')")
        assert cursor.fetchone()[0] == pytest.approx(15 / 18)
    assert options.trigram_threshold < 15 / 18
    with system_context(reason="test.pgvector.entity_resolution"):
        target = Entity.objects.resolve_in(
            SourceKey("knowledge.vault", records.vault.pk), "Acme Corporation", "organization", candidate_id=None
        )
        foreign = Entity.objects.resolve_in(
            SourceKey("knowledge.vault", other.pk), "Acme Corporatio", "organization", candidate_id=None
        )
        wrong_kind = Entity.objects.resolve_in(
            SourceKey("knowledge.vault", records.vault.pk), "Acme Corporatio", "concept", candidate_id=None
        )
        support(records.passages[0], target, wrong_kind)
        assert (
            Entity.objects.resolution_candidates(
                SourceKey("knowledge.vault", records.vault.pk),
                [SimpleNamespace(name=" ACME  CORPORATION ", kind="organization")],
                model=records.extraction_model,
                options=options,
            )[0]
            == target.pk
        )
        assert (
            Entity.objects.resolution_candidates(
                SourceKey("knowledge.vault", records.vault.pk),
                [SimpleNamespace(name="Acme Corporatio", kind="organization")],
                model=records.extraction_model,
                options=options,
            )[0]
            == target.pk
        )
        assert Entity.objects.resolve_in(
            SourceKey("knowledge.vault", records.vault.pk),
            "Different entity",
            "organization",
            candidate_id=foreign.pk,
        ).pk not in {foreign.pk, target.pk, wrong_kind.pk}


def test_ambiguous_trigrams_do_not_call_an_llm_unless_enabled(graph_records, monkeypatch):
    records = graph_records
    # X and Y introduce no duplicate leading ' a' trigram from Apollo.
    # Both candidates share seven of eleven unique trigrams with Apollo C.
    with connection.cursor() as cursor:
        cursor.execute("SELECT similarity('apollo x', 'apollo c'), similarity('apollo y', 'apollo c')")
        assert cursor.fetchone() == pytest.approx((7 / 11, 7 / 11))
    infer = Mock()
    monkeypatch.setattr(InferenceModel, "infer", infer)
    with system_context(reason="test.pgvector.ambiguous_entities"):
        first = Entity.objects.resolve_in(
            SourceKey("knowledge.vault", records.vault.pk), "Apollo X", "concept", candidate_id=None
        )
        second = Entity.objects.resolve_in(
            SourceKey("knowledge.vault", records.vault.pk), "Apollo Y", "concept", candidate_id=None
        )
        support(records.passages[0], first, second)
        assert (
            Entity.objects.resolution_candidates(
                SourceKey("knowledge.vault", records.vault.pk),
                [SimpleNamespace(name="Apollo C", kind="concept")],
                model=records.extraction_model,
                options=GraphOptions(trigram_threshold=0.5),
            )[0]
            is None
        )
        infer.assert_not_called()
        infer.return_value = SimpleNamespace(output={"candidate": first.pk})
        assert (
            Entity.objects.resolution_candidates(
                SourceKey("knowledge.vault", records.vault.pk),
                [SimpleNamespace(name="Apollo C", kind="concept")],
                model=records.extraction_model,
                options=GraphOptions(trigram_threshold=0.5, llm_adjudication=True),
            )[0]
            == first.pk
        )
        infer.assert_called_once()
        assert infer.call_args.kwargs["output_schema"]["title"] == "EntityResolution"
        infer.return_value = SimpleNamespace(output={"candidate": 999999})
        with pytest.raises(UnexpectedModelBehavior, match="unknown candidate"):
            Entity.objects.resolution_candidates(
                SourceKey("knowledge.vault", records.vault.pk),
                [SimpleNamespace(name="Apollo C", kind="concept")],
                model=records.extraction_model,
                options=GraphOptions(trigram_threshold=0.5, llm_adjudication=True),
            )[0]


def test_stale_canonical_names_do_not_reach_the_fuzzy_adjudicator(graph_records, monkeypatch):
    records = graph_records
    infer = Mock()
    monkeypatch.setattr(InferenceModel, "infer", infer)
    options = GraphOptions(trigram_threshold=0.5, llm_adjudication=True)
    namespace = SourceKey("knowledge.vault", records.vault.pk)
    with system_context(reason="test.pgvector.stale_entity_names"):
        first = Entity.objects.resolve_in(namespace, "Apollo X", "concept", candidate_id=None)
        second = Entity.objects.resolve_in(namespace, "Apollo Y", "concept", candidate_id=None)
        support(records.passages[0], first, second)
        Page.objects.filter(pk=records.page.pk).update(title="Changed after extraction")

        assert Entity.objects.resolution_candidates(
            namespace,
            [SimpleNamespace(name="Apollo C", kind="concept")],
            model=records.extraction_model,
            options=options,
        ) == [None]
        infer.assert_not_called()
