"""Recipient SQL scope, guarded relations, counts, and destructive graph edges."""

from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from rebac import RelationshipTuple, actor_context, delete_relationship, system_context, to_object_ref, to_subject_ref
from rebac.models import active_relationship_model

from angee.base.models.base import record_display_label
from angee.base.refs import RecordRef, render_reference
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin
from angee.messaging.testing.campaign import grant, make_user
from angee.messaging.testing.chatter.models import ChatterDoc
from angee.messaging.tests.test_messaging_graphql import _schema, _storage_drive, messaging_schema

Channel = apps.get_model("messaging", "Channel")
Fragment = apps.get_model("messaging", "Fragment")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
MessageEdge = apps.get_model("messaging", "MessageEdge")
MessageStar = apps.get_model("messaging", "MessageStar")
Part = apps.get_model("messaging", "Part")
Party = apps.get_model("parties", "Party")
Reaction = apps.get_model("messaging", "Reaction")
Recipient = apps.get_model("messaging", "Recipient")
StorageFile = apps.get_model("storage", "File")
Thread = apps.get_model("messaging", "Thread")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
ThreadFollower = apps.get_model("messaging", "ThreadFollower")
ThreadNotification = apps.get_model("messaging", "ThreadNotification")
Vendor = apps.get_model("integrate", "Vendor")


@pytest.fixture(scope="module")
def campaign_schema():
    """Reuse the messaging suite's merged console composition."""
    return _schema()


def test_message_only_reader_gets_identity_for_private_to_one_relations(
    db, campaign_schema, tmp_path,
):
    viewer, owner = make_user("message-viewer"), make_user("private-owner")
    with system_context(reason="test.messaging.graphql.relations"):
        vendor = Vendor.objects.create(slug="private-relations", display_name="Private")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        thread = Thread.objects.create(owner=owner)
        parent = Message.objects.create(thread=thread, channel=channel)
        sender = Handle.objects.create(platform="email", value="hidden@example.com", created_by=owner)
        message = Message.objects.create(thread=thread, channel=channel, parent=parent, sender=sender)
        Recipient.objects.create(message=message, handle=sender)
        hidden_parent = Part.objects.create(message=parent, position=0)
        _storage_drive(tmp_path, owner=owner)
        private_file, _created = StorageFile.objects.ingest_bytes(b"Private attachment", filename="private.txt")
        Part.objects.create(message=message, parent=hidden_parent, position=0, file=private_file)
    grant(message, "reader", viewer)
    result = result_data(execute_schema(campaign_schema, """
        query Read($id: String!) {
          messages_by_pk(id: $id) {
            id thread { id } channel { id } parent { id } sender { id }
            recipients { handle { id } }
          }
          parts(where: {message: {_eq: $id}}) { parent { id } file { id } }
        }
    """, {"id": message.sqid}, user=viewer))
    assert result["messages_by_pk"] == {
        "id": message.sqid, "thread": {"id": thread.sqid}, "channel": {"id": channel.sqid},
        "parent": {"id": parent.sqid}, "sender": {"id": sender.sqid},
        "recipients": [{"handle": {"id": sender.sqid}}],
    }
    assert result["parts"] == [{"parent": {"id": hidden_parent.sqid}, "file": {"id": str(private_file.sqid)}}]


def test_fragment_counts_include_only_readable_messages_and_parts(db, campaign_schema):
    viewer = make_user("fragment-viewer")
    with system_context(reason="test.messaging.graphql.fragment"):
        shared = Fragment.objects.upsert(text="Shared content")
        visible, hidden = Message.objects.create(), Message.objects.create()
        for message in (visible, hidden):
            Part.objects.create(message=message, fragment=shared, position=0)
    grant(visible, "reader", viewer)
    result = result_data(execute_schema(campaign_schema, """
        query { parts { fragment { part_count message_count } } }
    """, user=viewer))
    assert result["parts"] == [{"fragment": {"part_count": 1, "message_count": 1}}]


@pytest.mark.parametrize("endpoint", [0, 1])
def test_generic_message_delete_removes_cross_channel_quote_for_either_endpoint_owner(
    db, campaign_schema, endpoint,
):
    owners = [make_user(f"delete-endpoint-{index}") for index in range(2)]
    with system_context(reason="test.messaging.graphql.edge-delete"):
        vendor = Vendor.objects.create(slug="quote-delete", display_name="Quote delete")
        channels = [Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual") for owner in owners]
        messages = [Message.objects.create(channel=channel) for channel in channels]
        edge = MessageEdge.objects.create(src=messages[0], dst=messages[1], kind="quote")
    result = result_data(execute_schema(campaign_schema, """
        mutation Delete($id: String!) { delete_messages_by_pk(id: $id) { id } }
    """, {"id": messages[endpoint].sqid}, user=owners[endpoint]))
    assert result["delete_messages_by_pk"] == {"id": messages[endpoint].sqid}
    assert not MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert not Message._base_manager.filter(pk=messages[endpoint].pk).exists()
    assert Message._base_manager.filter(pk=messages[1 - endpoint].pk).exists()


@pytest.mark.parametrize("size", [1, 5, 10])
def test_inbox_scopes_recipients_in_sql_and_batches_record_pointers(
    db, campaign_schema, django_assert_max_num_queries, size,
):
    recipient, other, reader = (make_user(name) for name in ("inbox-recipient", "other-recipient", "record-reader"))
    with system_context(reason="test.messaging.graphql.inbox"):
        record = ChatterDoc.objects.create(title="Inbox pointer")
        attachment = ThreadAttachment.objects.ensure_for_record(record)
        notices = []
        for _ in range(size):
            message = Message.objects.create(thread=attachment.thread)
            notices.append(ThreadNotification.objects.create(message=message, thread=attachment.thread,
                                                             attachment=attachment, user=recipient))
            ThreadNotification.objects.create(message=message, thread=attachment.thread,
                                              attachment=attachment, user=other)
    grant(record, "reader", recipient)
    grant(record, "reader", reader)
    query = """query {
        thread_notifications { id read_at message { id display_name attachment { record_id model_label } } }
    }"""
    result_data(execute_schema(campaign_schema, query, user=recipient))
    with patch.object(ChatterDoc, "thread_reader_allowed", autospec=True,
                      side_effect=ChatterDoc.thread_reader_allowed) as check:
        # Review handover's warm whole-request budget: 26 at N=1, 5 and 10.
        with django_assert_max_num_queries(26):
            data = result_data(execute_schema(campaign_schema, query, user=recipient))
    assert {row["id"] for row in data["thread_notifications"]} == {row.sqid for row in notices}
    assert all(row["read_at"] is None for row in data["thread_notifications"])
    assert all(row["message"]["attachment"]["record_id"] == record.sqid for row in data["thread_notifications"])
    assert check.call_count == 1
    for actor in (reader, create_platform_admin("inbox-admin")):
        assert result_data(execute_schema(campaign_schema, query, user=actor))["thread_notifications"] == []
    with system_context(reason="test.messaging.graphql.revoke"):
        delete_relationship(
            RelationshipTuple(resource=to_object_ref(record), relation="reader", subject=to_subject_ref(recipient)),
        )
    revoked = result_data(execute_schema(campaign_schema, query, user=recipient))["thread_notifications"]
    assert {row["id"] for row in revoked} == {row.sqid for row in notices}
    identities = {row.sqid: row.message_id for row in notices}
    for row in revoked:
        message_id = str(Message(pk=identities[row["id"]]).sqid)
        assert row["message"] == {
            "id": message_id, "display_name": f"messaging.Message {message_id}", "attachment": None,
        }


def test_thread_attachment_projects_its_record_only_to_the_record_reader(db, campaign_schema):
    """A thread reader sees the attachment edge; its record's identity needs the record's own read."""
    recipient = make_user("attachment-thread-reader")
    with system_context(reason="test.messaging.graphql.attachment-record"):
        record = ChatterDoc.objects.create(title="Gated record")
        attachment = ThreadAttachment.objects.ensure_for_record(record)
        message = Message.objects.create(thread=attachment.thread)
        notice = ThreadNotification.objects.create(
            message=message, thread=attachment.thread, attachment=attachment, user=recipient,
        )
    grant(attachment.thread, "reader", recipient)
    query = "query { thread_notifications { attachment { label record_model record_id } } }"
    mutation = """mutation Ack($id: ID!) {
        mark_thread_notification_read(id: $id) { attachment { label record_model record_id } }
    }"""
    hidden = {"label": attachment.label, "record_model": None, "record_id": None}
    assert result_data(execute_schema(campaign_schema, query, user=recipient))["thread_notifications"] == [
        {"attachment": hidden},
    ]
    acked = result_data(execute_schema(campaign_schema, mutation, {"id": notice.sqid}, user=recipient))
    assert acked["mark_thread_notification_read"]["attachment"] == hidden
    grant(record, "reader", recipient)
    shown = {"label": attachment.label, "record_model": "chatterdemo.ChatterDoc", "record_id": record.sqid}
    assert result_data(execute_schema(campaign_schema, query, user=recipient))["thread_notifications"] == [
        {"attachment": shown},
    ]
    acked = result_data(execute_schema(campaign_schema, mutation, {"id": notice.sqid}, user=recipient))
    assert acked["mark_thread_notification_read"]["attachment"] == shown


def test_notification_by_id_and_aggregate_use_recipient_permission(db, campaign_schema):
    recipient, owner = make_user("private-inbox"), make_user("thread-reader")
    with system_context(reason="test.messaging.graphql.inbox-scope"):
        thread = Thread.objects.create(owner=owner)
        message = Message.objects.create(thread=thread)
        notice = ThreadNotification.objects.create(thread=thread, message=message, user=recipient)
    assert notice.with_actor(owner).has_access("read")
    query = """query Notice($id: String!) {
        thread_notifications_by_pk(id: $id) { id }
        thread_notifications_aggregate { aggregate { count } }
    }"""
    for actor, expected in ((owner, None), (recipient, {"id": notice.sqid})):
        data = result_data(execute_schema(campaign_schema, query, {"id": notice.sqid}, user=actor))
        assert data["thread_notifications_by_pk"] == expected
        assert data["thread_notifications_aggregate"]["aggregate"]["count"] == int(expected is not None)


def test_notification_acknowledgement_returns_validation_for_foreign_or_missing_ids(db, campaign_schema):
    recipient, stranger = make_user("ack-recipient"), make_user("ack-stranger")
    with system_context(reason="test.messaging.graphql.ack"):
        thread = Thread.objects.create()
        message = Message.objects.create(thread=thread)
        notice = ThreadNotification.objects.create(thread=thread, message=message, user=recipient)
        vanished = ThreadNotification.objects.create(thread=thread, message=Message.objects.create(), user=recipient)
        missing_id = vanished.sqid
        vanished.delete()
    mutation = """mutation Ack($id: ID!) { mark_thread_notification_read(id: $id) { id read_at } }"""
    for actor, public_id in ((stranger, notice.sqid), (create_platform_admin("ack-admin"), notice.sqid),
                             (recipient, missing_id)):
        result = execute_schema(campaign_schema, mutation, {"id": public_id}, user=actor)
        assert result.errors
        assert all(error.extensions.get("code") == "VALIDATION" for error in result.errors)
    data = result_data(execute_schema(campaign_schema, mutation, {"id": notice.sqid}, user=recipient))
    assert data["mark_thread_notification_read"]["read_at"] is not None


@pytest.mark.parametrize("projection,fields", [
    ("ThreadAttachmentType", ("thread",)),
    ("ThreadFollowerType", ("thread", "attachment", "last_read_message")),
    ("MessageEdgeType", ("src", "dst")),
    ("MessageStarType", ("message",)),
    ("RecipientType", ("handle",)),
    ("ReactionType", ("handle",)),
    ("RecordThreadNotificationType", ("message", "follower")),
])
def test_unlisted_projection_types_regate_sudo_cached_relations(activity_catalog, projection, fields):
    """Invoke the installed fields, including types reached only inside chatter."""
    viewer, owner = make_user("projection-viewer"), make_user("projection-owner")
    with system_context(reason="test.messaging.graphql.cached-relations"):
        thread = Thread.objects.create(owner=owner)
        message = Message.objects.create(thread=thread)
        other = Message.objects.create(thread=thread)
        handle = Handle.objects.create(platform="email", value="hidden-handle@example.com", created_by=owner)
        attachment = ThreadAttachment.objects.create(
            thread=thread, role="source", content_type=ContentType.objects.get_for_model(Thread), object_id=thread.pk,
        )
        follower = ThreadFollower.objects.create(thread=thread, attachment=attachment,
                                                 party=Party.objects.for_user(viewer), last_read_message=message)
        hidden_follow = ThreadFollower.objects.create(thread=thread, party=Party.objects.for_user(owner))
        rows = {
            "ThreadAttachmentType": attachment,
            "ThreadFollowerType": follower,
            "MessageEdgeType": MessageEdge.objects.create(src=message, dst=other, kind="quote"),
            "MessageStarType": MessageStar.objects.create(message=message, user=viewer),
            "RecipientType": Recipient.objects.create(message=message, handle=handle),
            "ReactionType": Reaction.objects.create(message=message, handle=handle, reaction="ok"),
            "RecordThreadNotificationType": ThreadNotification.objects.create(
                thread=thread, message=message, follower=hidden_follow, user=viewer,
            ),
        }
        row = type(rows[projection])._base_manager.select_related(*fields).get(pk=rows[projection].pk)
    if projection in {"ThreadAttachmentType", "MessageEdgeType", "ReactionType"}:
        grant(row, "reader", viewer)
    elif projection == "RecipientType":
        grant(message, "reader", viewer)  # A recipient row is read through its message or thread.
    assert row.with_actor(viewer).has_access("read")
    with actor_context(viewer):
        definition = getattr(messaging_schema, projection).__strawberry_definition__
        for name in fields:
            reference = definition.get_field(name).base_resolver(row)
            target = getattr(row, name)
            assert reference.pk == target.pk, (projection, name)
            assert record_display_label(reference) == render_reference(
                target._meta.label, RecordRef.from_instance(target).public_id,
            )
            assert all(
                getattr(reference, field.attname) is None
                for field in reference._meta.concrete_fields if not field.primary_key
            ), (projection, name)


def test_deleting_a_native_thread_does_not_leave_admin_only_message_orphans(db, campaign_schema):
    owner = make_user("thread-teardown-owner")
    reader = make_user("thread-teardown-reader")
    with system_context(reason="test.messaging.graphql.thread-teardown"):
        thread = Thread.objects.create(owner=owner)
        message = Message.objects.create(thread=thread)
        part = Part.objects.create(message=message, position=0)
        follower = ThreadFollower.objects.create(thread=thread, party=Party.objects.for_user(reader))
    grant(thread, "reader", reader)
    grant(message, "reader", reader)
    relationships = active_relationship_model().objects
    grants = [relationships.filter(resource_type=ref.resource_type, resource_id=ref.resource_id)
              for ref in (to_object_ref(thread), to_object_ref(message))]
    assert all(rows.exists() for rows in grants)
    query = """
        mutation Delete($id: String!) { delete_threads_by_pk(id: $id) { id } }
    """
    denied = execute_schema(campaign_schema, query, {"id": thread.sqid}, user=reader)
    assert denied.errors
    assert [error.extensions["code"] for error in denied.errors] == ["PERMISSION_DENIED"]
    assert all(type(row)._base_manager.filter(pk=row.pk).exists() for row in (thread, message, part, follower))
    assert all(rows.exists() for rows in grants)
    result = result_data(execute_schema(campaign_schema, query, {"id": thread.sqid}, user=owner))
    assert result["delete_threads_by_pk"] == {"id": thread.sqid}
    assert not Message._base_manager.filter(pk=message.pk).exists()
    assert not Thread._base_manager.filter(pk=thread.pk).exists()
    assert not Part._base_manager.filter(pk=part.pk).exists()
    assert not ThreadFollower._base_manager.filter(pk=follower.pk).exists()
    assert not any(rows.exists() for rows in grants)
