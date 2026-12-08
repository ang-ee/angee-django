"""The messaging decision table, sender envelopes and channel-owned thread identity."""

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import transaction
from rebac import (
    PermissionDenied,
    actor_context,
    generic_target,
    system_context,
    to_object_ref,
    to_subject_ref,
)

from angee.base.models.identity import public_id_of
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_platform_admin
from angee.messaging.testing.campaign import grant, make_user
from angee.provenance import schema as provenance_schema

Backend = apps.get_model("storage", "Backend")
Channel = apps.get_model("messaging", "Channel")
Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
MessageEdge = apps.get_model("messaging", "MessageEdge")
MessageStar = apps.get_model("messaging", "MessageStar")
Part = apps.get_model("messaging", "Part")
Party = apps.get_model("parties", "Party")
Reaction = apps.get_model("messaging", "Reaction")
Recipient = apps.get_model("messaging", "Recipient")
Tag = apps.get_model("tags", "Tag")
TagAssignment = apps.get_model("tags", "TagAssignment")
Thread = apps.get_model("messaging", "Thread")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
ThreadFollower = apps.get_model("messaging", "ThreadFollower")
ThreadNotification = apps.get_model("messaging", "ThreadNotification")
Vendor = apps.get_model("integrate", "Vendor")


def assert_access(row, actor, action, allowed):
    """Object checks and SQL scopes must agree on the same row."""
    assert row.with_actor(actor).has_access(action) is allowed, (row._meta.label, actor.username, action)
    assert type(row).objects.including_trashed().with_actor(actor).with_action(action).scoped().filter(
        pk=row.pk,
    ).exists() is allowed


SENDER_HISTORY = "query SenderHistory($model: String!, $id: ID!) { history(model: $model, id: $id) { total } }"


def _handle_history(actor, handle):
    """Read the Handle's changesets through the provenance owner's record gate."""
    result = execute_schema(
        addon_schema(provenance_schema.schemas, "console"), SENDER_HISTORY,
        {"model": "parties.Handle", "id": public_id_of(handle)}, user=actor,
    )
    return result_data(result)["history"]


def test_message_reader_sees_the_sender_envelope_never_the_directory_handle(db):
    owner, reader = (make_user(name) for name in ("sender-source-owner", "sender-source-reader"))
    with system_context(reason="source sender read fixtures"):
        party = Party.objects.create(display_name="Private sender Party", notes="Private", created_by=owner)
        sender = Handle.objects.create(
            platform="email", value="sender@example.test", label="Accounts desk", is_verified=True,
            party=party, party_link_confirmed=True, controller=owner, metadata={"crm": "private"},
            created_by=owner,
        )
        vendor = Vendor.objects.create(slug="sender-source", display_name="Sender source")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        message = Message.objects.create(
            channel=channel, sender=sender, platform="email",
            metadata={"headers": {"From": ["Sender <sender@example.test>"]}},
        )
        tag = Tag.objects.create(name="Operator note")
        (edge,) = TagAssignment.objects.attach("parties/handle", sender.sqid, [tag.sqid])
    channel.integration_ptr.with_actor(owner).grant_record_access("viewer", reader)
    assert_access(message, reader, "read", True)
    assert message.source_header_values("from", actor=reader) == ("Sender <sender@example.test>",)
    # The envelope belongs to the message; the Handle row and everything gated by
    # its read (curated fields, operator tags, change history) stay directory data.
    assert_access(sender, reader, "read", False)
    assert not Handle.objects.with_actor(reader).filter(pk=sender.pk).values("label", "controller").exists()
    assert not TagAssignment.objects.with_actor(reader).filter(pk=edge.pk).exists()
    assert _handle_history(reader, sender) is None
    assert_access(party, reader, "read", False)

    channel.integration_ptr.with_actor(owner).revoke_record_access("viewer", reader)
    with pytest.raises(PermissionDenied):
        message.source_header_values("from", actor=reader)

    # Directory access follows the party, independently of message access.
    party.with_actor(owner).grant_record_access("viewer", reader)
    assert_access(sender, reader, "read", True)
    assert_access(sender, reader, "write", False)
    assert TagAssignment.objects.with_actor(reader).filter(pk=edge.pk).exists()
    assert _handle_history(reader, sender) is not None
    assert_access(party, reader, "read", True)
    assert_access(message, reader, "read", False)


@pytest.mark.parametrize("channel_home", [False, True])
def test_the_policy_decides_every_messaging_permission(db, channel_home):
    """The closed ladder follows each root; personal receipts remain owner-only."""

    owner = make_user("policy-owner")
    roles = ("viewer", "commenter", "editor", "manager")
    seats = {role: make_user(f"policy-{role}") for role in (*roles, "outsider")}
    seats.update(owner=owner, admin=create_platform_admin("policy-admin"), anonymous=AnonymousUser())
    with system_context(reason="fixtures.load"):
        vendor = Vendor.objects.create(slug="policy", display_name="Policy")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        thread = Thread.objects.create(channel=channel) if channel_home else Thread.objects.create(owner=owner)
        message = Message.objects.create(thread=thread)
        trashed = Message.objects.create(thread=thread, is_trashed=True)
        handle = Handle.objects.create(platform="email", value="policy@example.test")
        party = Party.objects.for_user(owner)
        part = Part.objects.create(message=message, type="text/plain")
        recipient = Recipient.objects.create(message=message, handle=handle)
        reaction = Reaction.objects.create(message=message, handle=handle, reaction="ok")
        edge = MessageEdge.objects.create(src=message, dst=trashed, kind="quote")
        follower = ThreadFollower.objects.create(thread=thread, party=party)
        source = ThreadAttachment.objects.create(
            thread=thread, role="source", **generic_target(party).lookups(ThreadAttachment, "target"),
        )
        notice = ThreadNotification.objects.create(thread=thread, message=message, user=owner)
        star = MessageStar.objects.create(message=message, user=owner)
    root = channel.integration_ptr if channel_home else thread
    for role in roles:
        grant(root, role, seats[role])
    for seat, actor in seats.items():
        level = roles.index(seat) + 1 if seat in roles else (4 if seat in {"owner", "admin"} else 0)
        for row in (message, trashed, part, recipient, reaction, edge, follower, source, thread):
            for permission, required in (("read", 1), ("comment", 2), ("write", 3), ("manage", 4)):
                assert_access(row, actor, permission, level >= required)
        for row, create_level, delete_level in (
            (message, 2, 3), (part, 4, 4), (recipient, 4, 4),
            (reaction, 2, 3), (edge, 4, 4), (follower, 2, 3), (source, 3, 3),
        ):
            assert_access(row, actor, "create", level >= create_level)
            assert_access(row, actor, "delete", level >= delete_level)
        assert_access(thread, actor, "share", level >= 4)
        assert_access(thread, actor, "delete", level >= 4)
        for row in (notice, star):
            for permission in ("read", "comment", "write", "manage", "create", "delete"):
                assert_access(row, actor, permission, seat in {"owner", "admin"})


@pytest.mark.parametrize("channel_home", [False, True])
def test_message_edge_delete_requires_its_parent_manager_not_destination_authority(db, channel_home):
    """Edge delete authority follows its root; endpoint deletion owns derived cleanup."""

    owner, destination_owner, editor = (
        make_user(f"edge-delete-{name}") for name in ("owner", "destination-owner", "editor")
    )
    with system_context(reason="fixtures.load"):
        vendor = Vendor.objects.create(slug="edge-delete", display_name="Edge deletion")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        source_thread = Thread.objects.create(channel=channel) if channel_home else Thread.objects.create(owner=owner)
        destination_thread = Thread.objects.create(owner=destination_owner)
        source = Message.objects.create(thread=source_thread)
        destination = Message.objects.create(thread=destination_thread)
        edge = MessageEdge.objects.create(src=source, dst=destination, kind="quote")
    root = channel.integration_ptr if channel_home else source_thread
    grant(root, "viewer", destination_owner)
    grant(root, "editor", editor)
    assert_access(destination, destination_owner, "delete", True)
    for user in (destination_owner, editor):
        assert_access(edge, user, "read", True)
        assert_access(edge, user, "delete", False)
        with pytest.raises(PermissionDenied, match="cannot delete") as refused:
            edge.with_actor(user).delete()
        assert (refused.value.actor, refused.value.action, refused.value.resource) == (
            to_subject_ref(user), "delete", to_object_ref(edge),
        )
        with pytest.raises(PermissionDenied, match="requires an audited system scope"):
            MessageEdge.objects.with_actor(user).filter(pk=edge.pk).delete()
        assert MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert_access(edge, owner, "delete", True)
    with pytest.raises(PermissionDenied, match="requires an audited system scope"):
        edge.with_actor(owner).delete()
    source_id = source.pk
    source.with_actor(owner).delete()
    assert not MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert not Message._base_manager.filter(pk=source_id).exists()
    assert Message._base_manager.filter(pk=destination.pk).exists()


def test_channel_thread_is_ownerless_and_channel_transfer_moves_delete_access(db):
    owner, successor = make_user("channel-owner"), make_user("channel-successor")
    with system_context(reason="test.messaging.channel-thread"):
        vendor = Vendor.objects.create(slug="campaign", display_name="Campaign")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        thread, created = Thread.objects.get_or_create_by_external_id(
            platform="email", external_id="campaign-conversation",
            defaults={"channel": channel, "created_by": owner},
        )
        again, repeated = Thread.objects.get_or_create_by_external_id(
            platform="email", external_id="campaign-conversation", defaults={"channel": channel},
        )
    assert created and not repeated and thread.pk == again.pk
    assert thread.owner_id is None and thread.created_by_id == owner.pk
    assert_access(thread, owner, "delete", True)
    with system_context(reason="test.messaging.channel-transfer"):
        Channel._base_manager.filter(pk=channel.pk).update(owner=successor)
    assert_access(thread, owner, "delete", False)
    assert_access(thread, successor, "delete", True)
    with actor_context(successor):
        Thread.objects.get(pk=thread.pk).delete()
    assert not Thread._base_manager.filter(pk=thread.pk).exists()




def test_channel_identity_creation_rolls_back_as_one_transaction(db):
    owner = make_user("rollback-owner")
    with system_context(reason="test.messaging.rollback"):
        vendor = Vendor.objects.create(slug="rollback", display_name="Rollback")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        with pytest.raises(RuntimeError, match="abort"), transaction.atomic():
            Thread.objects.get_or_create_by_external_id(
                platform="email", external_id="rolled-back", defaults={"channel": channel, "created_by": owner},
            )
            raise RuntimeError("abort")
    assert not Thread._base_manager.filter(external_id="rolled-back").exists()


def test_channel_bound_thread_refuses_an_explicit_personal_owner(db):
    """The channel owns its threads even outside provider identity resolution."""
    owner = make_user("channel-invariant-owner")
    with system_context(reason="test.messaging.channel-invariant"):
        vendor = Vendor.objects.create(slug="channel-invariant", display_name="Channel invariant")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
    with actor_context(owner), pytest.raises(ValidationError, match="owner"):
        Thread.objects.create(channel=channel, owner=owner)


