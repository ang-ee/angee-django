"""Messaging list roots batch their computed fields for the request's actor."""

from contextlib import ExitStack
from functools import partial
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from rebac import SubjectRef, actor_context, current_actor, system_context

from angee.base import locks
from angee.base.testing.permissions import grant_test_relation
from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.testing.documents import graphql_request, measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.integrate.testing.records import make_integration
from angee.messaging import schema as messaging_schema

Thread = apps.get_model("messaging", "Thread")
Fragment = apps.get_model("messaging", "Fragment")
Message = apps.get_model("messaging", "Message")
Channel = apps.get_model("messaging", "Channel")
Party = apps.get_model("parties", "Party")
Handle = apps.get_model("parties", "Handle")
ThreadFollower = apps.get_model("messaging", "ThreadFollower")
MessageEdge = apps.get_model("messaging", "MessageEdge")

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("populated", [False, True])
def test_thread_conversation_labels_are_flat(populated, record_property):
    actor = create_user("thread-list-reader")
    threads = []

    def make_rows(size):
        with system_context(reason="tests.thread_list.seed"):
            threads.extend(Thread.objects.create(
                owner=actor, created_by=actor,
                title=Fragment.objects.upsert(text=f"Title {index}") if index % 3 == 0 else None,
            ) for index in range(size))
            if populated:
                sender = Handle.objects.for_user(actor)
                for thread in threads:
                    Message.objects.create(thread=thread, sender=sender, preview="Participant label")

    schema = addon_schema(messaging_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="threads", selection="id conversation_label",
        make_rows=make_rows, actor=actor,
    )
    assert {row["id"]: row["conversation_label"] for row in reads[1].data["threads"]} == {
        thread.sqid: Thread.objects.with_actor(actor).filter(pk=thread.pk).conversation_labels()[thread.pk]
        for thread in threads
    }
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.parametrize("field", ["needaction", "can_edit", "can_delete", "edges { id }"])
def test_message_fields_are_flat(field, record_property):
    actor = create_user("message-list-reader")

    def make_rows(size):
        with system_context(reason="tests.message_list.seed"):
            for index in range(size):
                thread = Thread.objects.create(owner=actor, created_by=actor)
                Message.objects.create(thread=thread, created_by=actor, preview=f"Message {index}")

    schema = addon_schema(messaging_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="messages", selection=f"id {field}",
        make_rows=make_rows, actor=actor,
    )
    record_property("queries_2_and_12", [read.statements for read in reads])


def test_message_needaction_without_session_user_is_false(record_property):
    owner = create_user("message-owner")
    with system_context(reason="fixtures.load"):
        group = apps.get_model("iam", "Group").objects.create(name="Message readers")
        actor = SubjectRef.of("auth/group", str(group.pk), "member")
        party = Party.objects.for_user(owner)
        Message.objects.create(thread=Thread.objects.create(owner=owner), preview="Hidden")
    messages = []

    def make_rows(size):
        with system_context(reason="fixtures.load"):
            for index in range(size):
                thread = Thread.objects.create(owner=owner)
                grant_test_relation(thread, "viewer", actor)
                ThreadFollower.objects.create(thread=thread, party=party)
                messages.append(Message.objects.create(thread=thread, preview=f"Message {index}"))

    schema = addon_schema(messaging_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema, user=AnonymousUser()), root="messages", selection="id needaction",
        make_rows=make_rows, actor=actor,
    )
    assert all(row["needaction"] is False for read in reads for row in read.data["messages"])
    info = SimpleNamespace(context=SimpleNamespace(request=graphql_request(AnonymousUser())))
    with actor_context(actor):
        for message in messages:
            row = Message.objects.get(pk=message.pk)
            assert messaging_schema.MessageType.needaction.base_resolver.wrapped_func(row, info) is False
    record_property("queries_2_and_12", [read.statements for read in reads])


def test_inbox_page_preserves_receipts_and_hidden_endpoints(record_property):
    actor, outsider = create_user("inbox-reader"), create_user("inbox-outsider")
    messages, expected, visible_edges = [], {}, {}

    def make_rows(size):
        with system_context(reason="fixtures.load"):
            sender = Handle.objects.for_user(actor)
            party = Party.objects.for_user(actor)
            hidden = Message.objects.create(thread=Thread.objects.create(owner=outsider))
            for index in range(size):
                thread = Thread.objects.create(owner=actor)
                message = Message.objects.create(
                    thread=thread, created_by=actor, sender=sender, direction="internal",
                    message_type="notification" if index % 3 == 0 else "comment",
                )
                ThreadFollower.objects.create(
                    thread=thread, party=party, last_read_message=message if index % 2 else None,
                )
                messages.append(message)
            for index, message in enumerate(messages):
                edge = MessageEdge.objects.create(src=message, dst=messages[(index + 1) % size])
                visible_edges.setdefault(message.sqid, set()).add(edge.sqid)
                visible_edges.setdefault(messages[(index + 1) % size].sqid, set()).add(edge.sqid)
                MessageEdge.objects.create(src=message, dst=hidden)
        with actor_context(actor):
            for message in messages:
                row = Message.objects.get(pk=message.pk)
                assert row.threaded_record() is None
                access = dict(post_access=False, moderate_access=False, actor_id=actor.pk)
                expected[row.sqid] = (row.can_edit(**access), row.can_delete(**access),
                                      ThreadFollower.objects.needaction_for_message(row, user=actor))

    schema = addon_schema(messaging_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="messages",
        selection="id can_edit can_delete needaction edges { id }", make_rows=make_rows, actor=actor,
    )
    for row in reads[1].data["messages"]:
        assert (row["can_edit"], row["can_delete"], row["needaction"]) == expected[row["id"]]
        assert {edge["id"] for edge in row["edges"]} == visible_edges[row["id"]]
    assert any(values[2] for values in expected.values())
    assert not any(values[0] or values[1] for values in expected.values())
    read = measure_graphql_document(schema, "{ messages { id edges { id } } }", {}, actor=outsider)
    assert len(read.data["messages"]) == 1
    assert read.data["messages"][0]["edges"] == []
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.parametrize("field", ["pairing_state", "is_syncing"])
@pytest.mark.parametrize("non_user", [False, True])
def test_channel_fields_are_flat(field, non_user, monkeypatch, record_property):
    class SQLLockBackend(locks.LocalLockBackend):
        """Exercise the SQL-probe cost without requiring a PostgreSQL server."""

        def is_held(self, key):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return super().is_held(key)

        def held(self, keys):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return super().held(keys)

    monkeypatch.setattr(locks, "get_lock_backend", lambda: backend)
    backend = SQLLockBackend()
    actor = create_user("channel-list-reader")
    owner = actor
    user = None
    if non_user:
        with system_context(reason="fixtures.load"):
            group = apps.get_model("iam", "Group").objects.create(name="Channel readers")
        actor = SubjectRef.of("auth/group", str(group.pk), "member")
        user = AnonymousUser()

    def make_rows(size):
        for index in range(size):
            channel = make_integration(f"channel-list-{index}", model=Channel, owner=owner)
            if index % 2:
                held.enter_context(locks.task_lock(channel.sync_lock_key()))
            if non_user:
                grant_test_relation(channel.integration_ptr, "viewer", actor)

    schema = addon_schema(messaging_schema.schemas, "console")
    with ExitStack() as held:
        reads = assert_flat_list_queries(
            partial(measure_graphql_document, schema, user=user), root="channels", selection=f"id {field}",
            actor=actor, make_rows=make_rows,
        )
        if field == "is_syncing":
            with actor_context(actor):
                expected = {row.sqid: row.is_syncing for row in Channel.objects.all()}
            assert set(expected.values()) == {False, True}
            assert {row["id"]: row[field] for row in reads[1].data["channels"]} == expected
    record_property("queries_2_and_12", [read.statements for read in reads])


def test_conversation_label_fallback_preserves_system_context():
    with system_context(reason="fixtures.load"):
        thread = Thread.objects.create(title=Fragment.objects.upsert(text="System title"))
        row = Thread.objects.get(pk=thread.pk)
        assert row.actor() is None and current_actor() is None
        assert row.conversation_label(None) == "System title"


def test_live_channel_pairing_states_are_flat(record_property):
    actor = create_user("pairing-list-reader")
    channels = []

    def make_rows(size):
        for index in range(size):
            channels.append(make_integration(
                f"pairing-list-{index}", model=Channel, owner=actor, backend_class="fake_live",
                subscription_state={"own_id": f"account-{index}", "desired": "live"},
                sync_progress={"details": {"pairing": {"state": "duplicate_account"}}},
            ))

    schema = addon_schema(messaging_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="channels", selection="id pairing_state",
        make_rows=make_rows, actor=actor,
    )
    with actor_context(actor):
        expected = {row.sqid: row.pairing().state.name for row in channels}
    assert {row["id"]: row["pairing_state"] for row in reads[1].data["channels"]} == expected
    assert set(expected.values()) == {"DUPLICATE_ACCOUNT"}
    record_property("queries_2_and_12", [read.statements for read in reads])
