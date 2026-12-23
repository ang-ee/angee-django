"""Source identity folds channel copies into a retained redirect without moving rows."""

import json
import logging

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import connection
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from graphql import GraphQLError
from rebac import PermissionDenied, actor_context, system_context, to_subject_ref

from angee.graphql.testing.documents import execute_schema, graphql_request, result_data
from angee.iam.testing import create_platform_admin
from angee.integrate.testing.records import make_integration
from angee.jobs.enqueue import celery_app
from angee.messaging.backends import ParsedHandle, ParsedMessage, ParsedPart, ParsedRecipient
from angee.messaging.inbox import InboxCoverage, InboxSearch
from angee.messaging.inbox_transcript import InboxTranscript
from angee.messaging.source_copies import SOURCE_IDENTITY_RULE, observe_email_identity
from angee.messaging.testing.campaign import grant, make_user
from angee.messaging.testing.chatter.models import ChatterDoc
from angee.messaging.testing.schemas import console_schema as _schema
from angee.messaging.tests.test_messaging import ThreadedTicket, _ingest, _parsed
from angee.messaging.tests.test_messaging import channel as channel
from angee.messaging.tests.test_messaging_system_mail import LOCMEM, SENDER, SYSTEM, _install, _recorded
from angee.provenance.statements import Statement

Channel = apps.get_model("messaging", "Channel")
Message = apps.get_model("messaging", "Message")
Thread = apps.get_model("messaging", "Thread")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
ThreadFollower = apps.get_model("messaging", "ThreadFollower")
ThreadNotification = apps.get_model("messaging", "ThreadNotification")


def test_machine_statement_authority_requires_system_work_and_does_not_widen_people(channel):
    _ingest([_parsed("system-statement-authority@example.com")], channel=channel)
    outsider = make_user("statement-outsider")
    with system_context(reason="test.messaging.statement_authority"):
        message = Message._base_manager.get(channel=channel)
        source = apps.get_model("provenance", "Rule").objects.get(key=SOURCE_IDENTITY_RULE)
    with actor_context(source), pytest.raises(PermissionDenied):
        message.require_statement_write(to_subject_ref(source))
    with system_context(reason="test.messaging.statement_authority"):
        message.require_statement_write(to_subject_ref(source))
        with pytest.raises(PermissionDenied):
            message.require_statement_write(to_subject_ref(outsider))


@pytest.fixture
def retained_feed_copy(channel):
    other = make_integration("copy-anchor", model=Channel, backend_class="manual")
    _ingest([_parsed("anchor@example.com")], channel=channel)
    _ingest([_parsed("anchor@example.com")], channel=other)
    left, right = Message._base_manager.filter(external_id="anchor@example.com").order_by("pk")
    grant(channel.integration_ptr, "viewer", other.owner)
    return left, right, other.owner


@pytest.mark.django_db(transaction=True)
def test_feed_keeps_the_exact_copy_across_windows_continuation_and_revalidation(retained_feed_copy):
    left, right, reader = retained_feed_copy
    third = make_integration("copy-anchor-unselected", model=Channel, backend_class="manual", owner=reader)
    _ingest([_parsed("anchor@example.com")], channel=third)
    unselected = Message._base_manager.get(channel=third, external_id="anchor@example.com")
    anchor = f"message:{right.public_id}"
    ids = [left.public_id, right.public_id]
    with actor_context(reader):
        query = Message.objects.inbox().untrashed().for_thread(right.thread)
        options = {"scope": ("thread", right.thread.public_id), "limit": 1}
        assert list(query.for_feed().values_list("pk", flat=True)) == [left.pk]
        page = query.feed_page(anchor=anchor, **options)
        assert [row.pk for row in page.rows] == [right.pk]
        assert page.count == 2
        older = query.feed_page(anchor=anchor, before_cursor=page.older_cursor, **options)
        assert [row.pk for row in older.rows] == [left.pk]
        newer = query.feed_page(anchor=anchor, after_cursor=older.newer_cursor, **options)
        assert [row.pk for row in newer.rows] == [right.pk]
        fixed = query.feed_page(anchor=anchor, through_cursor=page.older_cursor, **options)
        assert [row.pk for row in fixed.rows] == [right.pk]
        retained = query.feed_revalidate(ids, anchor=anchor)
        assert [row.pk for row in retained["messages"]] == [right.pk, left.pk]
        assert retained["absent_ids"] == []
        assert query.feed_revalidate([unselected.public_id], anchor=anchor)["absent_ids"] == [unselected.public_id]
        assert query.for_feed(all_copies=True).count() == 3
        assert query.feed_revalidate(ids)["absent_ids"] == [right.public_id]
        # The position remains a valid cut when the addressed occurrence changes.
        changed = query.feed_page(before_cursor=page.older_cursor, anchor=f"message:{left.public_id}", **options)
        assert [row.pk for row in changed.rows] == [left.pk]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["search", "move", "trash", "unreadable"])
def test_copy_anchor_cannot_widen_current_search_thread_or_read_scope(retained_feed_copy, channel, change):
    left, right, reader = retained_feed_copy
    anchor = f"message:{right.public_id}"
    ids = [right.public_id]
    with actor_context(reader):
        query = Message.objects.inbox().untrashed().for_thread(left.thread)
        options = {"scope": ("thread", left.thread.public_id), "anchor": anchor, "limit": 1}
        first = query.feed_page(**options)
    if change in ("move", "trash"):
        with system_context(reason="test retained copy scope changes"):
            if change == "move":
                outside = Thread._base_manager.create(channel=right.channel, platform="email")
                Message.objects.correct_source_thread(
                    right, channel=right.channel, expected_thread=right.thread, thread=outside,
                )
            else:
                Message._base_manager.filter(pk=right.pk).update(is_trashed=True)
    actor = channel.owner if change == "unreadable" else reader
    search = "does-not-match" if change == "search" else ""
    with actor_context(actor):
        query = Message.objects.inbox().untrashed().for_thread(left.thread)
        with pytest.raises(ValueError, match="Message unavailable in this conversation"):
            query.feed_page(search=search, **options)
        assert query.feed_revalidate(ids, search=search, anchor=anchor)["absent_ids"] == ids
        if change == "search":
            with pytest.raises(ValueError, match="Invalid message feed cursor"):
                query.feed_page(before_cursor=first.older_cursor, search=search, **options)
        elif change != "unreadable":
            # Cuts continue after the copy moves or disappears; their scope still binds search.
            continuation = query.feed_page(before_cursor=first.older_cursor, **options)
            assert [row.pk for row in continuation.rows] == [left.pk]


@pytest.mark.django_db(transaction=True)
def test_copy_anchor_and_match_navigation_share_the_merged_transcript(retained_feed_copy):
    left, right, reader = retained_feed_copy
    request = graphql_request(reader)
    result = result_data(execute_schema(
        _schema(),
        """query($thread: ID!, $id: ID!, $anchor: String!) {
          thread_message_feed(thread_id: $thread, anchor: $anchor) { messages { id } count }
          thread_message_feed_revalidate(thread_id: $thread, ids: [$id], anchor: $anchor) {
            messages { id } absent_ids
          }
        }""",
        {"thread": left.thread.public_id, "id": right.public_id, "anchor": f"message:{right.public_id}"},
        request=request,
    ))
    assert [row["id"] for row in result["thread_message_feed"]["messages"]] == [right.public_id, left.public_id]
    assert result["thread_message_feed"]["count"] == 2
    assert result["thread_message_feed_revalidate"] == {"messages": [{"id": right.public_id}], "absent_ids": []}
    with actor_context(reader):
        inbox = Message.objects.all().explorer()
        matching = inbox.results(InboxCoverage(accounts=[right.channel.public_id]), InboxSearch())
        assert list(matching.values_list("pk", flat=True)) == [right.pk]
        transcript = InboxTranscript(inbox, matching, left.thread.public_id)
        result = transcript.matches(visible=[left.public_id, right.public_id], at=right.public_id)
        assert result.total == 2 and result.count == 1
        assert result.visible == [right.public_id]
        assert result.previous is None and result.next is None
        assert transcript.matches(visible=[], at=left.public_id).next == right.public_id


@pytest.mark.django_db(transaction=True)
def test_email_copies_fold_into_the_oldest_and_a_reader_without_it_still_reads_their_own(channel):
    other = make_integration("copy-visible", model=Channel, backend_class="manual")
    _ingest([_parsed("shared@example.com")], channel=channel)
    _ingest([_parsed("shared@example.com")], channel=other)
    left, right = Message._base_manager.filter(external_id="shared@example.com").order_by("pk")
    assert left.thread_id != right.thread_id
    assert right.merged_into_id == left.pk and left.merged_into_id is None
    assert Thread._base_manager.get(pk=right.thread_id).merged_into_id == left.thread_id
    with actor_context(other.owner):
        # The survivor is out of reach, so the copy reads as the message.
        assert list(Message.objects.inbox().canonical().values_list("pk", flat=True)) == [right.pk]
    grant(channel.integration_ptr, "viewer", other.owner)
    with actor_context(other.owner):
        assert list(Message.objects.inbox().canonical().values_list("pk", flat=True)) == [left.pk]
        local = Message.objects.inbox().filter(channel=other).canonical()
        assert list(local.values_list("pk", flat=True)) == [right.pk]
        assert Message.objects.inbox().for_feed(all_copies=True).count() == 2


@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN plan contract")
@pytest.mark.django_db(transaction=True)
def test_an_actor_canonical_read_costs_the_survivor_probe_per_redirect_not_per_row(channel):
    """An actor's ``canonical()`` adds its survivor probe for the redirects, not for every message it reads.

    Costed into every row, the scoped probe dwarfs the read, and PostgreSQL
    plans a whole inbox as a cross join of readable ids and threads.
    """

    other = make_integration("copy-plan", model=Channel, backend_class="manual")
    _ingest([_parsed("plan@example.com")], channel=channel)
    _ingest([_parsed("plan@example.com")], channel=other)
    left, right = Message._base_manager.filter(external_id="plan@example.com").order_by("pk")
    grant(channel.integration_ptr, "viewer", other.owner)
    with system_context(reason="test.messaging.canonical_plan"):
        Message._base_manager.bulk_create(
            [Message(thread=left.thread, channel=other, status="synced", created_by=other.owner) for _ in range(2000)]
        )
    with connection.cursor() as cursor:
        # Every table the actor's scope reads, so no estimate rests on autovacuum's timing.
        cursor.execute("ANALYZE")
    with actor_context(other.owner):
        inbox = Message.objects.inbox()
        canonical = inbox.canonical()
        read, canonical_read = (
            json.loads(rows.explain(format="json"))[0]["Plan"]["Total Cost"] for rows in (inbox, canonical)
        )
        assert set(canonical.values_list("pk", flat=True)) == set(inbox.values_list("pk", flat=True)) - {right.pk}
    assert canonical_read < 2 * read, (read, canonical_read)


def _copied(external_id, *, sender, cc, in_reply_to=""):
    """One email as each mailbox it reached parses it: from ``sender``, to the desk, copied to ``cc``."""

    return ParsedMessage(
        external_id=external_id, platform="email", subject="Re: Quote 7", in_reply_to=in_reply_to,
        references=(in_reply_to,) if in_reply_to else (),
        sender=ParsedHandle(platform="email", value=sender),
        recipients=(
            ParsedRecipient(handle=ParsedHandle(platform="email", value="desk@example.test"), role="to"),
            ParsedRecipient(handle=ParsedHandle(platform="email", value=cc), role="cc"),
        ),
        body=ParsedPart(text="Thanks, agreed."),
    )


@pytest.mark.django_db(transaction=True)
def test_a_records_chatter_thread_is_never_folded_with_a_mailbox_thread(settings, monkeypatch):
    """A copy of chatter mail in a colleague's own mailbox folds as a message; their thread stays theirs."""

    settings.MAILERS = {"transport": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    desk = make_integration(
        "fold-desk", model=Channel, backend_class="email", config={"from_email": "Desk <desk@example.test>"},
    )
    sales = make_user("fold-sales")
    personal = make_integration("fold-personal", model=Channel, backend_class="manual", owner=sales)
    with system_context(reason="tests.messaging.source_copies.chatter"):
        doc = ChatterDoc.objects.create(title="Quote 7")
    grant(doc, "manager", desk.owner)
    sent = Message.objects.compose(
        channel=desk, record=doc, to=["client@example.test"], cc=["sales@example.test"], subject="Quote 7",
        text="Here is the quote.", actor=desk.owner,
    )
    copy = _copied(sent.external_id, sender="desk@example.test", cc="sales@example.test")
    reply = _copied("r1@example.test", sender="client@example.test", cc="sales@example.test",
                    in_reply_to=sent.external_id)
    _ingest([copy, reply], channel=personal)
    _ingest([reply], channel=desk)
    with system_context(reason="tests.messaging.source_copies.chatter"):
        chatter = doc.message_thread(create=False)
        for external_id in (sent.external_id, "r1@example.test"):
            mine, desks = (
                Message._base_manager.get(channel=channel_, external_id__contains=external_id.strip("<>"))
                for channel_ in (personal, desk)
            )
            assert desks.thread.member_threads().filter(pk=chatter.pk).exists()
            # One message still: the newer occurrence folds into the oldest.
            assert {mine.merged_into_id, desks.merged_into_id} == {None, min(mine.pk, desks.pk)}
            own = Thread._base_manager.get(pk=mine.thread_id)
            assert (own.merged_into_id, own.is_record_attached()) == (None, False)
    with actor_context(sales):
        assert own.pk in set(Thread.objects.with_actor(sales).inbox().values_list("pk", flat=True))


def _statement_count():
    with system_context(reason="tests.messaging.source_copies.statements"):
        return sum(model._base_manager.count() for model in apps.get_models() if issubclass(model, Statement))


@pytest.mark.django_db(transaction=True)
def test_a_system_mail_copy_in_an_administrators_mailbox_is_never_asserted(settings, monkeypatch, caplog):
    """The rule asserts nothing on system mail: the copy stays apart, and nothing is refused or logged.

    A system mail delivered to an administrator comes back through their own mailbox
    with its Message-ID. The seal refuses the rule's write on the system copy, so the
    rule never tries, from either side: no statement, no refusal logged by the commit hook.
    """

    settings.MAILERS = {"default": SYSTEM, "transport": LOCMEM}
    settings.DEFAULT_FROM_EMAIL = SENDER
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    system = _install()
    admin = create_platform_admin("copy-admin")
    send_mail("Report", "Body.", None, ["admin@example.test"])
    (sent,) = _recorded(system)
    mailbox = make_integration("copy-mailbox", model=Channel, backend_class="manual", owner=admin)
    copy = ParsedMessage(
        external_id=sent.external_id, platform="email", subject="Report",
        sender=ParsedHandle(platform="email", value="noreply@example.test"),
        recipients=(ParsedRecipient(handle=ParsedHandle(platform="email", value="admin@example.test"), role="to"),),
        body=ParsedPart(text="Body."),
    )
    statements = _statement_count()
    caplog.set_level(logging.ERROR)
    assert _ingest([copy], channel=mailbox) == 1
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR] == []
    observe_email_identity(sent)
    assert _statement_count() == statements
    with system_context(reason="tests.messaging.source_copies.system"):
        rows = Message._base_manager.filter(external_id=sent.external_id).select_related("thread")
        assert sorted((row.channel_id, row.merged_into_id, row.thread.merged_into_id) for row in rows) == sorted(
            [(system.pk, None, None), (mailbox.pk, None, None)]
        )


@pytest.mark.django_db(transaction=True)
def test_a_person_keeps_copies_separate_and_confirms_them_again_without_moving_rows(channel):
    other = make_integration("copy-decision", model=Channel, backend_class="manual", owner=channel.owner)
    _ingest([_parsed("decision@example.com")], channel=channel)
    _ingest([_parsed("decision@example.com")], channel=other)
    rows = list(Message._base_manager.filter(external_id="decision@example.com").order_by("pk"))
    original = [(row.pk, row.channel_id, row.thread_id) for row in rows]
    with actor_context(channel.owner):
        assert Message.objects.inbox().canonical().count() == 1
        rows[0].identify_source_copy(rows[1], same=False)
        assert Message._base_manager.get(pk=rows[1].pk).merged_into_id is None
        assert Message.objects.inbox().canonical().count() == 2
        with system_context(reason="test"), pytest.raises(ValidationError, match="stay separate"):
            Message._base_manager.get(pk=rows[0].pk).fold([Message._base_manager.get(pk=rows[1].pk)])
        rows[0].identify_source_copy(rows[1], same=True)
        assert Message._base_manager.get(pk=rows[1].pk).merged_into_id == rows[0].pk
        assert Message.objects.inbox().canonical().count() == 1
    assert list(Message._base_manager.filter(pk__in=[row.pk for row in rows]).order_by("pk").values_list(
        "pk", "channel_id", "thread_id",
    )) == original


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("native_delete", (False, True))
def test_retained_source_identity_blocks_destructive_channel_purge(channel, native_delete):
    other = make_integration("copy-retained", model=Channel, backend_class="manual", owner=channel.owner)
    _ingest([_parsed("retained@example.com")], channel=channel)
    _ingest([_parsed("retained@example.com")], channel=other)
    if native_delete:
        refused = execute_schema(
            _schema(),
            """mutation Delete($id: String!) {
              delete_channels_by_pk(id: $id) { id }
            }""",
            {"id": str(channel.sqid)},
            user=channel.owner,
        )
        assert refused.errors is not None
        error = refused.errors[0]
        assert isinstance(error.original_error, GraphQLError)
        assert error.extensions == {"code": "BAD_USER_INPUT"}
        assert error.message.startswith("Deletion is blocked by related records:")
        assert (refused.data or {}).get("delete_channels_by_pk") is None
    else:
        with actor_context(channel.owner), pytest.raises(ProtectedError, match="Disconnect"):
            Channel.objects.purge(channel)
    assert Channel._base_manager.filter(pk=channel.pk).exists()
    assert Thread._base_manager.filter(channel_id=channel.pk).exists()
    assert Message._base_manager.filter(channel_id=channel.pk).exists()
    assert Message._base_manager.filter(channel_id=other.pk).exists()


def test_purging_a_survivor_without_evidence_releases_its_copy(channel):
    other = make_integration("copy-released", model=Channel, backend_class="manual", owner=channel.owner)
    _ingest([_parsed("released-a@example.com")], channel=channel)
    _ingest([_parsed("released-b@example.com")], channel=other)
    left = Message._base_manager.get(external_id="released-a@example.com")
    right = Message._base_manager.get(external_id="released-b@example.com")
    with system_context(reason="legacy redirect"):
        # A redirect the upgrade wrote carries no pair evidence; purging the
        # survivor's channel releases the copy instead of tripping over it.
        Message._base_manager.filter(pk=right.pk).update(merged_into=left)
        Thread._base_manager.filter(pk=right.thread_id).update(merged_into=left.thread_id)
    with actor_context(channel.owner):
        Channel.objects.purge(channel)
    assert not Message._base_manager.filter(pk=left.pk).exists()
    right.refresh_from_db()
    assert right.merged_into_id is None
    assert Thread._base_manager.get(pk=right.thread_id).merged_into_id is None


def test_chatter_fold_keeps_physical_messages_and_current_record_attachment(db):
    with system_context(reason="retained chatter fold"):
        kept = ThreadedTicket.objects.create(title="Kept")
        old = ThreadedTicket.objects.create(title="Old")
        original = old.message_post("An old comment")
        kept_thread = kept.message_thread()
        old_thread = old.message_thread()
        kept_thread.fold([old_thread])
        original.refresh_from_db()
        old_thread.refresh_from_db()
        assert original.thread_id == old_thread.pk
        assert old_thread.merged_into_id == kept_thread.pk
        assert Message.objects.for_thread(kept_thread).filter(pk=original.pk).exists()
        assert Thread.objects.chatter_for(old).pk == kept_thread.pk
        assert not Thread.objects.inbox().filter(pk=old_thread.pk).exists()


def test_channel_thread_identity_accepts_both_native_foreign_key_forms(channel):
    with system_context(reason="channel occurrence identity"):
        first, created = Thread.objects.get_or_create_by_external_id(
            platform="email", external_id="native-channel-key", defaults={"channel": channel},
        )
        repeated, created_again = Thread.objects.get_or_create_by_external_id(
            platform="email", external_id="native-channel-key", defaults={"channel_id": channel.pk},
        )
    assert created
    assert not created_again
    assert first.pk == repeated.pk
    assert repeated.channel_id == channel.pk


def test_subscribe_reuses_effective_retained_follow_and_receipt(db):
    with system_context(reason="retained follow preferences"):
        watcher = get_user_model().objects.create_user(audience="member", username="retained-follow-watcher")
        old = ThreadedTicket.objects.create(title="Original followed record")
        first = old.message_post("Already read")
        follow = old.message_subscribe(user=watcher, notification_policy="email", subtype_keys=("comment",))
        later = old.message_post("Still unread")
        old_thread = old.message_thread()
        kept = ThreadedTicket.objects.create(title="Current record")
        kept_thread = kept.message_thread()
        kept_thread.fold([old_thread])
        survivor_post = kept.message_post("Unread on the survivor")

        repeated = kept.message_subscribe(user=watcher)
        assert repeated.pk == follow.pk
        assert repeated.thread_id == old_thread.pk
        assert repeated.attachment_id is None
        assert repeated.notification_policy == "email"
        assert repeated.subtype_keys == ["comment"]
        assert repeated.last_read_message_id == first.pk
        assert repeated.created_at == follow.created_at
        unread = set(ThreadFollower.objects.unread_messages(kept_thread, user=watcher).values_list("pk", flat=True))
        assert {later.pk, survivor_post.pk} <= unread
        assert first.pk not in unread
        messages = ThreadedTicket.thread_messages_expression(kept.pk)
        assert set(messages.unread_for(watcher).values_list("pk", flat=True)) == unread

        changed = kept.message_subscribe(user=watcher, notification_policy="muted", subtype_keys=())
        assert changed.pk == follow.pk
        assert changed.notification_policy == "muted"
        assert changed.subtype_keys == []
        assert changed.last_read_message_id == first.pk
        assert ThreadFollower.objects.for_thread(kept_thread).filter(party_id=follow.party_id).count() == 1
        assert not messages.unread_for(watcher).exists()


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("missing_survivor", [False, True])
def test_retired_host_deletion_retains_follow_and_notification_bookkeeping(
    db, bulk, missing_survivor,
):
    with system_context(reason="retired chatter host deletion"):
        watcher = get_user_model().objects.create_user(audience="member", username="retained-deletion-watcher")
        old = ThreadedTicket.objects.create(title="Retired record")
        first = old.message_post("Already read before merge")
        follow = old.message_subscribe(user=watcher, subtype_keys=("comment",))
        later = old.message_post("Retained notification")
        notice = ThreadNotification._base_manager.get(message=later, user=watcher)
        notice.read_at = timezone.now()
        notice.save(update_fields=("read_at", "updated_at"))
        acknowledged_at = notice.read_at
        old_chatter = old.message_thread()
        old_thread = old_chatter
        old_pk = old.pk
        kept = ThreadedTicket.objects.create(title="Surviving record")
        kept_thread = Thread.objects.create() if missing_survivor else kept.message_thread()
        kept_thread.fold([old_thread])

        def delete_old():
            if bulk:
                ThreadedTicket.objects.filter(pk=old_pk).delete()
            else:
                old.delete()

        if missing_survivor:
            with pytest.raises(ValidationError, match="surviving record thread"):
                delete_old()
        else:
            delete_old()

        assert ThreadedTicket._base_manager.filter(pk=old_pk).exists() is missing_survivor
        assert Thread._base_manager.filter(pk=old_thread.pk).exists()
        follow.refresh_from_db()
        notice.refresh_from_db()
        old_thread.refresh_from_db()
        assert follow.thread_id == old_thread.pk
        assert follow.attachment_id is None
        assert follow.last_read_message_id == first.pk
        assert follow.notification_policy == "inbox"
        assert follow.subtype_keys == ["comment"]
        assert notice.thread_id == old_thread.pk
        assert notice.attachment_id is None
        assert notice.follower_id == follow.pk
        assert notice.message_id == later.pk
        assert notice.read_at == acknowledged_at
        assert old_thread.merged_into_id == kept_thread.pk
        assert Message._base_manager.filter(pk__in=(first.pk, later.pk), thread_id=old_thread.pk).count() == 2
