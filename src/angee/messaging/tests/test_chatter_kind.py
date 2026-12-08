"""Chatter identity and record lifecycle live on the thread itself."""

import pytest
from django.apps import apps
from django.db import IntegrityError, connection, models, transaction
from django.test.utils import CaptureQueriesContext
from rebac import generic_target, system_context

from angee.base.models.merge_references import references
from angee.messaging.tests.test_messaging import ThreadedTicket
from angee.messaging.tests.test_messaging import channel as channel

Thread = apps.get_model("messaging", "Thread")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
Message = apps.get_model("messaging", "Message")


def test_chatter_create_lookup_and_unique_parent_without_attachment(db):
    with system_context(reason="test.chatter_kind"):
        record = ThreadedTicket.objects.create(title="Chatter owner")
        thread = Thread.objects.ensure_chatter(record)
        assert thread.kind == Thread.Kind.CHATTER
        assert thread.parent == record
        assert thread.channel_id is None
        assert Thread.objects.ensure_chatter(record).pk == thread.pk
        assert Thread.objects.chatter_for(record).pk == thread.pk
        assert not ThreadAttachment._base_manager.filter(thread=thread).exists()
        with pytest.raises(IntegrityError), transaction.atomic():
            Thread.objects.create(kind="chatter", parent=record)


@pytest.mark.parametrize("bulk", [False, True])
def test_chatter_record_delete_removes_owned_graph(db, bulk):
    with system_context(reason="test.chatter_kind"):
        record = ThreadedTicket.objects.create(title="Deleted owner")
        message = record.message_post("Owned message")
        thread_id = message.thread_id
        if bulk:
            ThreadedTicket.objects.filter(pk=record.pk).delete()
        else:
            record.delete()
        assert not Thread._base_manager.filter(pk=thread_id).exists()
        assert not Message._base_manager.filter(pk=message.pk).exists()


def test_chatter_record_delete_keeps_a_shared_source_conversation(db):
    with system_context(reason="test.chatter_kind"):
        record = ThreadedTicket.objects.create(title="Deleted chatter owner")
        other = ThreadedTicket.objects.create(title="Retaining source record")
        message = record.message_post("Shared message")
        thread = message.thread
        edge = ThreadAttachment.objects.bind_source_thread(other, thread)
        record.delete()
        thread.refresh_from_db()
        assert thread.kind == Thread.Kind.CONVERSATION
        assert Thread.objects.inbox().filter(pk=thread.pk).exists()
        assert Message._base_manager.filter(pk=message.pk).exists()
        assert ThreadAttachment._base_manager.filter(pk=edge.pk).exists()


@pytest.mark.parametrize("bulk", [False, True])
def test_record_delete_removes_source_links_but_keeps_the_conversation(db, bulk):
    with system_context(reason="test.chatter_kind"):
        record = ThreadedTicket.objects.create(title="Source owner")
        source = Thread.objects.create(parent=record)
        edge = ThreadAttachment.objects.bind_source_thread(record, source)
        message = Message.objects.create(thread=source)
        if bulk:
            ThreadedTicket.objects.filter(pk=record.pk).delete()
        else:
            record.delete()
        assert not ThreadAttachment._base_manager.filter(pk=edge.pk).exists()
        assert Thread._base_manager.get(pk=source.pk).kind == "conversation"
        assert Message._base_manager.filter(pk=message.pk).exists()


def test_deleted_merged_record_leaves_no_chatter_identity_on_its_old_parent(db):
    with system_context(reason="test.chatter_kind"):
        old = ThreadedTicket.objects.create(title="Retired owner")
        kept = ThreadedTicket.objects.create(title="Survivor")
        message = old.message_post("Retained message")
        retired = message.thread
        survivor = Thread.objects.ensure_chatter(kept)
        survivor.fold([retired])
        old.delete()
        retired.refresh_from_db()
        message.refresh_from_db()
        assert retired.kind == "conversation"
        assert retired.merged_into_id == survivor.pk
        assert message.thread_id == retired.pk and message.parent == kept
        assert not Thread.objects.inbox().filter(pk=retired.pk).exists()


def test_chatter_redirect_group_excluded_without_attachment_join(db):
    with system_context(reason="test.chatter_kind"):
        record = ThreadedTicket.objects.create(title="Record")
        chatter = Thread.objects.ensure_chatter(record)
        conversation = Thread.objects.create()
        conversation.fold([chatter])
        ordinary = Thread.objects.create(parent=record)
        ThreadAttachment.objects.bind_source_thread(record, ordinary)
        source_message = Message.objects.create(thread=ordinary)
        for thread in (chatter, conversation):
            Message.objects.create(thread=thread)
        with CaptureQueriesContext(connection) as queries:
            assert set(Thread.objects.inbox().values_list("pk", flat=True)) == {ordinary.pk}
            assert set(Message.objects.inbox().values_list("pk", flat=True)) == {source_message.pk}
        assert all("messaging_threadattachment" not in row["sql"] for row in queries)


def test_chatter_constraint_requires_parent_and_no_channel(channel):
    # Raw writes exercise the database invariant independently of model admission.
    with system_context(reason="test.chatter_kind"):
        with pytest.raises(IntegrityError), transaction.atomic():
            Thread._base_manager.bulk_create([Thread(kind="chatter", parent=None)])
        record = ThreadedTicket.objects.create(title="Channel-free chatter")
        with pytest.raises(IntegrityError), transaction.atomic():
            Thread._base_manager.bulk_create([Thread(kind="chatter", parent=record, channel=channel)])


def test_record_merge_reference_folds_chatter_and_retains_source_parent(db):
    with system_context(reason="test.chatter_kind"):
        old = ThreadedTicket.objects.create(title="Retired record")
        kept = ThreadedTicket.objects.create(title="Surviving record")
        message = old.message_post("Retained message")
        physical_thread = message.thread_id
        source = Thread.objects.create(parent=old)
        reference = next(ref for ref in references(ThreadedTicket) if ref.model is Thread and ref.name == "parent")
        reference.move(reference.rows(old), survivor=kept)
        message.refresh_from_db()
        source.refresh_from_db()
        assert message.thread_id == physical_thread
        assert message.parent == kept
        assert source.parent == old and source.kind == "conversation"
        assert Thread.objects.chatter_for(old) == Thread.objects.chatter_for(kept)
        assert not ThreadAttachment._base_manager.exists()


def test_thread_record_reference_names_parent(db):
    with system_context(reason="test.chatter_kind"):
        record = ThreadedTicket.objects.create(title="Referenced owner")
        thread = Thread.objects.ensure_chatter(record)
        assert Thread.record_ref_field().name == "parent"
        target = generic_target(record)
        assert (thread.parent_content_type_id, thread.parent_object_id) == (target.content_type.pk, target.object_id)
        assert thread.record_ref.public_id == record.public_id


def test_legacy_chatter_attachment_cannot_be_written(db):
    with system_context(reason="test.chatter_kind"):
        record = ThreadedTicket.objects.create(title="Source owner")
        thread = Thread.objects.create(parent=record)
        edge = ThreadAttachment.objects.bind_source_thread(record, thread)
        with pytest.raises(IntegrityError), transaction.atomic():
            models.QuerySet(model=ThreadAttachment).filter(pk=edge.pk).update(
                role=models.Value("chatter", output_field=models.CharField()),
            )
