"""Native query shape and visibility contracts for the generic thread inbox."""

import json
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
from angee.messaging.managers import ThreadQuerySet
from angee.messaging.testing.chatter.models import ChatterDoc

Fragment = apps.get_model("messaging", "Fragment")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
Thread = apps.get_model("messaging", "Thread")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")

pytestmark = pytest.mark.django_db


def test_inbox_antijoin_preserves_title_projection_and_null_timestamp_ties() -> None:
    """Chatter exclusion preserves title projection and nullable timestamp ordering."""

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
        # Uncorrelated membership lets PostgreSQL hash the exclusion within its
        # memory budget instead of probing the chatter group for every inbox row.
        assert re.search(r'\bNOT\s*\(*\s*"messaging_thread"\."id"\s+IN\s*\(', captured[0]["sql"])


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


@pytest.mark.parametrize("chatter_on", ["merged", "survivor", "sibling"])
def test_inbox_excludes_the_whole_redirect_group_of_record_chatter(chatter_on: str) -> None:
    """Chatter excludes every group member, including siblings, but not threadless messages."""

    with system_context(reason="fixtures.load"):
        record = ChatterDoc.objects.create(title="Merged record")
        # A record's creation is a history line, not a message: the chatter thread exists from its first use.
        chatter = record.message_thread()
        survivor = Thread.objects.create()
        if chatter_on == "survivor":
            chatter, survivor = survivor, chatter
        ordinary = Thread.objects.create()
        channel = make_integration("threadless-inbox-event", model=apps.get_model("messaging", "Channel"))
        Thread._base_manager.filter(pk=chatter.pk).update(merged_into=survivor)
        group = [chatter, survivor]
        if chatter_on == "sibling":
            group.append(Thread.objects.create(merged_into=survivor))
        in_group = [
            Message._base_manager.create(thread=thread, platform="email", external_id=f"group-{thread.pk}")
            for thread in group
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
        through = Part.objects.filter(ThreadQuerySet.inbox_q("message__thread__"))
        assert set(through.values_list("pk", flat=True)) == {parts[message.pk] for message in kept}


@pytest.mark.parametrize(
    ("kinds", "selected"),
    [
        ((), {"mail", "direct", "group", "public", "threadless"}),
        (("mail",), {"mail"}),
        (("direct", "group"), {"direct", "group"}),
        (("updates",), {"updates"}),
        (("group", "updates"), {"group", "updates"}),
        (("other",), {"public", "threadless"}),
        (("mail", "other"), {"mail", "public", "threadless"}),
    ],
)
def test_conversation_kinds_select_threads_and_their_messages(kinds: tuple[str, ...], selected: set[str]) -> None:
    """Kinds name modalities and unite; ``other`` is every other shape and no thread; no kinds leaves out status."""

    channel = make_integration("conversation-kinds", model=apps.get_model("messaging", "Channel"))
    with system_context(reason="test.thread.conversation_kinds"):
        threads = {
            name: Thread._base_manager.create(modality=modality)
            for name, modality in (
                ("mail", "email_thread"),
                ("direct", "direct"),
                ("group", "group"),
                ("updates", "status"),
                ("public", "public_thread"),
            )
        }
        messages = {
            name: Message._base_manager.create(
                thread=threads.get(name), channel=channel, platform="email", external_id=f"kind-{name}",
            )
            for name in (*threads, "threadless")
        }
        thread_names = {thread.pk: name for name, thread in threads.items()}
        message_names = {message.pk: name for name, message in messages.items()}
        found_threads = Thread.objects.filter(pk__in=thread_names).of_conversation_kinds(kinds)
        found_messages = Message.objects.filter(pk__in=message_names).of_conversation_kinds(kinds)

        assert {thread_names[pk] for pk in found_threads.values_list("pk", flat=True)} == selected - {"threadless"}
        assert {message_names[pk] for pk in found_messages.values_list("pk", flat=True)} == selected


def test_an_unknown_conversation_kind_is_refused_rather_than_widening() -> None:
    """A thread's ``kind`` (chatter or conversation) is no conversation kind."""

    with pytest.raises(ValueError, match="Unknown conversation kind"):
        Thread.objects.of_conversation_kinds(["mail", "chatter"])
    with pytest.raises(ValueError, match="Unknown conversation kind"):
        Message.objects.of_conversation_kinds(["mails"])


def _plan_nodes(plan: dict) -> list[dict]:
    """Every node of a JSON plan, subplans included."""

    nodes, found = [plan["Plan"]], []
    while nodes:
        node = nodes.pop()
        found.append(node)
        nodes.extend(node.get("Plans", ()))
    return found


def _seed_inbox_plan_corpus(messages_per_thread: int = 1) -> tuple[list, list]:
    """Analyzed chatter and channel threads: ``(chatter threads, inbox messages)``; one threadless message."""

    channel = make_integration("inbox-plan", model=apps.get_model("messaging", "Channel"))
    owner = channel.owner
    with system_context(reason="test.inbox.plan.seed"):
        records = ChatterDoc._base_manager.bulk_create([ChatterDoc(title=f"Record {index}") for index in range(500)])
        chatter = Thread._base_manager.bulk_create([Thread(parent=record, kind="chatter") for record in records])
        ordinary = Thread._base_manager.bulk_create([Thread(channel=channel, created_by=owner) for _ in range(100)])
        messages = Message._base_manager.bulk_create([
            Message(thread=thread, channel=channel, status="synced", created_by=owner)
            for thread in [*(thread for thread in ordinary for _ in range(messages_per_thread)), None]
        ])
    with connection.cursor() as cursor:
        for model in (ChatterDoc, Thread, ThreadAttachment, Message):
            cursor.execute(f"ANALYZE {connection.ops.quote_name(model._meta.db_table)}")
    return chatter, messages


@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN ANALYZE plan contract")
def test_message_inbox_does_not_rescan_chatter_exclusion(record_property) -> None:
    """Each arm of the exclusion fitting hash memory must not rescan its subtree for every message."""

    chatter, messages = _seed_inbox_plan_corpus()
    with actor_context(messages[0].created_by):
        inbox = Message.objects.inbox().order_by("pk")
        plan = json.loads(inbox.explain(analyze=True, format="json"))[0]
        assert set(inbox.values_list("pk", flat=True)) == {message.pk for message in messages}

    exclusions = []
    for node in _plan_nodes(plan):
        # The key arm filters the message scan; the redirect arm, on the thread join, may filter the join.
        # PostgreSQL 17 prints NOT (hashed SubPlan N); newer versions also show
        # the membership operand: NOT (ANY (thread_id = (hashed SubPlan N).col1)).
        for clause in ("Filter", "Join Filter"):
            for reference in re.findall(
                r"\bNOT\s+\((?:ANY\s+\([^()]*\()?((?:hashed )?SubPlan \d+)\b", node.get(clause, "")
            ):
                exclusion = next(
                    child for child in node["Plans"] if child.get("Subplan Name") == reference.removeprefix("hashed ")
                )
                exclusions.append((reference.startswith("hashed "), exclusion))
    record_property("inbox_exclusion_subplans", len(exclusions))
    assert len(exclusions) == 2
    for hashed, exclusion in exclusions:
        loops = exclusion["Actual Loops"]
        print(f"Inbox exclusion: hashed={hashed}; loops={loops}; excluded rows={exclusion['Actual Rows']}")
        assert hashed or loops == 1
        assert exclusion["Actual Rows"] == len(chatter)


@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN plan contract")
def test_a_keyed_inbox_read_probes_the_message_key() -> None:
    """A statement selecting a few inbox messages by key probes their key, whatever the size of the inbox.

    The chatter exclusion is costed once per probe: a costly exclusion makes the
    planner read and hash every message to test a few.
    """

    _chatter, messages = _seed_inbox_plan_corpus(messages_per_thread=50)
    wanted = Message._base_manager.filter(pk__in=[message.pk for message in messages[:3]]).values("pk")
    with actor_context(messages[0].created_by):
        keyed = Message.objects.inbox().filter(pk__in=wanted)
        plan = json.loads(keyed.explain(format="json"))[0]
        assert set(keyed.values_list("pk", flat=True)) == {message.pk for message in messages[:3]}
    scans = {
        node["Node Type"] for node in _plan_nodes(plan)
        if node.get("Relation Name") == Message._meta.db_table and node.get("Alias") == Message._meta.db_table
    }
    assert scans and "Seq Scan" not in scans, scans
