"""Commit dispatch, bounded reconciliation and deployment publication fences."""

from datetime import timedelta
from unittest.mock import Mock

import pytest
from celery.exceptions import Retry
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import actor_context, system_context

from angee.agents.backends import TransientInferenceError
from angee.base.signals import mute_changes, publish_change
from angee.integrate.testing.records import make_integration
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector import tasks
from angee.knowledge_graph_pgvector.constants import EMBED_SOURCE_TASK, RECONCILE_BATCH
from angee.knowledge_graph_pgvector.sources import IndexRetry, SourceKey, deployment_fingerprint, snapshots_for

Channel = apps.get_model("messaging", "Channel")
InferenceModel = apps.get_model("agents", "InferenceModel")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Message = apps.get_model("messaging", "Message")
Page = apps.get_model("knowledge", "Page")
Part = apps.get_model("messaging", "Part")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")
PassageEmbedding = apps.get_model("knowledge_graph_pgvector", "PassageEmbedding")
Vault = apps.get_model("knowledge", "Vault")
pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL index failure state"),
    pytest.mark.django_db(transaction=True),
]


def test_saves_coalesce_and_rollback_drops_registered_work(passage_records, monkeypatch):
    send = Mock()
    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)
    records = passage_records
    with actor_context(records.owner), transaction.atomic():
        records.page.title = "First title"
        records.page.save(update_fields=("title",))
        with transaction.atomic():
            records.page.title = "Second title"
            records.page.save(update_fields=("title",))
        assert not send.called
    assert send.call_count == 1
    assert send.call_args.args == (EMBED_SOURCE_TASK,)
    assert send.call_args.kwargs["kwargs"] == {"model": "knowledge.markdownpage", "pk": records.page.pk}
    send.reset_mock()
    with actor_context(records.owner), transaction.atomic():
        records.page.title = "Rolled back"
        records.page.save(update_fields=("title",))
        transaction.set_rollback(True)
    assert not send.called


def test_source_eligibility_is_batched_and_savepoint_work_stays_commit_bound(monkeypatch):
    with system_context(reason="test.pgvector.batch_sources"), mute_changes():
        channel = make_integration(
            "index-batched-channel", model=Channel, backend_class="manual", search_index_enabled=True
        )
        messages = [Message.objects.create(channel=channel) for _ in range(12)]
    send = Mock()
    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)
    with system_context(reason="test.pgvector.commit_index"), CaptureQueriesContext(connection) as queries:
        with transaction.atomic():
            for row in messages[:10]:
                publish_change(row, action="update", update_fields=("parts",), broadcast=False)
            with transaction.atomic():
                publish_change(messages[10], action="update", update_fields=("parts",), broadcast=False)
                transaction.set_rollback(True)
            with transaction.atomic():
                for row in (messages[0], messages[11]):
                    publish_change(row, action="update", update_fields=("parts",), broadcast=False)
            send.assert_not_called()

    messages_read = [
        query["sql"] for query in queries if f'FROM "{Message._meta.db_table}"' in query["sql"]
    ]
    assert len(messages_read) == 2, messages_read  # One eligibility read per surviving savepoint batch.
    assert [call.kwargs["kwargs"] for call in send.call_args_list] == [
        {"model": "messaging.message", "pk": pk} for pk in sorted(row.pk for row in (*messages[:10], messages[11]))
    ]


@pytest.mark.parametrize("field", ["vault", "vault_id"])
def test_namespace_only_save_enqueues_source_from_native_field(passage_records, monkeypatch, field):
    records = passage_records
    send = Mock()
    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)

    with actor_context(records.owner), transaction.atomic():
        # Saving either native spelling must preserve the page's vault binding.
        records.page.save(update_fields=(field,))
        send.assert_not_called()

    send.assert_called_once()
    assert send.call_args.args == (EMBED_SOURCE_TASK,)
    assert send.call_args.kwargs["kwargs"] == {"model": "knowledge.markdownpage", "pk": records.page.pk}


@pytest.mark.parametrize("field", ["vault", "vault_id"])
def test_cross_vault_save_is_refused_without_enqueuing_source(passage_records, monkeypatch, field):
    records = passage_records
    destination = vault_for(records.owner, name="Graph namespace destination")
    send = Mock()
    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)

    with actor_context(records.owner):
        records.page.vault = destination
        with pytest.raises(ValidationError, match="binding changes only"), transaction.atomic():
            records.page.save(update_fields=(field,))
        records.page.refresh_from_db()
        assert records.page.vault_id == records.vault.pk
    send.assert_not_called()


@pytest.mark.parametrize("bulk", [False, True])
def test_part_reparent_enqueues_both_message_keys_after_commit(monkeypatch, bulk):
    with system_context(reason="fixtures.load"), mute_changes():
        channel = make_integration(
            "search-parts-channel", model=Channel, backend_class="manual", search_index_enabled=True
        )
        first = Message.objects.create(channel=channel)
        second = Message.objects.create(channel=channel)
        part = Part.objects.create(message=first)
    send = Mock()
    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)
    # The merge writer is allowed to move the message binding on existing Parts.
    with system_context(reason="merge"), transaction.atomic():
        if bulk:
            part.message = second
            Part.objects.bulk_update([part], ("message",))
        else:
            Part.objects.filter(message_id=first.pk).update(message_id=second.pk)
        assert not send.called
    assert [call.args for call in send.call_args_list] == [(EMBED_SOURCE_TASK,), (EMBED_SOURCE_TASK,)]
    payloads = [call.kwargs["kwargs"] for call in send.call_args_list]
    assert payloads == [{"model": "messaging.message", "pk": pk} for pk in sorted((first.pk, second.pk))]


def test_reconciler_bounds_a_backfill_and_recovers_unindexed_pages(passage_records, monkeypatch):
    records = passage_records
    with actor_context(records.owner), mute_changes():
        for index in range(RECONCILE_BATCH + 3):
            Page.objects.create_in(records.vault, title=f"Unindexed {index}", body="New body")
    send = Mock()
    monkeypatch.setattr("angee.knowledge_graph_pgvector.managers.enqueue_task", send)
    assert tasks.reconcile_index() == RECONCILE_BATCH
    assert send.call_count == RECONCILE_BATCH
    assert all(call.args == (EMBED_SOURCE_TASK,) for call in send.call_args_list)


def _embedding_calls(monkeypatch, *, during=None):
    calls = []
    monkeypatch.setattr("angee.knowledge_graph_pgvector.managers.require_database", lambda using: None)
    monkeypatch.setattr(InferenceModel, "max_input_tokens", lambda self: 2000)

    def embed(self, texts, *, input_type, role):
        assert not connection.in_atomic_block
        assert (input_type, role) == ("document", "knowledge_embedding")
        calls.append(texts)
        if during:
            during()
        return [[1.0, 0.0] for text in texts]

    monkeypatch.setattr(InferenceModel, "embed", embed)
    return calls


def test_embed_task_batches_idempotently_and_keeps_legacy_dispatch(passage_records, monkeypatch):
    calls = _embedding_calls(monkeypatch)
    assert tasks.embed_page(passage_records.page.pk) == 2
    assert len(calls) == 1 and len(calls[0]) == 2
    assert tasks.embed_source("knowledge.markdownpage", passage_records.page.pk) == 0
    assert len(calls) == 1
    with system_context(reason="test.pgvector.embedded"):
        assert PassageEmbedding.objects.count() == 2
        assert set(PassageEmbedding.objects.values_list("deployment", flat=True)) == {
            deployment_fingerprint(passage_records.model)
        }


def test_model_change_reembeds_without_rechunking(passage_records, monkeypatch):
    _embedding_calls(monkeypatch)
    records = passage_records
    assert tasks.embed_page(records.page.pk) == 2
    original = [row.pk for row in records.passages]
    with system_context(reason="fixtures.load"):
        next_model = InferenceModel.objects.create(provider=records.model.provider, name="next", model_use="embedding")
        Vault.objects.filter(pk=records.vault.pk).update(embedding_model=next_model)
        assert not Passage.objects.current_readable().exists()
    assert tasks.embed_page(records.page.pk) == 2
    with system_context(reason="test.pgvector.model_spaces"):
        assert list(Passage.objects.order_by("ordinal").values_list("pk", flat=True)) == original
        assert PassageEmbedding.objects.filter(model=records.model).count() == 2
        assert PassageEmbedding.objects.filter(model=next_model).count() == 2


@pytest.mark.parametrize("change", ["body", "native_model", "endpoint"])
def test_late_provider_response_cannot_publish_over_changed_input(passage_records, monkeypatch, change):
    records = passage_records

    def edit():
        with system_context(reason="fixtures.load"):
            if change == "body":
                MarkdownPage.objects.filter(pk=records.page.pk).update(body="Changed while provider worked")
            if change == "native_model":
                InferenceModel.objects.filter(pk=records.model.pk).update(config={"provider_model": "replaced"})
            if change == "endpoint":
                provider = records.model.provider
                type(provider).objects.filter(pk=provider.pk).update(base_url="https://new-endpoint.example")

    _embedding_calls(monkeypatch, during=edit)
    send = Mock()
    monkeypatch.setattr("angee.knowledge_graph_pgvector.managers.enqueue_task", send)
    assert tasks.embed_page(records.page.pk) == 0
    assert send.call_args.args == (EMBED_SOURCE_TASK,)
    assert send.call_args.kwargs["kwargs"] == {"model": "knowledge.markdownpage", "pk": records.page.pk}
    with system_context(reason="test.pgvector.fenced"):
        assert not PassageEmbedding.objects.exists()
        assert not Passage.objects.current_readable().exists()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("attempts,retries", [(0, 0), (3, 0), (0, 3)])
def test_embedding_retry_uses_persisted_deadline_and_original_delivery(
    passage_records, monkeypatch, legacy, attempts, retries
):
    _embedding_calls(monkeypatch)
    records = passage_records
    pk = records.page.pk
    task = tasks.embed_page if legacy else tasks.embed_source
    args = (pk,) if legacy else ("knowledge.markdownpage", pk)
    now = timezone.now()
    monkeypatch.setattr("angee.knowledge_graph_pgvector.sources.timezone.now", lambda: now)
    with system_context(reason="test.pgvector.seed_retry"):
        key = SourceKey("knowledge.markdownpage", pk)
        snapshot = snapshots_for((key,), using="default")[key]
        Page.objects.filter(pk=pk).update(
            index_attempts=attempts,
            index_failure=snapshot.index_input(),
            index_retry_at=now,
        )
    sdk_timeout = TimeoutError("SDK request timed out")
    failure = TransientInferenceError("provider timeout")
    failure.__cause__ = sdk_timeout
    monkeypatch.setattr(InferenceModel, "embed", Mock(side_effect=failure))
    publish = Mock()
    monkeypatch.setattr(task, "apply_async", publish)
    task.push_request(
        args=args,
        kwargs={},
        id="original-embed",
        called_directly=False,
        retries=retries,
        expires=now + timedelta(seconds=30),
        delivery_info={"queue": "embedding-worker"},
    )
    try:
        with pytest.raises(Retry if attempts == retries == 0 else TransientInferenceError) as raised:
            task.run(*args)
    finally:
        task.pop_request()
    with system_context(reason="test.pgvector.check_retry"):
        page = Page.objects.get(pk=pk)
    assert page.index_attempts == attempts + 1
    assert page.index_retry_at == now + timedelta(minutes=2**attempts)
    assert page.index_error == "TransientInferenceError"
    if attempts == retries == 0:
        assert isinstance(raised.value, Retry)
        assert isinstance(raised.value.exc, IndexRetry)
        assert raised.value.exc.retry_at == page.index_retry_at
        publish.assert_called_once()
        assert publish.call_args.args[0] == args
        assert publish.call_args.kwargs["task_id"] == "original-embed"
        assert publish.call_args.kwargs["eta"] == page.index_retry_at
        assert publish.call_args.kwargs["expires"] is None
        assert publish.call_args.kwargs["queue"] == "embedding-worker"
        assert publish.call_args.kwargs["retries"] == 1
    else:
        publish.assert_not_called()
        if retries == 3:
            assert isinstance(raised.value, IndexRetry)
            assert raised.value.__cause__ is failure
        else:
            assert raised.value is failure
        assert failure.__cause__ is sdk_timeout
        assert sdk_timeout.__cause__ is None


@pytest.mark.parametrize("outcome", ["stale", "deleted", "nontransient"])
def test_embedding_does_not_retry_unpublished_or_nontransient_failure(passage_records, monkeypatch, outcome):
    _embedding_calls(monkeypatch)
    records = passage_records
    pk = records.page.pk

    def fail(*args, **kwargs):
        if outcome == "nontransient":
            raise ValueError("bad request")
        if outcome == "stale":
            MarkdownPage.objects.filter(pk=pk).update(body="Changed while provider worked")
        else:
            Page.objects.filter(pk=pk).delete()
        raise TransientInferenceError("provider timeout")

    monkeypatch.setattr(InferenceModel, "embed", fail)
    task = tasks.embed_source
    publish = Mock()
    monkeypatch.setattr(task, "apply_async", publish)
    args = ("knowledge.markdownpage", pk)
    task.push_request(args=args, kwargs={}, id="failed-embed", called_directly=False)
    try:
        with pytest.raises(ValueError if outcome == "nontransient" else TransientInferenceError):
            task.run(*args)
    finally:
        task.pop_request()
    publish.assert_not_called()
    with system_context(reason="test.pgvector.check_failed_delivery"):
        page = Page.objects.filter(pk=pk).first()
        if outcome == "deleted":
            assert page is None
        elif outcome == "stale":
            assert page.index_attempts == 0
        else:
            assert page.index_error == "ValueError"
            assert page.index_attempts == 1


def test_unapproved_selection_preserves_lexical_evidence_without_provider_io(passage_records, settings, monkeypatch):
    records = passage_records
    calls = _embedding_calls(monkeypatch)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"knowledge_embedding": []}
    with system_context(reason="test.index.admission"):
        Passage.objects.filter(pk__in=[row.pk for row in records.passages]).delete()
    with pytest.raises(PermissionDenied):
        tasks.embed_page(records.page.pk)
    with system_context(reason="test.index.failure"):
        assert Passage.objects.current_readable().filter(source_id=records.page.pk).count() == 2
        page = Page.objects.get(pk=records.page.pk)
        assert page.index_attempts == 1 and page.index_retry_at is not None
    assert not calls


def test_reconciler_collects_only_unselected_or_stale_model_vectors(passage_records):
    records = passage_records
    with system_context(reason="fixtures.load"):
        other = InferenceModel.objects.create(provider=records.model.provider, name="unused", model_use="embedding")
    with system_context(reason="test.index.vector_gc"):
        kept = PassageEmbedding.objects.create(
            passage=records.passages[0],
            model=records.model,
            embedding=[1, 0],
            deployment=records.passages[0].embedding_deployment,
        )
        dead = PassageEmbedding.objects.create(passage=records.passages[0], model=other, embedding=[0, 1])
        assert PassageEmbedding.objects.collect_unused() == 1
        assert PassageEmbedding.objects.filter(pk=kept.pk).exists()
        assert not PassageEmbedding.objects.filter(pk=dead.pk).exists()


def test_regained_approval_admits_only_inputs_within_selected_budget(passage_records, settings, monkeypatch):
    records = passage_records
    key = SourceKey("knowledge.markdownpage", records.page.pk)
    calls = _embedding_calls(monkeypatch)
    monkeypatch.setattr(InferenceModel, "max_input_tokens", lambda self: 90)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"knowledge_embedding": []}
    with system_context(reason="test.pgvector.prepare_overbudget_lexical"):
        MarkdownPage.objects.filter(pk=key.pk).update(body="# Intro\n" + "Long plain body. " * 55)
    with pytest.raises(PermissionDenied):
        PassageEmbedding.objects.embed_source(key)
    assert not calls
    with system_context(reason="test.pgvector.retry_regained_approval"):
        source = snapshots_for((key,))[key]
        oversized = list(Passage.objects.current_readable().filter(source_id=key.pk))
        assert any(len(row.embedding_text(source).encode("utf-8")) > 90 for row in oversized)
        Page.objects.filter(pk=key.pk).update(index_retry_at=timezone.now())
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    assert PassageEmbedding.objects.embed_source(key) > 0
    assert all(len(text.encode("utf-8")) <= 90 for batch in calls for text in batch)
