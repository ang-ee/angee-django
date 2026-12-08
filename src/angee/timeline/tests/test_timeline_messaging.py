"""Live chatter and source attachments retain independent event identities."""

from __future__ import annotations

import pytest
from django.apps import apps
from rebac import actor_context, system_context

from angee.base.models.identity import public_id_of
from angee.iam.testing import create_user
from angee.messaging.testing.campaign import comment_record as comment_record  # noqa: F401 -- fixture
from angee.messaging.testing.campaign import grant
from angee.messaging.testing.chatter.models import ChatterDoc
from angee.messaging.testing.fixtures import sourced as sourced  # noqa: F401 -- fixture
from angee.messaging.timeline import CommentKind
from angee.timeline.testing import read_timeline, timeline_entries

Message = apps.get_model('messaging', 'Message')
Task = apps.get_model('projects', 'Task')
ThreadAttachment = apps.get_model('messaging', 'ThreadAttachment')


@pytest.fixture(autouse=True)
def kinds(settings):
    settings.ANGEE_TIMELINE_KINDS = ["angee.messaging.timeline.timeline_kinds"]


def test_comment_post_then_trash_then_restore(comment_record) -> None:
    record, author = comment_record.record, comment_record.author
    with actor_context(author):
        message = record.message_post("A comment on the record")
    event, = timeline_entries(record, author, kind="messaging.comment")
    assert event.target_model == "messaging.Message"
    assert event.target_id == public_id_of(message) and event.title == message.preview
    assert read_timeline(record, author)["timeline"]["entries"][0]["target_id"] == public_id_of(message)
    with actor_context(comment_record.writer):
        record.message_trash(message)
    assert timeline_entries(record, author) == []
    with actor_context(comment_record.writer):
        record.message_restore(message)
    assert timeline_entries(record, author, kind="messaging.comment")[0].target_id == public_id_of(message)

    with system_context(reason="test.timeline.bulk_trash"):
        Message.objects.filter(pk=message.pk).trash()
    assert timeline_entries(record, author) == []
    with system_context(reason="test.timeline.bulk_restore"):
        Message.objects.including_trashed().filter(pk=message.pk).restore()
    assert timeline_entries(record, author, kind="messaging.comment")[0].target_id == public_id_of(message)


def test_binding_two_records_and_unbinding_one_preserves_the_other(sourced) -> None:
    owner, record, thread = sourced["owner"], sourced["task"], sourced["thread"]
    with actor_context(owner):
        other = Task.objects.create(title="Second source record")
        first = ThreadAttachment.objects.bind_source_thread(record, thread, label="First source")
        second = ThreadAttachment.objects.bind_source_thread(other, thread, label="Second source")
    assert timeline_entries(record, owner)[0].target_id == public_id_of(first)
    kept, = timeline_entries(other, owner)
    assert kept.target_model == "messaging.ThreadAttachment" and kept.target_id == public_id_of(second)

    bystander = create_user("timeline-conversation-bystander")
    grant(other, "viewer", bystander)
    hidden = read_timeline(other, bystander)
    assert hidden["timeline"]["entries"] == []
    assert hidden["timeline"]["kinds"][-1]["count"] == 0
    assert hidden["timeline_attention"] == 0

    with actor_context(owner):
        ThreadAttachment.objects.unbind_source_thread(record, thread)
    assert timeline_entries(record, owner) == []
    assert timeline_entries(other, owner)[0].key == kept.key
    with actor_context(owner):
        ThreadAttachment.objects.filter(pk=second.pk).delete()
    assert timeline_entries(other, owner) == []


def test_thread_counters_and_source_attachments_do_not_invalidate_comments(comment_record, monkeypatch) -> None:
    record, author = comment_record.record, comment_record.author
    with actor_context(author):
        record.message_post("First comment")
    original = CommentKind.targets
    observed = []

    def targets(self, row):
        observed.append(row._meta.label)
        return original(self, row)

    monkeypatch.setattr(CommentKind, "targets", targets)
    with actor_context(author):
        record.message_post("Second comment")
    assert "messaging.Thread" not in observed
    assert list(CommentKind().targets(ThreadAttachment(role="source"))) == []


def test_comments_obey_the_hosts_thread_read_permission(comment_record, monkeypatch) -> None:
    record, author = comment_record.record, comment_record.author
    with actor_context(author):
        record.message_post("Visible to thread readers")
    monkeypatch.setattr(ChatterDoc, "thread_read_access", "write")  # the host declares its thread read policy
    hidden = read_timeline(record, author)
    assert hidden["timeline"]["entries"] == []
    assert next(kind["count"] for kind in hidden["timeline"]["kinds"] if kind["id"] == "messaging.comment") == 0
    assert len(read_timeline(record, comment_record.writer)["timeline"]["entries"]) == 1


def test_retired_chatter_with_an_unreadable_survivor_is_empty(comment_record) -> None:
    record, author = comment_record.record, comment_record.author
    with actor_context(author):
        record.message_post("Retired comment")
    with system_context(reason="test.timeline.retired_chatter"):
        survivor = type(record).objects.create(title="Private survivor")
        survivor.message_thread().fold([record.message_thread()])
    assert not CommentKind().queryset(record, author).exists()
    assert read_timeline(record, author)["timeline"]["entries"] == []
