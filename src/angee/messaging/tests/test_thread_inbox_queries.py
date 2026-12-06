"""Native query shape and visibility contracts for the generic thread inbox."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context

from angee.integrate.testing.records import make_integration
from angee.messaging.testing.chatter.models import ChatterDoc

Fragment = apps.get_model("messaging", "Fragment")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
Thread = apps.get_model("messaging", "Thread")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")

pytestmark = pytest.mark.django_db


def test_inbox_antijoin_preserves_title_projection_and_null_timestamp_ties() -> None:
    """Attachment absence must not force a left join across every inbox row."""

    at = datetime(2026, 9, 1, tzinfo=UTC)
    with system_context(reason="test.thread.inbox.order"):
        threads = [
            Thread.objects.create(
                last_message_at=timestamp,
                title=Fragment.objects.upsert(text=f"Inbox title {index}"),
            )
            for index, timestamp in enumerate((None, at, at + timedelta(days=1), None, at + timedelta(days=1)))
        ]
        record = ChatterDoc.objects.create(title="Private record")
        # A record's creation is a history line, not a message: the chatter thread exists from its first use.
        attached = record.message_thread()
        attached.last_message_at = at + timedelta(days=2)
        attached.save(update_fields=("last_message_at",))
        ThreadAttachment.objects.create(
            thread=attached,
            content_type=ContentType.objects.get_for_model(record),
            object_id=record.pk,
            role="source",
        )

        inbox = Thread.objects.inbox().select_related("title").only("id", "last_message_at", "title__text")
        with CaptureQueriesContext(connection) as captured:
            rows = list(inbox)
            titles = [row.title.text for row in rows]

        expected = [threads[index] for index in (2, 4, 1, 0, 3)]
        assert [row.pk for row in rows] == [row.pk for row in expected]
        assert titles == [f"Inbox title {index}" for index in (2, 4, 1, 0, 3)]
        assert inbox.count() == 5
        assert not Thread.objects.inbox().filter(pk=attached.pk).exists()
        assert len(captured) == 1
        # This SQL property is the measured performance regression: a null-filtered
        # left join badly underestimates surviving rows on a populated inbox.
        assert re.search(r"\bNOT\s*\(*\s*EXISTS\s*\(", captured[0]["sql"])


def test_inbox_excludes_owned_thread_when_its_record_is_inaccessible() -> None:
    """Generic thread ownership cannot substitute for the parent record's read."""

    owner = get_user_model().objects.create_user(audience="member", username="inbox-structural-owner")
    with system_context(reason="test.thread.inbox.record.seed"):
        record = ChatterDoc.objects.create(title="Inaccessible record")
        # A record's creation is a history line, not a message: the chatter thread exists from its first use.
        attached = record.message_thread()
        attached.owner = owner
        attached.save(update_fields=("owner",))
        ordinary = Thread.objects.create(owner=owner)

    assert attached.channel_id is None
    assert attached.created_by_id is None

    with actor_context(owner):
        assert not ChatterDoc.objects.filter(pk=record.pk).exists()
        assert Thread.objects.filter(pk=attached.pk).exists()
        assert list(Thread.objects.inbox().values_list("pk", flat=True)) == [ordinary.pk]
        assert Thread.objects.inbox().count() == 1
        assert not Thread.objects.inbox().filter(pk=attached.pk).exists()


def test_inbox_excludes_the_whole_redirect_group_of_record_chatter() -> None:
    """Chatter merged into a plain survivor makes the survivor, its messages and their parts record chatter."""

    with system_context(reason="fixtures.load"):
        record = ChatterDoc.objects.create(title="Merged record")
        # A record's creation is a history line, not a message: the chatter thread exists from its first use.
        chatter = record.message_thread()
        survivor = Thread.objects.create()
        ordinary = Thread.objects.create()
        channel = make_integration("threadless-inbox-event", model=apps.get_model("messaging", "Channel"))
        Thread._base_manager.filter(pk=chatter.pk).update(merged_into=survivor)
        in_group = [
            Message._base_manager.create(thread=thread, platform="email", external_id=f"group-{thread.pk}")
            for thread in (chatter, survivor)
        ]
        kept = [
            Message._base_manager.create(thread=thread, channel=channel, platform="email", external_id=f"kept-{index}")
            for index, thread in enumerate((ordinary, None))
        ]

        parts = {message.pk: Part._base_manager.create(message=message).pk for message in (*in_group, *kept)}

        assert list(Thread.objects.inbox().values_list("pk", flat=True)) == [ordinary.pk]
        inbox = set(Message.objects.inbox().values_list("pk", flat=True))
        assert inbox == {message.pk for message in kept}
        assert not inbox & {message.pk for message in in_group}
        nested = Part.objects.filter(message_id__in=Message.objects.inbox().values("pk"))
        assert set(nested.values_list("pk", flat=True)) == {parts[message.pk] for message in kept}
