"""Thread-parent and notification invariants through real ORM writers and read scopes."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import OperationalError, close_old_connections, connection, models, transaction
from django.utils import timezone
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    delete_relationship,
    generic_target,
    system_context,
    to_object_ref,
    to_subject_ref,
)
from rebac.backends import reset_backend
from rebac.schema import parse_zed
from rebac.testing import install_schema

from angee.base.models.rules import lock_binding_targets
from angee.base.signals import mute_changes
from angee.base.testing.permissions import grant_test_relation
from angee.integrate.testing.records import make_integration
from angee.messaging.backends import ParsedMessage, ParsedPart
from angee.messaging.testing.chatter.models import ChatterDoc
from angee.provenance.context import changeset

Channel = apps.get_model("messaging", "Channel")
Thread = apps.get_model("messaging", "Thread")
Message = apps.get_model("messaging", "Message")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
ThreadNotification = apps.get_model("messaging", "ThreadNotification")
Party = apps.get_model("parties", "Party")

# Exercise the parent projection independently of the set of optional record
# addons a host installs. These are real field backings and native SQL scopes.
PARENT_POLICY = """
definition auth/user {}
definition parties/party {
    relation viewer: auth/user
    permission read = viewer
}
definition chatterdemo/doc {
    relation viewer: auth/user
    permission read = viewer
}
definition integrate/integration {
    relation owner: auth/user // rebac:field=owner
    permission read = owner
}
definition messaging/channel {
    relation parent: integrate/integration // rebac:field=integration_ptr
    permission read = parent->read
}
definition messaging/thread {
    relation viewer: auth/user
    relation record: parties/party // rebac:field=parent
    relation chatter: chatterdemo/doc // rebac:field=parent
    relation channel: integrate/integration // rebac:field=parent
    permission read = viewer + record->read + chatter->read + channel->read
}
definition messaging/message {
    relation thread: messaging/thread // rebac:field=parent
    relation record: parties/party // rebac:field=parent
    relation chatter: chatterdemo/doc // rebac:field=parent
    relation channel: integrate/integration // rebac:field=parent
    permission read = thread->read + record->read + chatter->read + channel->read
}
definition messaging/thread_notification {
    relation owner: auth/user // rebac:field=user
    permission read = owner
    permission write = owner
}
"""


@pytest.fixture
def world(db):
    install_schema(parse_zed(PARENT_POLICY))
    try:
        with (
            system_context(reason="fixtures.load"),
            mute_changes(),
            changeset(
                fresh=True,
                change_reason="messaging parent contracts",
                process=True,
            ),
        ):
            user = get_user_model().objects.create_user(audience="member", username="parent-reader")
            other = get_user_model().objects.create_user(audience="member", username="parent-other")
            channel = make_integration("parent-channel", model=Channel)
            record = Party._base_manager.create()
            other_record = Party._base_manager.create()
            thread = Thread._base_manager.create(parent=record)
            message = Message._base_manager.create(thread=thread, status="synced")
            attachment = ThreadAttachment._base_manager.create(
                thread=thread,
                **generic_target(record).lookups(ThreadAttachment, "target"),
            )
            notification = ThreadNotification._base_manager.create(
                user=user,
                thread=thread,
                message=message,
                attachment=attachment,
            )
            yield SimpleNamespace(
                user=user,
                other=other,
                channel=channel,
                record=record,
                other_record=other_record,
                thread=thread,
                message=message,
                attachment=attachment,
                notification=notification,
            )
    finally:
        reset_backend()


def identity(row, name):
    return getattr(row, f"{name}_content_type_id"), getattr(row, f"{name}_object_id")


@pytest.mark.parametrize("kind", ("record", "channel", "parentless", "private_source"))
@pytest.mark.parametrize("bulk", (False, True))
def test_every_family_member_uses_the_thread_parent(world, kind, bulk):
    values = {
        "record": {"parent": world.record},
        "channel": {"channel": world.channel},
        "parentless": {},
        "private_source": {"channel": world.channel, "parent": None},
    }[kind]
    thread = Thread(**values)
    if bulk:
        Thread._base_manager.bulk_create([thread])
    else:
        thread.save()
    message = Message(thread=thread)
    if bulk:
        Message._base_manager.bulk_create([message])
    else:
        message.save()
    target = generic_target(world.record if kind == "record" else thread)
    expected = target.content_type.pk, target.object_id
    assert identity(message, "parent") == expected
    if kind == "channel":
        assert identity(thread, "parent") == (
            generic_target(world.channel).content_type.pk,
            world.channel.pk,
        )
    if kind in {"parentless", "private_source"}:
        assert identity(thread, "parent") == (None, None)
    handle = apps.get_model("parties", "Handle")._base_manager.create(platform="email", value="reader@example.com")
    children = [
        apps.get_model("messaging", "Part")(message=message),
        apps.get_model("messaging", "Reaction")(message=message, reaction="like"),
        apps.get_model("messaging", "Recipient")(message=message, handle=handle),
        apps.get_model("messaging", "MessageEdge")(src=message, dst=world.message),
        apps.get_model("messaging", "ThreadFollower")(thread=thread, party=world.record),
        ThreadAttachment(
            thread=thread,
            role="source",
            **generic_target(world.record).lookups(ThreadAttachment, "target"),
        ),
    ]
    for child in children:
        if bulk:
            type(child)._base_manager.bulk_create([child])
        else:
            child.save()
        child.refresh_from_db()
        assert identity(child, "parent") == expected


def test_non_channel_integration_is_not_a_parent(world):
    integration = make_integration("not-a-channel")
    with pytest.raises(ValidationError, match="must be a messaging channel"):
        Thread._base_manager.create(parent=integration)


def test_conversation_only_reader_keeps_messages_and_parentless_inbox(world):
    for values in ({"channel": world.channel}, {}, {"channel": world.channel, "parent": None}):
        thread = Thread._base_manager.create(**values)
        message = Message._base_manager.create(thread=thread)
        notice = ThreadNotification._base_manager.create(user=world.user, message=message, thread=thread)
        grant_test_relation(thread, "viewer", world.user)
        assert not Channel.objects.with_actor(world.user).filter(pk=world.channel.pk).exists()
        assert Message.objects.with_actor(world.user).filter(pk=message.pk).exists()
        assert ThreadNotification.objects.with_actor(world.user).inbox().filter(pk=notice.pk).exists()
        assert ThreadNotification.objects.message_pointers([notice], world.user)[notice.pk].pk == message.pk


def test_inbox_tracks_message_parent_revocation_and_moves(world):
    grant_test_relation(world.record, "viewer", world.user)
    inbox = ThreadNotification.objects.with_actor(world.user).inbox()
    assert list(inbox.values_list("pk", flat=True)) == [
        world.notification.pk,
    ]
    assert not ThreadNotification.objects.with_actor(world.other).inbox().exists()
    # The parent move is an owner write. The notification and its thread still
    # point at the readable old record; only the returned message's parent decides.
    with system_context(reason="merge"):
        Message._base_manager.filter(pk=world.message.pk).update(
            **generic_target(world.other_record).lookups(Message, "parent"),
        )
    assert not inbox.exists()
    assert ThreadNotification.objects.message_pointers([world.notification], world.user) == {}
    grant_test_relation(world.other_record, "viewer", world.user)
    assert inbox.exists()
    delete_relationship(
        RelationshipTuple(
            resource=to_object_ref(world.other_record),
            relation="viewer",
            subject=to_subject_ref(world.user),
        )
    )
    assert not inbox.exists()


def test_forged_notification_pointer_is_hidden(world):
    grant_test_relation(world.record, "viewer", world.user)
    hidden_thread = Thread._base_manager.create(parent=world.other_record)
    hidden = Message._base_manager.create(thread=hidden_thread)
    # Corrupt stored data deliberately, past the guarded managers, to prove the
    # read boundary holds even before a bad historic pointer is removed.
    models.QuerySet(model=ThreadNotification).filter(pk=world.notification.pk).update(message_id=hidden.pk)
    assert not ThreadNotification.objects.with_actor(world.user).inbox().exists()
    assert ThreadNotification.objects.message_pointers([world.notification], world.user) == {}


WRITES = ("save", "save_base", "raw", "native_raw", "update", "bulk_update", "conflict", "update_or_create", "async")


def write(row, values, path, manager):
    for name, value in values.items():
        setattr(row, name, value)
    rows = manager.filter(pk=row.pk)
    if path == "save":
        row.save(update_fields=values)
    elif path == "save_base":
        row.save_base(update_fields=values)
    elif path == "raw":
        row.save_base(raw=True, update_fields=values)
    elif path == "native_raw":
        with transaction.atomic():
            models.Model.save_base(row, raw=True, update_fields=values)
    elif path == "update":
        rows.update(**values)
    elif path == "bulk_update":
        rows.bulk_update([row], list(values))
    elif path == "conflict":
        rows.bulk_create([row], update_conflicts=True, update_fields=list(values), unique_fields=["pk"])
    elif path == "update_or_create":
        manager.update_or_create(pk=row.pk, defaults=values)
    else:
        async_to_sync(row.asave)(update_fields=values)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", WRITES)
@pytest.mark.parametrize("manager_name", ("objects", "_base_manager"))
@pytest.mark.parametrize("parentless", (False, True))
def test_parent_is_immutable_on_every_write(world, path, manager_name, parentless):
    row = Thread._base_manager.create(parent=None) if parentless else world.thread
    before = identity(row, "parent")
    with pytest.raises(ValidationError):
        write(row, {"parent_object_id": world.other_record.pk}, path, getattr(Thread, manager_name))
    row.refresh_from_db()
    assert identity(row, "parent") == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", WRITES)
@pytest.mark.parametrize("manager_name", ("objects", "_base_manager"))
@pytest.mark.parametrize("field", ("user", "message", "thread", "attachment"))
def test_notification_bindings_are_immutable_on_every_write(world, path, manager_name, field):
    row = world.notification
    before = getattr(row, f"{field}_id")
    value = None if field == "attachment" else before + 1000
    with pytest.raises(ValidationError):
        write(row, {f"{field}_id": value}, path, getattr(ThreadNotification, manager_name))
    row.refresh_from_db()
    assert getattr(row, f"{field}_id") == before


@pytest.mark.parametrize("bulk", (False, True))
def test_mismatched_notification_bindings_are_refused_on_insert(world, bulk):
    other_thread = Thread._base_manager.create(parent=None)
    row = ThreadNotification(user=world.other, thread=other_thread, message=world.message)
    with pytest.raises(ValidationError, match="message's thread"):
        if bulk:
            ThreadNotification._base_manager.bulk_create([row])
        else:
            row.save()


def test_a_record_parent_thread_cannot_be_named_as_parent_even_by_a_move(world):
    other_thread = Thread._base_manager.create(parent=None)
    message = Message._base_manager.create(thread=other_thread)
    with (
        system_context(reason="merge"),
        pytest.raises(ValidationError, match="without a parent or bound to a channel"),
    ):
        Message._base_manager.filter(pk=message.pk).update(**generic_target(world.thread).lookups(Message, "parent"))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", WRITES)
@pytest.mark.parametrize("manager_name", ("objects", "_base_manager"))
def test_access_parents_are_binding_keys_on_every_write(world, path, manager_name):
    part = apps.get_model("messaging", "Part")._base_manager.create(message=world.message)
    reaction = apps.get_model("messaging", "Reaction")._base_manager.create(message=world.message, reaction="like")
    follower = apps.get_model("messaging", "ThreadFollower")._base_manager.create(
        thread=world.thread,
        party=world.record,
    )
    edge = apps.get_model("messaging", "MessageEdge")._base_manager.create(src=world.message, dst=world.message)
    handle = apps.get_model("parties", "Handle")._base_manager.create(platform="email", value="parent@example.com")
    recipient = apps.get_model("messaging", "Recipient")._base_manager.create(message=world.message, handle=handle)
    for row in (world.message, world.attachment, part, reaction, follower, edge, recipient):
        before = identity(row, "parent")
        with pytest.raises((ValidationError, PermissionDenied)):
            write(row, {"parent_object_id": world.other_record.pk}, path, getattr(type(row), manager_name))
        row.refresh_from_db()
        assert identity(row, "parent") == before


def test_source_correction_moves_access_parents_under_the_declared_verb(world):
    first = Thread._base_manager.create(channel=world.channel)
    second = Thread._base_manager.create(channel=world.channel)
    message = Message._base_manager.create(channel=world.channel, thread=first, status="synced")
    part = apps.get_model("messaging", "Part")._base_manager.create(message=message)
    reaction = apps.get_model("messaging", "Reaction")._base_manager.create(message=message, reaction="like")
    edge = apps.get_model("messaging", "MessageEdge")._base_manager.create(src=message, dst=world.message)
    Message.objects.correct_source_thread(message, channel=world.channel, expected_thread=first, thread=second)
    for row in (message, part, reaction, edge):
        row.refresh_from_db()
        assert identity(row, "parent") == (ContentType.objects.get_for_model(Thread).pk, second.pk)


def test_ingest_binds_a_reserved_message_and_its_parts(world):
    parsed = ParsedMessage(external_id="parent-ingest", platform="email", body=ParsedPart(text="Parented body"))
    [message] = Message.objects.ingest([parsed], channel=world.channel, quote_edges=False, historical=True)
    assert message.thread_id is not None
    assert identity(message, "parent") == (ContentType.objects.get_for_model(Thread).pk, message.thread_id)
    assert list(message.parts.values_list("parent_content_type_id", "parent_object_id")) == [
        identity(message, "parent")
    ]
    [again] = Message.objects.ingest([parsed], channel=world.channel, quote_edges=False, historical=True)
    assert again.pk == message.pk


def test_standalone_provider_event_children_keep_the_channel_parent(world):
    message = Message._base_manager.create(channel=world.channel)
    part = apps.get_model("messaging", "Part")._base_manager.create(message=message)
    edge = apps.get_model("messaging", "MessageEdge")._base_manager.create(src=message, dst=world.message)
    expected = generic_target(world.channel)
    for row in (message, part, edge):
        assert identity(row, "parent") == (expected.content_type.pk, expected.object_id)


@pytest.mark.parametrize("direct", (False, True))
def test_record_merge_moves_access_parents_without_rehoming_the_retained_thread(world, direct):
    old = ChatterDoc.objects.create(title="Old parent")
    new = ChatterDoc.objects.create(title="Surviving parent")
    thread = Thread.objects.ensure_chatter(old)
    message = Message._base_manager.create(thread=thread)
    part = apps.get_model("messaging", "Part")._base_manager.create(message=message)
    old_parent = identity(thread, "parent")
    if direct:
        Thread.objects.ensure_chatter(new).fold([thread])
    else:
        Thread.merge_contract(None, Thread._base_manager.filter(pk=thread.pk), survivor=new)
    target = generic_target(new)
    for row in (message, part):
        row.refresh_from_db()
        assert identity(row, "parent") == (target.content_type.pk, target.object_id)
    thread.refresh_from_db()
    assert identity(thread, "parent") == old_parent
    later = Message._base_manager.create(thread=thread)
    assert identity(later, "parent") == (target.content_type.pk, target.object_id)


def test_retired_chatter_teardown_preserves_immutable_notification_identity(world):
    old = ChatterDoc.objects.create(title="Retired record")
    new = ChatterDoc.objects.create(title="Surviving record")
    old_thread = Thread.objects.ensure_chatter(old)
    new_thread = Thread.objects.ensure_chatter(new)
    message = Message._base_manager.create(thread=old_thread)
    acknowledged_at = timezone.now()
    notice = ThreadNotification._base_manager.create(
        user=world.user,
        message=message,
        thread=old_thread,
        read_at=acknowledged_at,
    )
    grant_test_relation(new, "viewer", world.user)
    new_thread.fold([old_thread])
    assert ThreadNotification.objects.for_record(new, user=world.user).filter(pk=notice.pk).exists()
    Thread.objects.teardown_for_target(old)
    notice.refresh_from_db()
    assert (notice.user_id, notice.message_id, notice.thread_id) == (world.user.pk, message.pk, old_thread.pk)
    assert notice.read_at == acknowledged_at
    assert notice.attachment_id is None
    pointer = ThreadNotification.objects.message_pointers([notice], world.user)[notice.pk]
    assert pointer._inbox_record == new_thread.record_ref


def test_attachment_move_cannot_escape_the_notifications_thread_group(world):
    other = Thread._base_manager.create(parent=world.other_record)
    attachment = ThreadAttachment._base_manager.create(
        thread=other,
        **generic_target(world.other_record).lookups(ThreadAttachment, "target"),
    )
    with (
        system_context(reason="messaging.record_thread.teardown"),
        pytest.raises(ValidationError, match="immutable"),
    ):
        ThreadNotification._base_manager.filter(pk=world.notification.pk).update(attachment=attachment)
    world.notification.refresh_from_db()
    assert world.notification.attachment_id == world.attachment.pk
    with pytest.raises(ValidationError, match="thread group"):
        ThreadNotification._base_manager.create(
            user=world.user, message=world.message, thread=world.thread, attachment=attachment,
        )


def test_schema_has_no_top_level_family_collections():
    from angee.messaging.schema import schemas

    query_fields = {
        field.graphql_name or field.python_name
        for query in schemas["console"]["query"]
        for field in query.__strawberry_definition__.fields
    }
    for family in ("parts", "reactions", "thread_followers", "recipients", "message_edges", "thread_attachments"):
        assert not any(name == family or name.startswith(f"{family}_") for name in query_fields)


@pytest.mark.django_db(transaction=True)
def test_binding_and_rehoming_share_the_same_sqlite_safe_lock(world):
    if connection.vendor != "sqlite":
        pytest.skip("SQLite writer-reservation interleaving")
    thread = Thread._base_manager.create(parent=None)
    locked, refused = Event(), Event()
    ready = Barrier(2)

    def bind():
        close_old_connections()
        try:
            with system_context(reason="fixtures.load"):
                ready.wait(timeout=10)  # Both native bypass audit rows precede the contested transaction.
                with lock_binding_targets([thread]):
                    locked.set()
                    assert refused.wait(10)
                    return Message._base_manager.create(thread_id=thread.pk).pk
        finally:
            close_old_connections()

    def reparent():
        close_old_connections()
        try:
            with system_context(reason="fixtures.load"):
                ready.wait(timeout=10)
                assert locked.wait(10)
                with connection.cursor() as cursor:
                    cursor.execute("PRAGMA busy_timeout = 50")
                try:
                    Thread._base_manager.filter(pk=thread.pk).update(
                        **generic_target(world.record).lookups(Thread, "parent"),
                    )
                except (ValidationError, OperationalError) as error:
                    if isinstance(error, OperationalError):
                        assert connection.vendor == "sqlite" and "locked" in str(error).lower()
                    return
                pytest.fail("A concurrent parent write committed after a parent binding.")
        finally:
            refused.set()
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(bind), pool.submit(reparent)
        second.result(timeout=20)
        message_id = first.result(timeout=20)
    thread.refresh_from_db()
    assert identity(thread, "parent") == (None, None)
    assert identity(Message._base_manager.get(pk=message_id), "parent") == (
        ContentType.objects.get_for_model(Thread).pk,
        thread.pk,
    )
    with pytest.raises(ValidationError):
        Thread._base_manager.filter(pk=thread.pk).update(**generic_target(world.record).lookups(Thread, "parent"))
