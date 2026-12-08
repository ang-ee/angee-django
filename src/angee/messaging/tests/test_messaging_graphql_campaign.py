"""Recipient SQL scope, guarded relations, counts, and destructive graph edges."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    actor_context,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
)
from rebac.models import PermissionAuditEvent, active_relationship_model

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


def test_thread_reader_gets_identity_for_private_to_one_relations(
    db, campaign_schema, tmp_path,
):
    viewer, owner = make_user("message-viewer"), make_user("private-owner")
    with system_context(reason="fixtures.load"):
        vendor = Vendor.objects.create(slug="private-relations", display_name="Private")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        thread = Thread.objects.create(owner=owner)
        reply_to = Message.objects.create(thread=thread, channel=channel)
        sender = Handle.objects.create(platform="email", value="hidden@example.com", created_by=owner)
        message = Message.objects.create(thread=thread, channel=channel, reply_to=reply_to, sender=sender)
        Recipient.objects.create(message=message, handle=sender)
        hidden_parent = Part.objects.create(message=reply_to, position=0)
        _storage_drive(tmp_path, owner=owner)
        private_file, _created = StorageFile.objects.ingest_bytes(b"Private attachment", filename="private.txt")
        private_file = private_file.occurrence(message.parent)
        Part.objects.create(message=message, parent_part=hidden_parent, position=0, file=private_file)
    grant(thread, "viewer", viewer)
    result = result_data(
        execute_schema(
            campaign_schema,
            """
        query Read($id: String!) {
          messages_by_pk(id: $id) {
            id thread { id } channel { id } reply_to { id } sender { id }
            recipients { handle { id } }
            parts { parent_part { id } file { id } }
          }
        }
    """,
            {"id": message.sqid},
            user=viewer,
        )
    )
    assert result["messages_by_pk"] == {
        "id": message.sqid,
        "thread": {"id": thread.sqid},
        "channel": {"id": channel.sqid},
        "reply_to": {"id": reply_to.sqid},
        "sender": {"id": sender.sqid},
        "recipients": [{"handle": {"id": sender.sqid}}],
        "parts": [{"parent_part": {"id": hidden_parent.sqid}, "file": {"id": str(private_file.sqid)}}],
    }


def test_fragment_counts_include_only_readable_messages_and_parts(db, campaign_schema):
    viewer = make_user("fragment-viewer")
    with system_context(reason="fixtures.load"):
        shared = Fragment.objects.upsert(text="Shared content")
        visible = Message.objects.create(thread=Thread.objects.create())
        hidden = Message.objects.create(thread=Thread.objects.create())
        for message in (visible, hidden):
            Part.objects.create(message=message, fragment=shared, position=0)
    grant(visible.thread, "viewer", viewer)
    result = result_data(execute_schema(campaign_schema, """
        query { messages { parts { fragment { part_count message_count } } } }
    """, user=viewer))
    assert result["messages"] == [{"parts": [{"fragment": {"part_count": 1, "message_count": 1}}]}]


@pytest.fixture
def cross_channel_quote(db):
    """Derive the earlier-to-later edge exactly as shared-mail ingestion does."""

    owners = [make_user(f"delete-endpoint-{index}") for index in range(2)]
    now = timezone.now()
    with system_context(reason="fixtures.load"):
        vendor = Vendor.objects.create(slug="quote-delete", display_name="Quote delete")
        channels = [Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual") for owner in owners]
        shared = Fragment.objects.upsert(text="We agreed to ship on Friday.")
        messages = []
        for index, channel in enumerate(channels):
            message = Message.objects.create(
                thread=Thread.objects.create(channel=channel), channel=channel, sent_at=now + timedelta(minutes=index),
            )
            Part.objects.create(message=message, fragment=shared, position=0)
            messages.append(message)
        assert MessageEdge.objects.create_for_message(messages[1]) == 1
        edge = MessageEdge.objects.get(src=messages[0], dst=messages[1])
    return owners, messages, edge


@pytest.mark.parametrize("endpoint", [0, 1], ids=["source", "destination"])
@pytest.mark.parametrize("target", ["message", "thread"])
@pytest.mark.parametrize("delete_path", ["instance", "queryset", "graphql"])
def test_owner_can_delete_message_or_thread_with_cross_channel_quote(
    cross_channel_quote, campaign_schema, endpoint, target, delete_path,
):
    owners, messages, edge = cross_channel_quote
    message = messages[endpoint]
    message_ids = [row.pk for row in messages]
    row = message if target == "message" else message.thread
    model, row_id, public_id = type(row), row.pk, row.sqid
    root = f"delete_{target}s_by_pk"
    mutation = f"mutation Delete($id: String!) {{ {root}(id: $id) {{ id }} }}"
    reader = make_user("delete-reader")
    grant(message.parent, "viewer", reader)
    assert row.with_actor(reader).has_access("read")
    assert not row.has_access("delete")
    assert row.with_actor(owners[endpoint]).has_access("delete")
    assert message.with_actor(owners[endpoint]).has_access("delete")
    assert not messages[1 - endpoint].with_actor(owners[endpoint]).has_access("read")
    assert edge.with_actor(owners[endpoint]).has_access("read") is (endpoint == 0)

    def remove(actor):
        if delete_path == "graphql":
            return execute_schema(campaign_schema, mutation, {"id": public_id}, user=actor)
        if delete_path == "queryset":
            return model.objects.with_actor(actor).filter(pk=row_id).delete()
        return row.with_actor(actor).delete()

    if delete_path == "graphql":
        refused = remove(reader)
        assert refused.errors and refused.errors[0].extensions["code"] == "PERMISSION_DENIED"
        error = str(refused.errors[0])
    else:
        with pytest.raises(PermissionDenied) as refused:
            remove(reader)
        error = str(refused.value)
    assert "message_edge" not in error
    assert str(to_object_ref(edge)) not in error
    assert MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert Message._base_manager.filter(pk__in=message_ids).count() == 2

    result = remove(owners[endpoint])
    if delete_path == "graphql":
        assert result_data(result)[root] == {"id": public_id}
    else:
        count, details = result
        assert count == sum(details.values())
        assert details[MessageEdge._meta.label] == 1
        assert details[Message._meta.label] == 1
    assert not model._base_manager.filter(pk=row_id).exists()
    assert not MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert not Message._base_manager.filter(pk=message_ids[endpoint]).exists()
    assert Message._base_manager.filter(pk=message_ids[1 - endpoint]).exists()
    assert not Part._base_manager.filter(message_id=message_ids[endpoint]).exists()
    assert Part._base_manager.filter(message_id=message_ids[1 - endpoint]).exists()


@pytest.mark.parametrize("target", ["message", "thread"])
@pytest.mark.parametrize("delete_path", ["instance", "queryset"])
def test_refused_delete_is_audited(cross_channel_quote, settings, target, delete_path):
    settings.REBAC_AUDIT_ENABLED = True
    settings.REBAC_AUDIT_DENIALS = True
    owners, messages, edge = cross_channel_quote
    reader = make_user("refused-delete-reader")
    grant(messages[1].parent, "viewer", reader)
    row = messages[1] if target == "message" else messages[1].thread
    with actor_context(owners[0]), pytest.raises(PermissionDenied) as refused:
        if delete_path == "queryset":
            type(row).objects.with_actor(reader).filter(pk=row.pk).delete()
        else:
            row.with_actor(reader).delete()
    assert (refused.value.actor, refused.value.action, refused.value.resource) == (
        to_subject_ref(reader), "delete", to_object_ref(row),
    )
    audit = PermissionAuditEvent.objects.get(reason__startswith="denied:")
    assert (audit.kind, audit.actor_subject_type, audit.actor_subject_id, audit.target_repr) == (
        PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE, "auth/user", str(reader.pk), f"{to_object_ref(row)}#delete",
    )
    assert MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert Message._base_manager.filter(pk__in=[message.pk for message in messages]).count() == 2


@pytest.mark.parametrize("target", ["message", "thread"])
@pytest.mark.parametrize("delete_path", ["instance", "queryset"])
def test_refused_cascade_restores_message_and_quote_edge(cross_channel_quote, settings, target, delete_path):
    settings.REBAC_AUDIT_ENABLED = True
    settings.REBAC_AUDIT_DENIALS = True
    owners, messages, edge = cross_channel_quote
    message = messages[1]
    with system_context(reason="fixtures.load"):
        star = MessageStar.objects.create(message=message, user=owners[0])
    row = message if target == "message" else message.thread
    model, row_id = type(row), row.pk
    with pytest.raises(PermissionDenied) as refused:
        if delete_path == "queryset":
            model.objects.with_actor(owners[1]).filter(pk=row_id).delete()
        else:
            row.with_actor(owners[1]).delete()
    assert "message_edge" not in str(refused.value)
    assert (refused.value.actor, refused.value.action, refused.value.resource) == (
        to_subject_ref(owners[1]), "delete", to_object_ref(star),
    )
    audit = PermissionAuditEvent.objects.get(reason__startswith="denied:")
    assert (audit.actor_subject_type, audit.actor_subject_id, audit.target_repr) == (
        "auth/user", str(owners[1].pk), f"{to_object_ref(star)}#delete",
    )
    assert model._base_manager.filter(pk=row_id).exists()
    assert MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert MessageStar._base_manager.filter(pk=star.pk).exists()
    assert Message._base_manager.filter(pk__in=[row.pk for row in messages]).count() == 2


@pytest.mark.parametrize("target", ["message", "thread"])
def test_bulk_message_delete_requires_authority_on_every_selected_message(cross_channel_quote, settings, target):
    settings.REBAC_AUDIT_ENABLED = True
    settings.REBAC_AUDIT_DENIALS = True
    owners, messages, edge = cross_channel_quote
    grant(messages[0].parent, "viewer", owners[1])
    rows = messages if target == "message" else [message.thread for message in messages]
    selected = type(rows[0]).objects.with_actor(owners[1]).filter(pk__in=[row.pk for row in rows])
    assert selected.count() == 2
    with pytest.raises(PermissionDenied) as refused:
        selected.delete()
    assert (refused.value.actor, refused.value.action, refused.value.resource) == (
        to_subject_ref(owners[1]), "delete", to_object_ref(rows[0]),
    )
    audit = PermissionAuditEvent.objects.get(reason__startswith="denied:")
    assert (audit.actor_subject_type, audit.actor_subject_id, audit.target_repr) == (
        "auth/user", str(owners[1].pk), f"{to_object_ref(rows[0])}#delete",
    )
    assert selected.count() == 2
    assert MessageEdge._base_manager.filter(pk=edge.pk).exists()


@pytest.mark.parametrize("target", ["message", "thread"])
@pytest.mark.parametrize("distinct", [False, True])
def test_bulk_quote_endpoint_delete_deduplicates_joined_rows(cross_channel_quote, target, distinct):
    owners, messages, edge = cross_channel_quote
    message = messages[1]
    message_id = message.pk
    with system_context(reason="fixtures.load"):
        Part.objects.create(message=message, position=1)
    selected = (
        Message.objects.with_actor(owners[1]).filter(parts__message=message) if target == "message"
        else Thread.objects.with_actor(owners[1]).filter(messages__parts__message=message)
    )
    assert selected.count() == 2
    if distinct:
        selected = selected.distinct()
    count, details = selected.delete()
    assert count == sum(details.values())
    assert details[Message._meta.label] == 1
    assert details[MessageEdge._meta.label] == 1
    assert details[Part._meta.label] == 2
    assert not Message._base_manager.filter(pk=message_id).exists()
    assert not MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert Message._base_manager.filter(pk=messages[0].pk).exists()


@pytest.mark.parametrize("target", ["message", "thread"])
@pytest.mark.parametrize("delete_path", ["instance", "queryset"])
def test_quote_edge_cleanup_audits_the_message_deleter(cross_channel_quote, settings, target, delete_path):
    settings.REBAC_AUDIT_ENABLED = True
    settings.REBAC_AUDIT_BYPASSES = True
    owners, messages, edge = cross_channel_quote
    row = messages[1] if target == "message" else messages[1].thread
    with actor_context(owners[0]):
        if delete_path == "queryset":
            type(row).objects.with_actor(owners[1]).filter(pk=row.pk).delete()
        else:
            row.with_actor(owners[1]).delete()
    assert not MessageEdge._base_manager.filter(pk=edge.pk).exists()
    assert list(PermissionAuditEvent.objects.filter(
        kind=PermissionAuditEvent.KIND_SUDO_BYPASS, reason="messaging.message.delete_edges",
    ).values_list("actor_subject_type", "actor_subject_id")) == [("auth/user", str(owners[1].pk))]


@pytest.mark.parametrize("target", ["message", "thread"])
@pytest.mark.parametrize("delete_path", ["instance", "queryset"])
def test_edgeless_delete_has_no_edge_cleanup_audit(db, settings, target, delete_path):
    settings.REBAC_AUDIT_ENABLED = True
    settings.REBAC_AUDIT_BYPASSES = True
    owner = make_user("edgeless-delete-owner")
    with system_context(reason="fixtures.load"):
        message = Message.objects.create(thread=Thread.objects.create(owner=owner))
    row = message if target == "message" else message.thread
    model, row_id = type(row), row.pk
    if delete_path == "queryset":
        model.objects.with_actor(owner).filter(pk=row_id).delete()
    else:
        row.with_actor(owner).delete()
    assert not model._base_manager.filter(pk=row_id).exists()
    assert not PermissionAuditEvent.objects.filter(reason="messaging.message.delete_edges").exists()


@pytest.mark.parametrize("target", ["message", "thread"])
def test_bulk_delete_audits_only_messages_with_edges(cross_channel_quote, settings, target):
    settings.REBAC_AUDIT_ENABLED = True
    settings.REBAC_AUDIT_BYPASSES = True
    owners, messages, _edge = cross_channel_quote
    source, destination = messages
    with system_context(reason="fixtures.load"):
        # Two edges on one message still mean one bypass; a second edged message
        # needs its own bypass, while an edgeless neighbour needs none.
        MessageEdge.objects.create(src=source, dst=destination, kind="forward")
        extra = Message.objects.create(thread=destination.thread, channel=destination.channel)
        MessageEdge.objects.create(src=source, dst=extra, kind="forward")
        empty = Message.objects.create(thread=destination.thread, channel=destination.channel)
    if target == "message":
        Message.objects.with_actor(owners[1]).filter(thread_id=destination.thread_id).delete()
    else:
        Thread.objects.with_actor(owners[1]).filter(pk=destination.thread_id).delete()
    assert not Message._base_manager.filter(pk__in=[destination.pk, extra.pk, empty.pk]).exists()
    assert Message._base_manager.filter(pk=source.pk).exists()
    assert not MessageEdge._base_manager.filter(src=source).exists()
    assert list(PermissionAuditEvent.objects.filter(
        kind=PermissionAuditEvent.KIND_SUDO_BYPASS, reason="messaging.message.delete_edges",
    ).values_list("actor_subject_type", "actor_subject_id")) == [("auth/user", str(owners[1].pk))] * 2


@pytest.mark.parametrize("target", ["message", "thread"])
def test_delete_already_deleted_row_is_a_noop(cross_channel_quote, settings, target):
    settings.REBAC_AUDIT_ENABLED = True
    settings.REBAC_AUDIT_DENIALS = True
    settings.REBAC_AUDIT_BYPASSES = True
    owners, messages, _edge = cross_channel_quote
    row = messages[1] if target == "message" else messages[1].thread
    stale = type(row)._base_manager.get(pk=row.pk)
    row.with_actor(owners[1]).delete()
    before = PermissionAuditEvent.objects.count()
    assert stale.with_actor(owners[1]).delete() == (0, {})
    assert stale.pk is None
    assert PermissionAuditEvent.objects.count() == before
    assert Message._base_manager.filter(pk=messages[0].pk).exists()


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
    with django_assert_max_num_queries(26):
        data = result_data(execute_schema(campaign_schema, query, user=recipient))
    assert {row["id"] for row in data["thread_notifications"]} == {row.sqid for row in notices}
    assert all(row["read_at"] is None for row in data["thread_notifications"])
    assert all(row["message"]["attachment"]["record_id"] == record.sqid for row in data["thread_notifications"])
    for actor in (reader, create_platform_admin("inbox-admin")):
        assert result_data(execute_schema(campaign_schema, query, user=actor))["thread_notifications"] == []
    with system_context(reason="test.messaging.graphql.revoke"):
        delete_relationship(
            RelationshipTuple(resource=to_object_ref(record), relation="reader", subject=to_subject_ref(recipient)),
        )
    revoked = result_data(execute_schema(campaign_schema, query, user=recipient))["thread_notifications"]
    assert revoked == []


def test_thread_attachment_projects_its_record_only_to_the_record_reader(db, campaign_schema):
    """A notification about a record-rooted message requires that record's read."""
    recipient = make_user("attachment-thread-reader")
    with system_context(reason="test.messaging.graphql.attachment-record"):
        record = ChatterDoc.objects.create(title="Gated record")
        attachment = ThreadAttachment.objects.ensure_for_record(record)
        message = Message.objects.create(thread=attachment.thread)
        notice = ThreadNotification.objects.create(
            message=message, thread=attachment.thread, attachment=attachment, user=recipient,
        )
    grant(attachment.thread, "viewer", recipient)
    query = "query { thread_notifications { attachment { label record_model record_id } } }"
    mutation = """mutation Ack($id: ID!) {
        mark_thread_notification_read(id: $id) { attachment { label record_model record_id } }
    }"""
    assert result_data(execute_schema(campaign_schema, query, user=recipient))["thread_notifications"] == []
    assert execute_schema(campaign_schema, mutation, {"id": notice.sqid}, user=recipient).errors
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
    grant(thread, "viewer", recipient)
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
        vanished = ThreadNotification.objects.create(
            thread=thread, message=Message.objects.create(thread=thread), user=recipient,
        )
        missing_id = vanished.sqid
        vanished.delete()
    grant(thread, "viewer", recipient)
    mutation = """mutation Ack($id: ID!) { mark_thread_notification_read(id: $id) { id read_at } }"""
    for actor, public_id, code in (
        (stranger, notice.sqid, "VALIDATION"),
        (create_platform_admin("ack-admin"), notice.sqid, "PERMISSION_DENIED"),
        (recipient, missing_id, "VALIDATION"),
    ):
        result = execute_schema(campaign_schema, mutation, {"id": public_id}, user=actor)
        assert result.errors
        assert all(error.extensions.get("code") == code for error in result.errors)
    data = result_data(execute_schema(campaign_schema, mutation, {"id": notice.sqid}, user=recipient))
    assert data["mark_thread_notification_read"]["read_at"] is not None


@pytest.mark.parametrize("projection,fields", [
    ("MessageEdgeType", ("dst",)),
    ("MessageStarType", ("message",)),
    ("RecipientType", ("handle",)),
    ("ReactionType", ("handle",)),
    ("RecordThreadNotificationType", ("message", "follower")),
])
def test_unlisted_projection_types_regate_sudo_cached_relations(activity_catalog, projection, fields):
    """Invoke the installed fields, including types reached only inside chatter."""
    viewer, owner = make_user("projection-viewer"), make_user("projection-owner")
    with system_context(reason="fixtures.load"):
        thread = Thread.objects.create(owner=owner)
        message = Message.objects.create(thread=thread)
        other = Message.objects.create(thread=Thread.objects.create(owner=owner))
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
    if projection in {"MessageEdgeType", "ReactionType", "RecipientType"}:
        grant(message.parent, "viewer", viewer)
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
    with system_context(reason="fixtures.load"):
        thread = Thread.objects.create(owner=owner)
        message = Message.objects.create(thread=thread)
        part = Part.objects.create(message=message, position=0)
        follower = ThreadFollower.objects.create(thread=thread, party=Party.objects.for_user(reader))
    grant(thread, "viewer", reader)
    relationships = active_relationship_model().objects
    grants = [relationships.filter(resource_type=ref.resource_type, resource_id=ref.resource_id)
              for ref in (to_object_ref(thread),)]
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
