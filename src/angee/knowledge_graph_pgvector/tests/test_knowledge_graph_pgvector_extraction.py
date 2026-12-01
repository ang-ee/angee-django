"""Idle extraction, structured output, incremental evidence and fenced publication."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.utils import timezone
from pydantic import ValidationError
from rebac import actor_context, system_context

from angee.agents.backends import TransientInferenceError
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector import tasks
from angee.knowledge_graph_pgvector.constants import EXTRACT_PASSAGE_TASK, RECONCILE_BATCH
from angee.knowledge_graph_pgvector.extraction import EXTRACTION_REVISION, PassageGraph, entity_key
from angee.knowledge_graph_pgvector.options import GraphOptions
from angee.knowledge_graph_pgvector.sources import SourceKey, snapshots_for

Entity = apps.get_model("knowledge_graph_pgvector", "Entity")
EntityEdge = apps.get_model("knowledge_graph_pgvector", "EntityEdge")
EntityMention = apps.get_model("knowledge_graph_pgvector", "EntityMention")
InferenceModel = apps.get_model("agents", "InferenceModel")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")
Vault = apps.get_model("knowledge", "Vault")
pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL index failure state"),
    pytest.mark.django_db(transaction=True),
]

GRAPH = {
    "entities": [
        {"name": "Alpha", "kind": "concept", "description": "Alpha evidence."},
        {"name": "Beta", "kind": "concept", "description": "Beta evidence."},
    ],
    "edges": [
        {
            "subject": "Alpha",
            "predicate": "relates_to",
            "object": "Beta",
            "description": "Passage evidence.",
            "strength": 0.8,
        }
    ],
}


def page_snapshot(page):
    key = SourceKey("knowledge.markdownpage", page.pk)
    with system_context(reason="test.current_extraction_source"):
        return snapshots_for((key,))[key]


def passage_copy(template, *, ordinal, text_hash):
    values = {
        field.attname: getattr(template, field.attname)
        for field in Passage._meta.concrete_fields
        if field.attname
        in {
            "source_content_type_id",
            "source_id",
            "namespace_content_type_id",
            "namespace_id",
            "source_body_hash",
            "source_title",
            "embedding_model_id",
            "embedding_deployment",
            "extraction_model_id",
            "extraction_deployment",
            "entity_kinds",
        }
    }
    return Passage(ordinal=ordinal, start=0, end=1, text_hash=text_hash, **values)


def provider(monkeypatch, *, output=GRAPH, during=None):
    calls = []
    monkeypatch.setattr(
        "angee.knowledge_graph_pgvector.managers.require_database",
        lambda using: None,
    )

    def infer(self, messages, *, output_schema, settings):
        assert not connection.in_atomic_block
        assert output_schema["title"] == "PassageGraph"
        assert settings == {"temperature": 0}
        assert output_schema["$defs"]["GraphEdge"]["properties"]["subject"]["type"] == "string"
        kind = output_schema["$defs"]["GraphEntity"]["properties"]["kind"]
        assert "enum" in kind or "const" in kind
        calls.append(messages)
        if during:
            during()
        return SimpleNamespace(output=output)

    monkeypatch.setattr(InferenceModel, "infer", infer)
    return calls


def test_extract_task_is_schema_guided_and_idempotent_including_empty_results(graph_records, monkeypatch):
    records = graph_records
    calls = provider(monkeypatch, output={**GRAPH, "entities": list(reversed(GRAPH["entities"]))})
    assert tasks.extract_passage(records.passages[0].pk) == 1
    assert tasks.extract_passage(records.passages[0].pk) == 0
    assert len(calls) == 1
    with system_context(reason="test.pgvector.graph_result"):
        assert Entity.objects.count() == 2
        assert EntityMention.objects.filter(passage=records.passages[0]).count() == 2
        edge = EntityEdge.objects.get(passage=records.passages[0])
        assert (edge.subject.key, edge.predicate, edge.object.key) == ("alpha", "relates_to", "beta")
        assert edge.weight == 0.8
    calls = provider(monkeypatch, output={"entities": [], "edges": []})
    assert tasks.extract_passage(records.passages[1].pk) == 1
    assert tasks.extract_passage(records.passages[1].pk) == 0
    assert len(calls) == 1
    with system_context(reason="test.pgvector.graph_empty_complete"):
        assert not Passage.objects.graph_stale().exists()


def test_graph_stale_waits_for_idle_and_opt_in(graph_records, monkeypatch):
    records = graph_records
    calls = provider(monkeypatch)
    with system_context(reason="test.pgvector.autosave"):
        Page.objects.filter(pk=records.page.pk).update(updated_at=timezone.now())
        assert not Passage.objects.graph_stale().exists()
    assert tasks.extract_passage(records.passages[0].pk) == 0
    with system_context(reason="test.pgvector.disable_extraction"):
        Page.objects.filter(pk=records.page.pk).update(updated_at=timezone.now() - timedelta(minutes=10))
        Vault.objects.filter(pk=records.vault.pk).update(extraction_model=None)
        assert not Passage.objects.graph_stale().exists()
    assert tasks.extract_passage(records.passages[0].pk) == 0
    assert not calls


def test_unchanged_hash_keeps_graph_and_new_text_waits_for_idle(graph_records, monkeypatch):
    records = graph_records
    calls = provider(monkeypatch)
    original = records.passages[0]
    assert tasks.extract_passage(original.pk) == 1
    with actor_context(records.owner):
        markdown = MarkdownPage.objects.get(pk=records.page.pk)
        markdown.body = markdown.body.replace("Beta evidence.", "A different second section.")
        markdown.save()
    rows = Passage.objects.rebuild_for(page_snapshot(markdown))
    assert rows[0].pk == original.pk
    assert rows[1].pk != records.passages[1].pk
    assert tasks.extract_passage(original.pk) == 0
    assert tasks.extract_passage(rows[1].pk) == 0
    assert len(calls) == 1
    with system_context(reason="test.pgvector.retained_graph"):
        assert EntityEdge.objects.filter(passage_id=original.pk).exists()
        Page.objects.filter(pk=records.page.pk).update(updated_at=timezone.now() - timedelta(minutes=10))
        assert list(Passage.objects.graph_stale().values_list("pk", flat=True)) == [rows[1].pk]


def test_model_and_kind_changes_reextract_in_bounded_background(graph_records, monkeypatch):
    records = graph_records
    provider(monkeypatch, output={"entities": [], "edges": []})
    assert tasks.extract_passage(records.passages[0].pk) == 1
    with system_context(reason="test.pgvector.graph_new_model"):
        other = InferenceModel.objects.create(provider=records.model.provider, name="graph-next", model_use="chat")
        Vault.objects.filter(pk=records.vault.pk).update(extraction_model=other)
        assert not Passage.objects.graph_current().filter(pk=records.passages[0].pk).exists()
        assert not Passage.objects.current_readable().filter(pk=records.passages[0].pk).exists()
    Passage.objects.rebuild_for(page_snapshot(records.page))
    with system_context(reason="test.pgvector.graph_new_model_pending"):
        assert Passage.objects.graph_stale().filter(pk=records.passages[0].pk).exists()
    assert tasks.extract_passage(records.passages[0].pk) == 1
    with system_context(reason="test.pgvector.graph_new_kinds"):
        Vault.objects.filter(pk=records.vault.pk).update(graph_entity_kinds=["concept"])
    Passage.objects.rebuild_for(page_snapshot(records.page))
    with system_context(reason="test.pgvector.graph_new_kinds_pending"):
        assert Passage.objects.graph_stale().filter(pk=records.passages[0].pk).exists()
    assert tasks.extract_passage(records.passages[0].pk) == 1


@pytest.mark.parametrize("change", ["body", "model", "trash", "idle", "revoke", "endpoint"])
def test_late_extraction_cannot_publish_after_source_selection_or_approval_changes(
    graph_records, monkeypatch, settings, change
):
    records = graph_records

    def concurrent_change():
        with system_context(reason="test.pgvector.concurrent_graph_change"):
            if change == "body":
                MarkdownPage.objects.filter(pk=records.page.pk).update(body="Edited during inference")
            elif change == "model":
                Vault.objects.filter(pk=records.vault.pk).update(extraction_model=None)
            elif change == "trash":
                Page.objects.filter(pk=records.page.pk).update(is_trashed=True)
            elif change == "idle":
                Page.objects.filter(pk=records.page.pk).update(updated_at=timezone.now())
            elif change == "endpoint":
                provider = records.extraction_model.provider
                type(provider).objects.filter(pk=provider.pk).update(base_url="https://changed.example")
            else:
                settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"knowledge_graph_extraction": []}

    provider(monkeypatch, during=concurrent_change)
    if change == "revoke":
        with pytest.raises(PermissionDenied, match="not approved"):
            Passage.objects.extract_passage(records.passages[0].pk)
    else:
        assert tasks.extract_passage(records.passages[0].pk) == 0
    with system_context(reason="test.pgvector.graph_fenced"):
        assert not EntityMention.objects.exists()
        assert not EntityEdge.objects.exists()
        assert not Entity.objects.exists()


def test_gleaning_is_one_optional_pass_and_rechecks_role(graph_records, monkeypatch, settings):
    settings.ANGEE_KNOWLEDGE_GRAPH = {"gleaning_passes": 1}
    events = []
    calls = provider(monkeypatch, during=lambda: events.append("infer"))
    approved = Mock(side_effect=lambda role: events.append("approve"))
    monkeypatch.setattr(InferenceModel, "require_approved", approved)
    assert tasks.extract_passage(graph_records.passages[0].pk) == 1
    assert len(calls) == 2
    assert all(call.args == ("knowledge_graph_extraction",) for call in approved.call_args_list)
    assert events[0] == events[-1] == "approve"
    assert all(events[index - 1] == "approve" for index, event in enumerate(events) if event == "infer")
    assert "previous_extraction" in calls[1][0].parts[1].content
    with pytest.raises(ValidationError):
        GraphOptions(gleaning_passes=2)


def test_invalid_structured_output_leaves_no_partial_evidence(graph_records, monkeypatch):
    provider(monkeypatch, output={"entities": [], "edges": GRAPH["edges"]})
    with pytest.raises(ValidationError, match="uniquely named entities"):
        Passage.objects.extract_passage(graph_records.passages[0].pk)
    with system_context(reason="test.pgvector.invalid_graph"):
        assert not Entity.objects.exists()
        assert not Passage.objects.graph_stale().filter(pk=graph_records.passages[0].pk).exists()
        assert Passage.objects.get(pk=graph_records.passages[0].pk).index_error == "ValidationError"


def test_extraction_requires_current_deployment_approval(graph_records, monkeypatch, settings):
    calls = provider(monkeypatch)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"knowledge_graph_extraction": []}
    with pytest.raises(PermissionDenied, match="not approved"):
        Passage.objects.extract_passage(graph_records.passages[0].pk)
    assert not calls


def test_only_provider_classified_transient_errors_get_task_retry(graph_records, monkeypatch):
    provider(monkeypatch)
    monkeypatch.setattr(InferenceModel, "infer", Mock(side_effect=TransientInferenceError("temporary")))
    with pytest.raises(TransientInferenceError):
        Passage.objects.extract_passage(graph_records.passages[0].pk)
    with system_context(reason="test.pgvector.retry_due"):
        Passage.objects.filter(pk=graph_records.passages[0].pk).update(index_retry_at=timezone.now())
    monkeypatch.setattr(InferenceModel, "infer", Mock(side_effect=ValueError("invalid schema")))
    with pytest.raises(ValueError, match="invalid schema"):
        Passage.objects.extract_passage(graph_records.passages[0].pk)


def test_reconciler_bounds_graph_work_and_orphan_collection(graph_records, monkeypatch):
    records = graph_records
    with system_context(reason="test.pgvector.graph_backfill"):
        for index in range(RECONCILE_BATCH + 3):
            passage_copy(records.passages[0], ordinal=index + 2, text_hash=f"{index:064x}").save()
            Entity.objects.create(namespace=records.vault, key=f"orphan {index}", kind="concept")
    send = Mock()
    monkeypatch.setattr("angee.knowledge_graph_pgvector.managers.enqueue_task", send)
    assert tasks.reconcile_index() == RECONCILE_BATCH
    assert send.call_count == RECONCILE_BATCH
    assert all(call.args == (EXTRACT_PASSAGE_TASK,) for call in send.call_args_list)
    with system_context(reason="test.pgvector.graph_gc_bound"):
        assert Entity.objects.count() == 3


def test_passage_graph_rejects_duplicate_entities_and_invalid_weights():
    assert entity_key("  ＡLPHA\tBeta  ") == "alpha beta"
    with pytest.raises(ValidationError, match="distinct normalized"):
        PassageGraph.model_validate({"entities": [GRAPH["entities"][0]] * 2, "edges": []})
    with pytest.raises(ValidationError):
        PassageGraph.model_validate({**GRAPH, "edges": [{**GRAPH["edges"][0], "strength": float("nan")}]})


def test_101_poison_passages_complete_with_error_and_do_not_starve_new_work(graph_records, monkeypatch):
    records = graph_records
    calls = provider(monkeypatch, output={"entities": [], "edges": GRAPH["edges"]})
    with system_context(reason="test.graph.poison_batch"):
        template = records.passages[0]
        Passage.objects.bulk_create(
            [passage_copy(template, ordinal=index + 2, text_hash=f"{index + 100:064x}") for index in range(99)]
        )
        ids = list(Passage.objects.graph_stale().values_list("pk", flat=True))
    assert len(ids) == 101
    for pk in ids:
        with pytest.raises(ValidationError):
            Passage.objects.extract_passage(pk)
    assert len(calls) == 101
    with system_context(reason="test.graph.poison_results"):
        assert not Passage.objects.graph_stale().exists()
        assert Passage.objects.filter(index_attempts=1, index_retry_at=None).count() == 101
        fresh = passage_copy(template, ordinal=101, text_hash="f" * 64)
        fresh.save()
    send = Mock()
    monkeypatch.setattr("angee.knowledge_graph_pgvector.managers.enqueue_task", send)
    assert Passage.objects.reconcile() == 1
    assert send.call_args.kwargs["kwargs"] == {"pk": fresh.pk}


def test_graph_transient_failure_waits_with_doubling_backoff(graph_records, monkeypatch):
    records = graph_records
    provider(monkeypatch)
    infer = Mock(side_effect=TransientInferenceError("retry later"))
    monkeypatch.setattr(InferenceModel, "infer", infer)
    now = timezone.now()
    monkeypatch.setattr("angee.knowledge_graph_pgvector.sources.timezone.now", lambda: now)
    pk = records.passages[0].pk
    with pytest.raises(TransientInferenceError):
        Passage.objects.extract_passage(pk)
    assert Passage.objects.extract_passage(pk) == 0
    with system_context(reason="test.graph.retry_clock"):
        first = Passage.objects.get(pk=pk)
        assert first.index_attempts == 1
        assert first.index_retry_at == now + timedelta(minutes=1)
        Passage.objects.filter(pk=pk).update(index_retry_at=now)
    with pytest.raises(TransientInferenceError):
        Passage.objects.extract_passage(pk)
    with system_context(reason="test.graph.second_failure"):
        second = Passage.objects.get(pk=pk)
        assert second.index_attempts == 2
        assert second.index_retry_at == now + timedelta(minutes=2)
    assert infer.call_count == 2


def test_vault_move_replaces_graph_evidence_even_when_text_is_unchanged(graph_records, monkeypatch):
    records = graph_records
    provider(monkeypatch)
    assert Passage.objects.extract_passage(records.passages[0].pk) == 1
    other = vault_for(records.owner, name="Moved graph")
    with system_context(reason="test.graph.move"):
        Vault.objects.filter(pk=other.pk).update(retrieval_class="pgvector", extraction_model=records.extraction_model)
        records.page.vault = other
        records.page.save(update_fields=["vault"])
        markdown = MarkdownPage.objects.get(pk=records.page.pk)
    rows = Passage.objects.rebuild_for(page_snapshot(markdown))
    assert {row.pk for row in rows}.isdisjoint(row.pk for row in records.passages)
    with system_context(reason="test.graph.move_cleanup"):
        assert not EntityMention.objects.filter(passage__source_id=records.page.pk).exists()
        assert not EntityEdge.objects.filter(passage__source_id=records.page.pk).exists()


@pytest.mark.parametrize("change", ["approval", "retired"])
def test_graph_scope_requires_approval_and_capability_without_hiding_lexical(
    graph_records, monkeypatch, settings, change
):
    records = graph_records
    provider(monkeypatch)
    pk = records.passages[0].pk
    assert Passage.objects.extract_passage(pk) == 1
    with system_context(reason="test.pgvector.extraction_graph_approval"):
        assert Passage.objects.graph_current().filter(pk=pk).exists()
        if change == "approval":
            settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"knowledge_graph_extraction": []}
        else:
            InferenceModel.objects.filter(pk=records.extraction_model.pk).update(status="retired")
        assert not Passage.objects.graph_current().filter(pk=pk).exists()
        assert Passage.objects.current_readable().filter(pk=pk).exists()


@pytest.mark.parametrize("extra_entity", [None, {"name": "Ａlpha", "kind": "person", "description": "Different kind."}])
def test_named_edge_rejects_missing_or_ambiguous_endpoints(extra_entity):
    entities = [GRAPH["entities"][1]]
    if extra_entity is not None:
        entities.extend((GRAPH["entities"][0], extra_entity))
    with pytest.raises(ValidationError, match="uniquely named entities"):
        PassageGraph.model_validate({"entities": entities, "edges": GRAPH["edges"]})


def test_previous_extraction_recipe_is_stale_and_refreshes_same_passage(graph_records, monkeypatch):
    passage = graph_records.passages[0]
    with system_context(reason="test.pgvector.previous_graph_recipe"):
        Passage.objects.filter(pk=passage.pk).update(
            graph_model_id=passage.extraction_model_id,
            graph_kinds=passage.entity_kinds,
            graph_deployment=passage.extraction_deployment,
            graph_input_revision=0,
        )
        assert Passage.objects.current_readable().filter(pk=passage.pk).exists()
        assert not Passage.objects.graph_current().filter(pk=passage.pk).exists()
        assert Passage.objects.graph_stale().filter(pk=passage.pk).exists()
    provider(monkeypatch)
    assert tasks.extract_passage(passage.pk) == 1
    with system_context(reason="test.pgvector.current_graph_recipe"):
        assert Passage.objects.graph_current().get(pk=passage.pk).graph_input_revision == EXTRACTION_REVISION
