"""One owner writes an outgoing message, and the recipient model keeps its own thread."""

from __future__ import annotations

import email.policy
import hashlib
import logging
import string
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from django.apps import apps
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
from hypothesis import example, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from rebac import PermissionDenied, actor_context, system_context
from rebac.models import PermissionAuditEvent

from angee.iam.testing import create_platform_admin
from angee.integrate.errors import IntegrationError
from angee.integrate.testing.records import make_integration
from angee.jobs.enqueue import celery_app
from angee.messaging.backends import (
    OutboundEmailChannelMissing,
    OutboundEmailNotConfigured,
    ParsedHandle,
    ParsedMessage,
    ParsedPart,
    ParsedRecipient,
    ParsedThread,
)
from angee.messaging.constants import DELIVER_MESSAGE_TASK
from angee.messaging.email import header_text, require_carried
from angee.messaging.managers import _Addressee, _preview
from angee.messaging.tasks import deliver_message
from angee.messaging.testing.campaign import grant, make_user
from angee.messaging.testing.chatter.models import BroadcastRoom, ChatterDoc
from angee.messaging.testing.fixtures import MAILERS as MAILERS
from angee.messaging.testing.fixtures import NO_TRANSPORT as NO_TRANSPORT
from angee.messaging.testing.fixtures import refused_composition as _refused
from angee.messaging.tests.test_messaging import _storage_drive
from angee.messaging_integrate_imap.parser import parse_message
from angee.parties.testing.contacts import merge_as_contact_manager as _merge_as_contact_manager
from angee.provenance.context import changeset, changeset_model
from angee.provenance.contrib.angee.exceptions import CreationKeyConflict
from angee.storage.signals import file_content_replacing

Channel = apps.get_model("messaging", "Channel")
Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
Party = apps.get_model("parties", "Party")
Recipient = apps.get_model("messaging", "Recipient")
Thread = apps.get_model("messaging", "Thread")

DESK = "Desk <desk@example.test>"


@pytest.fixture
def desk(db: None, settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An email channel whose default sender is the desk, delivery configured, sends recorded and never made."""

    del db
    settings.MAILERS = MAILERS
    sent: list[str] = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: sent.append(name))
    channel = make_integration("compose-desk", model=Channel, backend_class="email", config={"from_email": DESK})
    with system_context(reason="tests.messaging.compose.drive"):
        _storage_drive(tmp_path, owner=channel.owner)
    channel.sent = sent
    return channel


def _receive(channel: Any, key: str, *, sender: str | None = "requester@example.test", reply_to: str = "",
             platform: str = "email", thread: ParsedThread | None = None) -> Any:
    """Land one inbound message on ``channel`` through messaging's ingest."""

    with system_context(reason="tests.messaging.compose.receive"):
        (message,) = Message.objects.ingest(
            [
                ParsedMessage(
                    external_id=f"<{key}@example.test>" if platform == "email" else key,
                    platform=platform,
                    subject="Access request",
                    headers=(("Reply-To", reply_to),) if reply_to else (),
                    sender=ParsedHandle(platform=platform, value=sender, display_name="Requester") if sender else None,
                    thread=thread,
                    body=ParsedPart(text="Please add me."),
                )
            ],
            channel=channel,
        )
    return message


def _file(owner: Any, content: bytes, name: str = "invoice.txt") -> Any:
    with system_context(reason="tests.messaging.compose.file"):
        file, _created = File.objects.ingest_bytes(content, filename=name)
        file.system_grant_record_access("viewer", owner)
    return file


def _rows() -> tuple[int, int, int]:
    return Message._base_manager.count(), Part._base_manager.count(), Recipient._base_manager.count()


def _wire(channel: Any, message: Any) -> Any:
    with system_context(reason="tests.messaging.compose.render"):
        message = Message._base_manager.get(pk=message.pk)
        return channel.backend.email_message(message).message()


def _assert_recipients_on_their_messages_threads() -> None:
    rows = Recipient._base_manager.values_list("thread_id", "message__thread_id")
    assert rows.exists()
    assert all(thread_id == message_thread_id for thread_id, message_thread_id in rows)


def test_a_new_email_on_a_record_lands_on_its_chatter_and_renders_its_envelope(desk: Any) -> None:
    owner = desk.owner
    with system_context(reason="tests.messaging.compose.record"):
        doc = ChatterDoc.objects.create(title="Invoice 42")
    grant(doc, "manager", owner)
    attachment = _file(owner, b"Invoice 42: 100.00")
    message = Message.objects.compose(
        channel=desk, record=doc, to=["Client <client@example.test>"], subject="Invoice 42",
        text="Please find the invoice attached.", attachments=[attachment], actor=owner, queued=True,
    )
    assert message.actor() is not None
    with system_context(reason="tests.messaging.compose.chatter"):
        assert message.thread_id == doc.message_thread(create=False).pk
    assert (message.message_type, message.status, message.direction) == ("email", "queued", "outbound")
    assert message.preview == "Please find the invoice attached."
    wire = _wire(desk, message)
    assert (wire["From"], wire["To"], wire["Subject"]) == (DESK, "Client <client@example.test>", "Invoice 42")
    assert wire["Message-ID"] == f"<{message.external_id}>"
    assert [part.get_filename() for part in wire.walk() if part.get_content_disposition() == "attachment"] == [
        "invoice.txt",
    ]
    _assert_recipients_on_their_messages_threads()


def test_compose_generated_attachment_for_poster_without_record_write(desk: Any) -> None:
    """A poster can send generated bytes and the admitted cleanup leaves only the record occurrence."""

    poster = desk.owner
    with system_context(reason="tests.messaging.generated_attachment.setup"):
        record = BroadcastRoom.objects.create(title="Generated report")
        drive = Drive._base_manager.get(slug="assets")
        drive.owner = make_user("generated-drive-owner")
        drive.visibility = "workspace"
        drive.save(update_fields=["owner", "visibility"])
        grant(record, "commenter", poster)
    with actor_context(poster):
        assert record.has_access("comment")
        assert not record.has_access("write")
        assert not drive.has_access("manage")
        attachment, created = File.objects.ingest_bytes(b"Generated report bytes", filename="report.pdf")
        assert created
        source_pk, blob_pk = attachment.pk, attachment.blob_id
        assert not attachment.is_sudo()
        assert attachment.actor() is None
        message = Message.objects.compose(
            channel=desk, record=record, to=["reader@example.test"], subject="Report",
            text="Please find the report attached.", attachments=[attachment], actor=poster, queued=True,
        )
        with system_context(reason="tests.messaging.generated_attachment.cleanup"):
            assert attachment.purge_if_unretained()
    part = Part._base_manager.select_related("file").get(message=message, file__isnull=False)
    assert part.file_id != source_pk
    assert part.file.blob_id == blob_pk
    assert part.file.parent == record
    assert list(File._base_manager.filter(blob_id=blob_pk).values_list("pk", flat=True)) == [part.file_id]
    wire = _wire(desk, message)
    assert [part.get_filename() for part in wire.walk() if part.get_content_disposition() == "attachment"] == [
        "report.pdf",
    ]


def test_a_new_email_on_a_channel_starts_its_own_thread_titled_by_its_subject(desk: Any) -> None:
    owner = desk.owner
    first, second = (
        Message.objects.compose(channel=desk, to=[address], subject=subject, text="The report.", actor=owner)
        for address, subject in (("a@example.test", "Re: Quarterly report"), ("b@example.test", "Quarterly report"))
    )
    assert first.thread_id != second.thread_id
    with system_context(reason="tests.messaging.compose.threads"):
        threads = Thread._base_manager.filter(pk__in=(first.thread_id, second.thread_id))
        assert {thread.display_title for thread in threads} == {"Quarterly report"}
        assert all(thread.external_id.startswith("msg:") and thread.channel_id == desk.pk for thread in threads)
    # The title part carries the subject as written; the thread is titled by its normalised form.
    assert (first.title(), second.title()) == ("Re: Quarterly report", "Quarterly report")
    assert desk.sent == []


def test_inbound_mail_joins_a_composed_thread_only_through_its_threading_headers(desk: Any) -> None:
    """A subject alone groups inbound mail with inbound mail, never into a conversation a person started."""

    alice, bob = (
        Message.objects.compose(channel=desk, to=[address], subject="Salary review", text="Your numbers.",
                                actor=desk.owner)
        for address in ("alice@example.test", "bob@example.test")
    )

    def receive(key: str, *, in_reply_to: str = "") -> Any:
        with system_context(reason="tests.messaging.compose.fuse"):
            (message,) = Message.objects.ingest([ParsedMessage(
                external_id=f"<{key}@example.test>", platform="email", subject="Re: Salary review",
                in_reply_to=in_reply_to, sender=ParsedHandle(platform="email", value=f"{key}@example.test"),
                body=ParsedPart(text=key),
            )], channel=desk)
        return message

    unrelated, again = receive("mallory"), receive("carol")
    answer = receive("alice", in_reply_to=alice.external_id)
    assert unrelated.thread_id not in (alice.thread_id, bob.thread_id)
    assert again.thread_id == unrelated.thread_id
    assert (answer.thread_id, answer.reply_to_id) == (alice.thread_id, alice.pk)
    assert answer.original_author_id is None


def test_native_compose_proves_the_actor_independently_of_message_content(desk: Any) -> None:
    claimed = make_user("claimed-original-author")
    message = Message.objects.compose(
        channel=desk, to=["reader@example.test"], actor=desk.owner, authored_user=desk.owner,
        text=f"From: {claimed.email}\nApproved.",
    )
    assert message.original_author_id == desk.owner.pk
    with actor_context(desk.owner):
        with pytest.raises(PermissionDenied, match="original_author"), transaction.atomic():
            Message.objects.create(channel=desk, original_author_id=claimed.pk)
        with pytest.raises(PermissionDenied, match="original_author"), transaction.atomic():
            Message.objects.bulk_create([Message(channel=desk, original_author_id=claimed.pk)])
        with pytest.raises(PermissionDenied):
            Message.objects.filter(pk=message.pk).update(original_author_id=claimed.pk)


@override_settings(REBAC_ENABLED=False)
def test_ordinary_message_writes_cannot_forge_proof_with_rebac_disabled(desk: Any) -> None:
    message = Message.objects.compose(channel=desk, to=["reader@example.test"], actor=desk.owner, text="Historical.")
    assert message.created_by_id == desk.owner.pk
    assert message.original_author_id is None
    for manager in (Message.objects, Message._base_manager):
        with pytest.raises(PermissionDenied, match="original_author"), transaction.atomic():
            manager.create(channel=desk, original_author_id=desk.owner_id)
        with pytest.raises(PermissionDenied, match="original_author"), transaction.atomic():
            manager.bulk_create([Message(channel=desk, original_author_id=desk.owner_id)])
        with pytest.raises(PermissionDenied, match="original_author"), transaction.atomic():
            manager.filter(pk=message.pk).update(original_author_id=desk.owner_id)
        message.original_author_id = desk.owner_id
        with pytest.raises(PermissionDenied, match="original_author"), transaction.atomic():
            manager.bulk_update([message], fields=("original_author",))
    message.refresh_from_db()
    assert message.original_author_id is None


def test_public_thread_post_cannot_accept_a_raw_author_id(desk: Any) -> None:
    message = Message.objects.compose(channel=desk, to=["reader@example.test"], actor=desk.owner, text="Thread root.")
    with system_context(reason="fixtures.load"):
        with pytest.raises(TypeError, match="original_author_id"):
            Message.objects.post_to_thread(message.thread, body="Forged", original_author_id=desk.owner_id)
        post = Message.objects.post_to_thread(message.thread, body="Imported", created_by_id=desk.owner_id)
    assert post.original_author_id is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("deferred", [False, True], ids=["full", "deferred"])
def test_ordinary_save_cannot_restore_proof_invalidated_during_save(desk: Any, deferred: bool) -> None:
    message = Message.objects.compose(
        channel=desk, to=["reader@example.test"], actor=desk.owner, authored_user=desk.owner, text="Original body.",
    )
    assert message.original_author_id == desk.owner_id
    loaded, release = Event(), Event()

    def save_preview() -> None:
        try:
            with system_context(reason="tests.messaging.concurrent_ordinary_save"):
                rows = Message._base_manager
                if deferred:
                    rows = rows.only("preview", "original_author")
                stale = rows.get(pk=message.pk)
                assert stale.original_author_id == desk.owner_id
                loaded.set()
                assert release.wait(10)
                stale.preview = "Ordinary update"
                stale.save()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(save_preview)
        try:
            assert loaded.wait(10)
            with system_context(reason="fixtures.load"):
                Part.objects.create(message=message, role="header", name="Added content")
        finally:
            release.set()
        pending.result(timeout=10)

    message.refresh_from_db()
    assert message.preview == "Ordinary update"
    assert message.original_author_id is None
    with system_context(reason="tests.messaging.explicit_authorship_assignment"):
        with pytest.raises(PermissionDenied, match="original_author"), transaction.atomic():
            message.save(update_fields=("original_author",))


@pytest.mark.parametrize(
    "mutation", ["create", "bulk_create", "save", "update", "bulk_update", "delete", "move", "attach"],
)
def test_part_mutations_clear_current_author_proof(desk: Any, mutation: str) -> None:
    message, other = (
        Message.objects.compose(
            channel=desk, to=["reader@example.test"], actor=desk.owner, authored_user=desk.owner, text=body,
        )
        for body in ("Native body", "Other authored message")
    )
    assert message.original_author_id == other.original_author_id == desk.owner_id
    with system_context(reason="fixtures.load"):
        part = Part.objects.get(message=message, role="body")
        if mutation == "create":
            Part.objects.create(message=message, role="header", name="Extra")
        elif mutation == "bulk_create":
            Part.objects.bulk_create([Part(message=message, role="header", name="Extra")])
        elif mutation == "save":
            part.role = "header"
            part.save(update_fields=("role",))
        elif mutation == "update":
            Part._base_manager.filter(pk=part.pk).update(role="header")
        elif mutation == "bulk_update":
            part.role = "header"
            Part.objects.bulk_update([part], fields=("role",))
        elif mutation == "delete":
            Part.objects.filter(pk=part.pk).delete()
        elif mutation == "move":
            with pytest.raises(ValidationError, match="binding changes only"), transaction.atomic():
                Part.objects.filter(pk=part.pk).update(message=other)
            message.refresh_from_db()
            other.refresh_from_db()
            assert message.original_author_id == other.original_author_id == desk.owner_id
            return
        else:
            Part.objects.attach_files(message, [_file(desk.owner, b"additional attachment")])
    message.refresh_from_db()
    other.refresh_from_db()
    assert message.original_author_id is None
    assert other.original_author_id == (None if mutation == "move" else desk.owner_id)


@pytest.mark.parametrize("referent", ["fragment", "file"])
def test_removing_a_content_referent_clears_proof(desk: Any, referent: str) -> None:
    attachment = _file(desk.owner, b"native attachment")
    message = Message.objects.compose(
        channel=desk, to=["reader@example.test"], actor=desk.owner, authored_user=desk.owner,
        text="Native message with file.", attachments=[attachment],
    )
    assert message.original_author_id == desk.owner_id
    with system_context(reason="tests.messaging.removed.content"):
        if referent == "file":
            Part.objects.get(message=message, file__isnull=False).file.purge()
        else:
            part = Part.objects.get(message=message, fragment__isnull=False)
            fragment = part.fragment
            with pytest.raises(ValidationError, match="Fragment content is immutable"):
                type(fragment)._base_manager.filter(pk=fragment.pk).update(text="Forged")
            fragment.delete()
    message.refresh_from_db()
    assert message.original_author_id is None


@pytest.mark.django_db(transaction=True)
def test_external_file_replacement_serializes_with_native_attachment_authorship(desk: Any) -> None:
    file = _file(desk.owner, b"version one")
    replacement_digest = hashlib.sha256(b"version two").hexdigest()
    replacing, release, composing = Event(), Event(), Event()
    with system_context(reason="tests.messaging.external.authorship"):
        drive = file.drive

    def compose() -> Any:
        return Message.objects.compose(
            channel=desk, to=["reader@example.test"], actor=desk.owner, authored_user=desk.owner,
            text="This native approval includes its attachment.", attachments=[file],
        )

    original = compose()
    assert original.original_author_id == desk.owner_id

    def pause_replacement(sender: Any, instance: Any, **kwargs: Any) -> None:
        if instance.pk == file.pk:
            replacing.set()
            assert release.wait(10)

    def replace() -> Any:
        try:
            return File.objects.index_external(
                drive=drive, storage_path=file.storage_path, filename=file.filename,
                content_hash=replacement_digest, size_bytes=len(b"version two"), owner_id=desk.owner_id,
            )
        finally:
            connections.close_all()

    def compose_during_replacement() -> Any:
        try:
            composing.set()
            return compose()
        finally:
            connections.close_all()

    file_content_replacing.connect(pause_replacement, sender=File)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending_file = pool.submit(replace)
            try:
                assert replacing.wait(10)
                pending_message = pool.submit(compose_during_replacement)
                assert composing.wait(10)
                assert not pending_message.done()
            finally:
                release.set()
            assert pending_file.result(timeout=10).content_hash == replacement_digest
            retained = pending_message.result(timeout=10)
    finally:
        file_content_replacing.disconnect(pause_replacement, sender=File)

    original.refresh_from_db()
    assert original.original_author_id is None
    assert retained.original_author_id == desk.owner_id
    with system_context(reason="tests.messaging.external.authorship.read"):
        assert retained.parts.get(file__isnull=False).file.content_hash == replacement_digest


def test_the_text_part_comes_from_the_text_and_never_from_the_html(desk: Any) -> None:
    owner = desk.owner
    bodies = {
        "text": {"text": "Plain words."},
        "both": {"text": "Plain words.", "html": "<p>Rich <b>words</b>.</p>"},
        "html": {"html": "<style>p { color: red }</style><p>Rich words.</p>"},
    }
    types = {}
    for name, body in bodies.items():
        message = Message.objects.compose(channel=desk, to=["reader@example.test"], actor=owner, **body)
        types[name] = [part.get_content_type() for part in _wire(desk, message).walk()]
    assert types["text"] == ["text/plain"]
    assert types["both"] == ["multipart/alternative", "text/plain", "text/html"]
    assert "text/plain" not in types["html"] and "text/html" in types["html"]


def _read_back(raw: bytes) -> str:
    """The subject a reader's mail library parses out of a message's bytes."""

    return str(message_from_bytes(raw, policy=email.policy.default)["Subject"])


def _subjects(channel: Any, message: Any) -> tuple[str, str, str]:
    """The subject compose stored, the one read back off the wire, and the one a provider's own mail carries.

    A provider's HTTP API takes the subject as a string and writes its own header from it.
    """

    with system_context(reason="tests.messaging.compose.subject"):
        stored = message.title()
        built = channel.backend.email_message(message)
    provided = EmailMessage(policy=email.policy.default)
    provided["Subject"] = built.subject
    return stored, _read_back(built.message().as_bytes()), _read_back(provided.as_bytes())


def _one_plain_line(subject: str) -> bool:
    return not any(unicodedata.category(character) in ("Cc", "Zl", "Zp") for character in subject)


ENCODED_WORDS = {
    "terminated": "Invoice =?utf-8?q?=E2=80=AE?= ready",
    "unterminated": "x =?utf-8?q?=E2=80=AE y",
    "mid-word": "abc=?utf-8?b?4oCu?=def",
    "empty charset": "a =??q?=E2=80=AE?= b",
    "unknown charset": "a =?x-nope?q?=E2=80=AE?= b",
    "upper case": "a =?UTF-8?Q?=E2=80=AE?= b",
    "encoded CR LF": "Hi =?utf-8?q?a=0D=0ABcc=3A?= evil@example.com there",
    "encoded NUL": "x =?utf-8?q?=00?= y",
    "escape sequence": "x =?utf-8?q?=1B[31m?= y",
    "typed control": "Tab\there \x1b[31m red",
}


@pytest.mark.parametrize("subject", ENCODED_WORDS.values(), ids=ENCODED_WORDS)
def test_a_subject_is_sent_and_read_back_as_it_is_stored(desk: Any, subject: str) -> None:
    """No encoded word or control character survives into what is stored, sent or read: they are one string."""

    message = Message.objects.compose(channel=desk, to=["r@example.test"], subject=subject, text="t", actor=desk.owner)
    stored, wire, provided = _subjects(desk, message)
    assert stored == wire == provided
    assert _one_plain_line(stored)


def test_a_subject_that_opens_no_encoded_word_is_kept_as_typed(desk: Any) -> None:
    message = Message.objects.compose(
        channel=desk, to=["r@example.test"], subject="2+2=? and more", text="t", actor=desk.owner,
    )
    assert _subjects(desk, message) == ("2+2=? and more",) * 3


def test_a_reply_to_a_title_holding_an_encoded_word_is_written_on_one_line(desk: Any) -> None:
    """A hostile inbound subject never makes its conversation unanswerable, nor reaches a reader decoded."""

    raw = (
        b"From: Mallory <mallory@example.test>\r\nTo: desk@example.test\r\nMessage-ID: <hostile@example.test>\r\n"
        b"Subject: =?utf-8?q?=3D=3Futf-8=3Fq=3F=3DE2=3D80=3DAE=3F=3D_and_=3D=3Futf-8=3Fq=3Fa=3D0D=3D0ABcc=3A=3F=3D?="
        b"\r\n\r\nbody\r\n"
    )
    with system_context(reason="tests.messaging.compose.hostile"):
        (reply_to,) = Message.objects.ingest([parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)], channel=desk)
        assert "=?utf-8?q?" in reply_to.thread.display_title
    reply = Message.objects.compose(reply_to=reply_to, text="Answer.", actor=desk.owner)
    stored, wire, provided = _subjects(desk, reply)
    assert stored == wire == provided
    assert stored.startswith("Re: ") and _one_plain_line(stored)


def _delivered(message: Any) -> EmailMessage:
    """Deliver ``message`` through the test mailer as the worker does, and return the bytes it sent, parsed."""

    assert deliver_message(message._meta.label_lower, message.pk, message.external_id)["delivered"]
    return message_from_bytes(mail.outbox[-1].message().as_bytes(), policy=email.policy.default)


def test_an_answer_to_a_sender_named_with_an_encoded_word_is_delivered_to_that_sender(desk: Any, settings: Any) -> None:
    """A hostile inbound name reaches the wire as written, never decoded into another name the envelope refuses."""

    settings.MAILERS = MAILERS
    raw = (
        b"From: =?utf-8?q?=3D=3Futf-8=3Fq=3Fceo=3D40bank.test=3F=3D?= <mallory@example.test>\r\n"
        b"To: desk@example.test\r\nMessage-ID: <hostile-name@example.test>\r\nSubject: Hello\r\n\r\nbody\r\n"
    )
    with system_context(reason="tests.messaging.compose.hostile_name"):
        (reply_to,) = Message.objects.ingest([parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)], channel=desk)
        stored = (reply_to.sender.display_name, reply_to.sender.value)
    assert stored == ("=?utf-8?q?ceo=40bank.test?=", "mallory@example.test")
    reply = Message.objects.compose(reply_to=reply_to, text="Answer.", actor=desk.owner, queued=True)
    (to,) = _delivered(reply)["To"].addresses
    assert (to.display_name, to.addr_spec) == (header_text(stored[0]), stored[1])
    assert to.display_name == "= ?utf-8?q?ceo=40bank.test?="
    assert mail.mailers["smtp"].prep_address(str(to)) == stored[1]


def test_an_internationalised_domain_is_delivered_in_its_ascii_form(desk: Any, settings: Any) -> None:
    """Typed or taken from an inbound sender, the address is stored as written and sent with its domain in IDNA form."""

    settings.MAILERS = MAILERS
    raw = (
        "From: Ada <ada@exämple.test>\r\nTo: desk@example.test\r\nMessage-ID: <idn@example.test>\r\n"
        "Subject: Hello\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nbody\r\n"
    ).encode()
    with system_context(reason="tests.messaging.compose.idn"):
        (reply_to,) = Message.objects.ingest([parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)], channel=desk)
    typed = Message.objects.compose(
        channel=desk, to=["Ada <ada@exämple.test>"], text="Hi.", actor=desk.owner, queued=True,
    )
    answer = Message.objects.compose(reply_to=reply_to, text="Answer.", actor=desk.owner, queued=True)
    for message in (typed, answer):
        with system_context(reason="tests.messaging.compose.idn"):
            assert Recipient._base_manager.get(message=message).handle.value == "ada@exämple.test"
        (to,) = _delivered(message)["To"].addresses
        assert (to.display_name, to.addr_spec) == ("Ada", "ada@xn--exmple-cua.test")
        assert mail.mailers["smtp"].prep_address(str(to)) == "ada@xn--exmple-cua.test"


def test_mail_in_a_mailbox_thread_an_earlier_version_folded_into_a_record_stays_its_owners(desk: Any) -> None:
    """The record's moderator removes what was received on the chatter, never a colleague's own mail in its group."""

    owner = desk.owner
    colleague = make_user("compose-folded-colleague")
    mailbox = make_integration("compose-folded-mailbox", model=Channel, backend_class="manual", owner=colleague)
    with system_context(reason="tests.messaging.compose.folded"):
        doc = ChatterDoc.objects.create(title="Quote 7")
    grant(doc, "manager", owner)
    sent = Message.objects.compose(channel=desk, record=doc, to=["client@example.test"], subject="Quote 7",
                                   text="Here is the quote.", actor=owner)
    private = (
        b"From: friend@example.test\r\nTo: colleague@example.test\r\nMessage-ID: <private@example.test>\r\n"
        b"Subject: Between us\r\n\r\nPrivate note.\r\n"
    )
    planted = (
        f"From: stranger@evil.test\r\nTo: desk@example.test\r\nMessage-ID: <planted@evil.test>\r\n"
        f"In-Reply-To: <{sent.external_id}>\r\nSubject: Re: Quote 7\r\n\r\nPay this other account.\r\n"
    ).encode()
    with system_context(reason="tests.messaging.compose.folded"):
        (mail,) = Message.objects.ingest(
            [parse_message(private, mailbox="INBOX", uid=1, uidvalidity=1)], channel=mailbox,
        )
        (spam,) = Message.objects.ingest([parse_message(planted, mailbox="INBOX", uid=2, uidvalidity=1)], channel=desk)
        chatter = doc.message_thread(create=False)
        chatter.fold([Thread._base_manager.get(pk=mail.thread_id)])  # as source identity folded one before
    with actor_context(owner):
        record = ChatterDoc.objects.with_actor(owner).get(pk=doc.pk)
        rows, _count = Message.objects.for_record(record)
        assert {row.pk: row.can_trash(moderate_access=True) for row in rows if row.pk in (mail.pk, spam.pk)} == {
            mail.pk: False, spam.pk: True,
        }
        with pytest.raises(ValidationError) as retained:
            record.message_trash(Message.objects.in_record(record, mail.public_id), reason="moderated")
        record.message_trash(Message.objects.in_record(record, spam.public_id), reason="spam")
        removed, _count = record.message_removed()
    assert retained.value.code == "retained"
    assert [message.pk for message in removed] == [spam.pk]
    assert not Message._base_manager.get(pk=mail.pk).is_trashed


def test_a_stored_message_keeps_the_kind_it_was_ingested_with_through_every_re_sync(desk: Any) -> None:
    """An answer stored as a comment before email answers landed as email stays one, edited or not."""

    owner = desk.owner
    with system_context(reason="tests.messaging.compose.kept_kind"):
        doc = ChatterDoc.objects.create(title="Invoice 10")
    grant(doc, "manager", owner)
    sent = Message.objects.compose(channel=desk, record=doc, to=["client@example.test"], subject="Invoice 10",
                                   text="Your invoice.", actor=owner)

    def answer(text: str) -> Any:
        raw = (
            f"From: client@example.test\r\nTo: desk@example.test\r\nMessage-ID: <earlier@example.test>\r\n"
            f"In-Reply-To: <{sent.external_id}>\r\nSubject: Re: Invoice 10\r\n\r\n{text}\r\n"
        ).encode()
        return parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)

    with system_context(reason="tests.messaging.compose.kept_kind"):
        (earlier,) = Message.objects.ingest([answer("Thanks.")], channel=desk)
        Message._base_manager.filter(pk=earlier.pk).update(message_type="comment")  # as ingested before
        kinds = []
        for text in ("Thanks.", "Thanks, corrected."):
            Message.objects.ingest([answer(text)], channel=desk)
            kinds.append(Message._base_manager.get(pk=earlier.pk).message_type)
    assert kinds == ["comment", "comment"]


def test_mail_a_stranger_sends_onto_a_records_chatter_is_removable_and_mail_sent_from_it_is_retained(
    desk: Any,
) -> None:
    """Anyone who saw a chatter mail's Message-ID can answer onto the record; its moderator can take it off."""

    owner = desk.owner
    with system_context(reason="tests.messaging.compose.planted"):
        doc = ChatterDoc.objects.create(title="Invoice 9")
    grant(doc, "manager", owner)
    sent = Message.objects.compose(channel=desk, record=doc, to=["client@example.test"], subject="Invoice 9",
                                   text="Your invoice.", actor=owner)
    raw = (
        f"From: stranger@evil.test\r\nTo: desk@example.test\r\nMessage-ID: <planted@evil.test>\r\n"
        f"In-Reply-To: <{sent.external_id}>\r\nSubject: Re: Invoice 9\r\n\r\nPay this other account.\r\n"
    ).encode()
    with system_context(reason="tests.messaging.compose.planted"):
        (planted,) = Message.objects.ingest([parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)], channel=desk)
        assert planted.thread_id == doc.message_thread(create=False).pk
    with actor_context(owner):
        record = ChatterDoc.objects.with_actor(owner).get(pk=doc.pk)
        assert Message.objects.with_actor(owner).get(pk=planted.pk).can_trash(moderate_access=True)
        record.message_trash(Message.objects.with_actor(owner).get(pk=planted.pk), reason="spam")
        with pytest.raises(ValidationError) as retained:
            record.message_trash(Message.objects.with_actor(owner).get(pk=sent.pk))
    assert Message._base_manager.get(pk=planted.pk).is_trashed
    assert not Message._base_manager.get(pk=sent.pk).is_trashed
    assert (retained.value.code, retained.value.messages) == (
        "retained", ["Only comments and received messages can be removed."],
    )


@pytest.mark.parametrize("queued", [True, False], ids=["queued", "a-draft"])
@pytest.mark.parametrize("role", ["to", "cc", "bcc"])
def test_an_address_whose_local_part_no_transport_carries_is_refused_under_its_role(
    desk: Any, role: str, queued: bool,
) -> None:
    """No transport here speaks SMTPUTF8: a compose to such an address, queued or held as a draft, is refused under
    the role it was typed in, with the reason a person can act on, before anything is written: no message, no
    recipient row, and no handle for the address."""

    entry = "jörg@example.test"
    with system_context(reason="tests.messaging.compose.utf8_local"):
        handles, rows = Handle._base_manager.count(), _rows()
    with _refused(key=role, code="cannot_carry") as refused:
        Message.objects.compose(channel=desk, **{role: [entry]}, text="Hi.", actor=desk.owner, queued=queued)
    assert refused.value.message_dict == {
        role: ["This mail transport cannot carry jörg@example.test: its part before the @ is outside ASCII."],
    }
    with system_context(reason="tests.messaging.compose.utf8_local"):
        assert (Handle._base_manager.count(), _rows()) == (handles, rows)
        assert not Handle._base_manager.filter(value=entry).exists()


@pytest.mark.parametrize(
    ("path", "address", "reason"),
    [
        ("an-answer", "jörg@example.test", "its part before the @ is outside ASCII"),
        ("an-answer", "kate@ex\uff3fample.test", "its domain is not a host name"),
        ("a-merge", "jörg@example.test", "its part before the @ is outside ASCII"),
    ],
    ids=[
        "an-answer-to-a-sender-whose-part-before-the-at-is-outside-ascii",
        "an-answer-to-a-sender-whose-domain-is-no-host-name",
        "a-persons-mail-to-an-address-merged-into-one-it-cannot-carry",
    ],
)
def test_a_recipient_no_compose_was_handed_that_the_transport_cannot_carry_fails_delivery_saying_so(
    desk: Any, settings: Any, path: str, address: str, reason: str,
) -> None:
    """Only an address no compose was handed reaches the delivery uncarried: one an answer inherits from its parent,
    which inbound mail stores as it came, and the kept handle a contact manager merged a person's address
    into. The compose writes it, its row recording no address, and the delivery is refused with the reason a person
    can act on, never the codec's error."""

    settings.MAILERS = MAILERS
    if path == "an-answer":
        reply_to = _receive(desk, "uncarried", sender=address)
        message = Message.objects.compose(reply_to=reply_to, text="Answer.", actor=desk.owner, queued=True)
    else:
        with system_context(reason="tests.messaging.compose.uncarried"):
            merged = Handle.objects.upsert(platform="email", value="client@example.test")
            kept = Handle.objects.upsert(platform="email", value=address)
        _merge_as_contact_manager(kept, merged)
        message = Message.objects.compose(
            channel=desk, to=["client@example.test"], text="Hi.", actor=desk.owner, queued=True,
        )
    ((landed, recorded),) = _rows_and_addresses(message)
    assert recorded == ""
    sent = len(mail.outbox)
    assert deliver_message(message._meta.label_lower, message.pk, message.external_id)["status"] == "failed"
    assert len(mail.outbox) == sent
    with system_context(reason="tests.messaging.compose.uncarried"):
        stored = Message._base_manager.get(pk=message.pk)
        shown = Handle._base_manager.get(pk=landed).value
    assert stored.status == "failed"
    assert stored.local_fact("delivery_error") == (
        f"This mail transport cannot carry {shown}: {reason}. Send to another address of this contact."
    )


def test_a_mail_sent_from_a_records_chatter_is_answered_and_its_answer_answered_by_email(
    desk: Any, settings: Any,
) -> None:
    """Send, receive and reply: the customer's answer lands on the chatter as an email, and is answered as one."""

    settings.MAILERS = MAILERS
    owner = desk.owner
    with system_context(reason="tests.messaging.compose.round_trip"):
        doc = ChatterDoc.objects.create(title="Invoice 42")
    grant(doc, "manager", owner)
    sent = Message.objects.compose(
        channel=desk, record=doc, to=["Client <client@example.test>"], subject="Invoice 42",
        text="Please find the invoice attached.", actor=owner, queued=True,
    )
    wire = _delivered(sent)
    raw = (
        f"From: Client <client@example.test>\r\nTo: {wire['From']}\r\nMessage-ID: <paid@example.test>\r\n"
        f"In-Reply-To: {wire['Message-ID']}\r\nReferences: {wire['Message-ID']}\r\nSubject: Re: Invoice 42\r\n"
        "\r\nThanks, paid.\r\n"
    ).encode()
    with system_context(reason="tests.messaging.compose.round_trip"):
        (received,) = Message.objects.ingest([parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)], channel=desk)
        chatter = doc.message_thread(create=False).pk
    assert (received.message_type, received.thread_id, received.reply_to_id) == ("email", chatter, sent.pk)
    answer = Message.objects.compose(reply_to=received, text="Receipt attached.", actor=owner, queued=True)
    assert (answer.message_type, answer.thread_id) == ("email", chatter)
    out = _delivered(answer)
    assert ([address.addr_spec for address in out["To"].addresses], out["In-Reply-To"]) == (
        ["client@example.test"], "<paid@example.test>",
    )


@pytest.mark.parametrize(
    ("values", "key", "code"),
    [
        ({"local": {"delivery_attempts": 3}}, "local", "reserved"),
        ({"queued": True, "scheduled_at": timezone.now() + timedelta(hours=1)}, "scheduled_at", "queued"),
        ({"subject": "One\nTwo"}, "subject", "invalid"),
        ({"text": "  ", "html": ""}, "text", "required"),
        ({"to": ["not an address"]}, "to", "invalid"),
        ({"to": [], "cc": ["Reader <reader@example>"]}, "cc", "invalid"),
        ({"to": [], "bcc": ["x" * 320 + "@example.test"]}, "bcc", "invalid"),
        ({"to": []}, "to", "required"),
        ({"sender": "desk"}, "sender", "channel_sender"),
    ],
)
def test_a_new_message_is_refused_before_anything_is_written(
    desk: Any, values: dict[str, Any], key: str, code: str,
) -> None:
    with system_context(reason="tests.messaging.compose.sender"):
        handle = Handle.objects.upsert(platform="email", value="desk@example.test")
    values = {"text": "Hello.", "to": ["reader@example.test"], **values}
    if values.get("sender") == "desk":
        values["sender"] = handle
    with _refused(key=key, code=code):
        Message.objects.compose(channel=desk, actor=desk.owner, idempotency_key=f"refused-{key}", **values)


def test_a_refusal_that_followed_a_write_is_seen_in_what_the_call_executed(desk: Any) -> None:
    """The refusal check reads the statements: a late refusal is caught though its rollback leaves no row.

    A keyed call claims its key before present state decides it, so a channel whose
    configured sender is invalid refuses it after that write.
    """

    unsendable = make_integration(
        "compose-invalid-sender", model=Channel, backend_class="email", config={"from_email": "not an address"},
    )
    before = _rows()
    with pytest.raises(AssertionError), _refused(key="channel"):
        Message.objects.compose(
            channel=unsendable, to=["reader@example.test"], text="Hi.", actor=unsendable.owner, idempotency_key="late",
        )
    assert _rows() == before


def test_an_anchor_is_refused_with_what_it_cannot_take(desk: Any) -> None:
    request = _receive(desk, "anchor")
    with system_context(reason="tests.messaging.compose.anchor"):
        doc = ChatterDoc.objects.create(title="Anchor")
        handle = Handle.objects.upsert(platform="email", value="desk@example.test")
    for values, key, code in (
        ({"reply_to": request, "channel": desk}, "channel", "reply_anchored"),
        ({"reply_to": request, "record": doc}, "record", "reply_anchored"),
        ({"record": doc, "to": ["reader@example.test"]}, "channel", "required"),
        ({"reply_to": request, "subject": "Other"}, "subject", "reply_titled"),
        ({"reply_to": request, "to": ["other@example.test"]}, "to", "reply_addressed"),
        ({"reply_to": request, "sender": handle}, "sender", "channel_sender"),
    ):
        with _refused(key=key, code=code):
            Message.objects.compose(text="Hello.", actor=desk.owner, **values)


def test_an_email_reply_on_a_channel_that_cannot_send_is_refused_even_held(desk: Any) -> None:
    request = _receive(desk, "unsendable")
    with override_settings(MAILERS=NO_TRANSPORT), _refused(
        OutboundEmailNotConfigured, key="channel", code="OUTBOUND_EMAIL_NOT_CONFIGURED",
    ):
        Message.objects.compose(reply_to=request, text="Which team?", actor=desk.owner)
    manual = make_integration("compose-manual", model=Channel, backend_class="manual")
    with _refused(OutboundEmailChannelMissing, key="channel", code="OUTBOUND_EMAIL_CHANNEL_MISSING"):
        Message.objects.compose(channel=manual, to=["reader@example.test"], text="Hello.", actor=manual.owner)


def test_the_permission_to_send_is_the_channels_one_named_permission(
    desk: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer gate and the new-message gate both decide ``Channel.reply_permission``, so renaming it moves both."""

    request = _receive(desk, "named-permission")
    reader = make_user("compose-named-permission-reader")
    grant(desk.integration_ptr, "viewer", reader)
    with pytest.raises(PermissionDenied):
        Message.objects.compose(channel=desk, to=["named@example.test"], text="Hi.", actor=reader)
    monkeypatch.setattr(Channel, "reply_permission", "read")
    answer = Message.objects.compose(reply_to=request, text="Which team?", actor=reader)
    new = Message.objects.compose(channel=desk, to=["named@example.test"], text="Hi.", actor=reader)
    assert (answer.reply_to_id, new.channel_id) == (request.pk, desk.pk)


def test_a_refused_reply_writes_no_permission_audit_row(desk: Any) -> None:
    """Who may answer is decided under the actor before anything is read elevated, so no refusal is audited."""

    request = _receive(desk, "audited")
    reader = make_user("compose-audit-reader")
    grant(desk.integration_ptr, "viewer", reader)
    refusals = (
        (PermissionDenied, {"actor": make_user("compose-audit-outsider")}, True),
        (PermissionDenied, {"actor": reader}, True),
        (OutboundEmailNotConfigured, {"actor": desk.owner}, False),
    )
    for error, values, configured in refusals:
        before = PermissionAuditEvent.objects.count()
        with override_settings(MAILERS=MAILERS if configured else NO_TRANSPORT), pytest.raises(error):
            Message.objects.compose(reply_to=request, text="Which team?", **values)
        assert PermissionAuditEvent.objects.count() == before, values


def test_a_keyed_retry_returns_its_original_after_the_channel_stops_sending(desk: Any) -> None:
    """Present state is read after the replay: a retry finds its message, a first call is refused unwritten."""

    owner = desk.owner
    request = _receive(desk, "retried")
    reply = Message.objects.compose(reply_to=request, text="Which team?", actor=owner, idempotency_key="retry-reply")
    new = Message.objects.compose(channel=desk, to=["reader@example.test"], text="Hello.", actor=owner,
                                  idempotency_key="retry-new")
    rows = _rows()
    with override_settings(MAILERS=NO_TRANSPORT):
        again = Message.objects.compose(
            reply_to=request, text="Which team?", actor=owner, idempotency_key="retry-reply"
        )
        repeated = Message.objects.compose(channel=desk, to=["reader@example.test"], text="Hello.", actor=owner,
                                           idempotency_key="retry-new")
        with pytest.raises(OutboundEmailNotConfigured):
            Message.objects.compose(reply_to=request, text="Which team?", actor=owner, idempotency_key="first")
    assert (again.pk, repeated.pk, _rows()) == (reply.pk, new.pk, rows)
    assert not changeset_model()._base_manager.filter(key="first").exists()


def test_a_chat_reply_is_plain_text_from_an_explicit_sender_on_its_platform(desk: Any) -> None:
    chat = make_integration("compose-chat", model=Channel, backend_class="manual")
    question = _receive(chat, "room/1", sender="U-asker", platform="slack", thread=ParsedThread(external_id="room"))
    with system_context(reason="tests.messaging.compose.chat"):
        slack, email = (Handle.objects.upsert(platform=platform, value=value)
                        for platform, value in (("slack", "U-desk"), ("email", "desk@example.test")))
    attachment = _file(chat.owner, b"chat attachment")
    for values, key, code in (
        ({}, "sender", "invalid"), ({"sender": email}, "sender", "invalid"),
        ({"sender": slack, "html": "<p>Yes.</p>"}, "html", "plain_text"),
        ({"sender": slack, "attachments": [attachment]}, "attachments", "plain_text"),
    ):
        with _refused(key=key, code=code):
            Message.objects.compose(reply_to=question, text="Yes.", actor=chat.owner, **values)
    reply = Message.objects.compose(reply_to=question, text="Yes.", sender=slack, actor=chat.owner)
    assert (reply.message_type, reply.sender_id, reply.title()) == ("chat", slack.pk, "")
    assert not Recipient._base_manager.filter(message=reply).exists()


REREAD = {
    "a<b@example.test": ("b@example.test",),
    "a:b@example.test": ("b@example.test",),
    "a(comment)@example.test": ("a@example.test",),
    "team:a@example.test;": ("a@example.test",),
    "a@x.test,b@example.test": ("a@x.test", "b@example.test"),
    "a@example.test junk": ("a@example.testjunk",),
    "a@example.test(c)": ("a@example.test",),
    "eve@example.test (Eve)": ("eve@example.test",),
}
"""Entries a mail library reads as another address, or as several: each would land the addresses beside it."""


@pytest.mark.parametrize("entry", REREAD)
def test_an_entry_compose_would_read_as_another_address_is_refused(desk: Any, entry: str) -> None:
    with _refused(key="to", code="invalid"):
        Message.objects.compose(channel=desk, to=[entry], text="Hi.", actor=desk.owner)
    assert not Handle._base_manager.filter(value__in=REREAD[entry]).exists()


@pytest.mark.parametrize("role", ["to", "cc", "bcc"])
@pytest.mark.parametrize("entry", [
    "=?us-ascii?q?boss?=@example.test",
    "=?utf-8?q?b=40evil.test?=@example.test",
    "=?utf-8?q?ceo=40bank.test?= <eve@example.test>",
    '"Eve\tX" <eve@example.test>',
    '"Eve\x1bX" <eve@example.test>',
    "Eve\u2028X <eve@example.test>",
])
def test_an_entry_a_mail_header_would_not_carry_as_typed_is_refused_under_its_role(
    desk: Any, role: str, entry: str,
) -> None:
    """A mail library decodes an encoded word into another address or name, and rewrites a control character."""

    with _refused(key=role, code="invalid"):
        Message.objects.compose(channel=desk, **{role: [entry]}, text="Hi.", actor=desk.owner)
    assert not Handle._base_manager.filter(value__in=("boss@example.test", "b@evil.test", "eve@example.test")).exists()


@pytest.mark.parametrize("role", ["to", "cc", "bcc"])
@pytest.mark.parametrize("entry", ["Na\x00me <nul@example.test>", "nul@example.test\x00", "nu\x00l@example.test"])
def test_an_entry_carrying_a_nul_is_refused_under_its_role(desk: Any, role: str, entry: str) -> None:
    """PostgreSQL stores no NUL, so a name holding one would fail the write after it began; it is refused first."""

    with _refused(key=role, code="invalid"):
        Message.objects.compose(channel=desk, **{role: [entry]}, text="Hi.", actor=desk.owner)


@pytest.mark.parametrize(("entry", "expected"), [
    ("Customer@Example.COM", ("", "Customer@Example.COM")),
    ("Name <a@example.test>", ("Name", "a@example.test")),
    ('"Doe, Jane" <jane@example.test>', ("Doe, Jane", "jane@example.test")),
    ("Eve\tX <eve@example.test>", ("Eve X", "eve@example.test")),
])
def test_clean_recipient_returns_exactly_what_compose_lands(desk: Any, entry: str, expected: tuple[str, str]) -> None:
    assert Message.objects.clean_recipient(entry) == expected
    message = Message.objects.compose(channel=desk, to=[entry], text="Hi.", actor=desk.owner)
    with system_context(reason="tests.messaging.compose.clean_recipient"):
        assert Recipient._base_manager.get(message=message).handle.value == expected[1]


@pytest.mark.parametrize("queued", [True, False], ids=["queued", "a-draft"])
@pytest.mark.parametrize("entry", ["jörg@example.test", "kate@ex\uff3fample.test"])
def test_a_persons_compose_refuses_what_the_transport_cannot_carry_as_clean_sendable_recipient_does(
    desk: Any, entry: str, queued: bool,
) -> None:
    """``clean_recipient`` reads the entry; compose, queued or held as a draft, refuses it under its role with the
    code and words of the whole recipient rule (``clean_sendable_recipient``), before anything is written."""

    assert Message.objects.clean_recipient(entry) == ("", entry)
    with pytest.raises(ValidationError) as asked:
        Message.objects.clean_sendable_recipient(entry)
    with system_context(reason="tests.messaging.compose.clean_recipient"):
        handles, rows = Handle._base_manager.count(), _rows()
    with _refused(key="to", code="cannot_carry") as refused:
        Message.objects.compose(channel=desk, to=[entry], text="Hi.", actor=desk.owner, queued=queued)
    assert refused.value.message_dict == asked.value.message_dict
    with system_context(reason="tests.messaging.compose.clean_recipient"):
        assert (Handle._base_manager.count(), _rows()) == (handles, rows)


@given(st.text(alphabet=string.ascii_letters + '@.<>:;,()" ', max_size=40))
@example("a<b@example.test")
@example("a(b)@example.test")
@example("a@example.test c")
@example("a:b@example.test")
@hypothesis_settings(max_examples=300, deadline=None)
def test_an_entry_is_refused_or_lands_exactly_the_address_it_names(entry: str) -> None:
    """Whatever is typed, compose refuses it or lands one address that the entry itself names."""

    try:
        outgoing = Message.objects._validate_outgoing(
            channel=None,
            reply_to=None,
            record=None,
            sender=None,
            to=(entry,),
            cc=(),
            bcc=(),
            subject="",
            text="x",
            html="",
            attachments=(),
            local={},
            queued=False,
            scheduled_at=None,
        )
    except ValidationError as error:
        assert "to" in error.error_dict
        return
    (addressee,) = outgoing.recipients
    typed = entry.strip()
    assert addressee.address == typed or typed.endswith(f"<{addressee.address}>")


def test_a_schedule_time_without_an_offset_is_refused_before_the_claim(desk: Any) -> None:
    """A naive time is never read in the server's zone; an aware one holds the draft until then."""

    naive = datetime(2030, 1, 1, 10, 0)
    with _refused(key="scheduled_at", code="naive_datetime"):
        Message.objects.compose(
            channel=desk, to=["later@example.test"], text="Hi.", scheduled_at=naive, idempotency_key="naive",
            actor=desk.owner,
        )
    held = Message.objects.compose(
        channel=desk, to=["later@example.test"], text="Hi.", scheduled_at=naive.replace(tzinfo=UTC),
        actor=desk.owner,
    )
    assert held.scheduled_at == naive.replace(tzinfo=UTC)


def _addresses(role: str, count: int) -> list[str]:
    return [f"{role}-{index}@example.test" for index in range(count)]


@pytest.mark.parametrize(("to", "cc", "bcc", "key"), [(51, 0, 0, "to"), (30, 21, 0, "cc"), (20, 20, 11, "bcc")])
def test_more_recipients_than_the_bound_are_refused_under_the_role_that_crosses_it(
    desk: Any, to: int, cc: int, bcc: int, key: str,
) -> None:
    """The three roles share one bound (50 by default), checked before anything is read."""

    with CaptureQueriesContext(connection) as queries, pytest.raises(ValidationError) as refused:
        Message.objects.compose(
            channel=desk, to=_addresses("to", to), cc=_addresses("cc", cc), bcc=_addresses("bcc", bcc),
            text="Hi.", actor=desk.owner,
        )
    assert [(field, error.code) for field, errors in refused.value.error_dict.items() for error in errors] == [
        (key, "too_many"),
    ]
    assert not queries.captured_queries


def test_a_message_at_the_recipient_bound_is_sent(desk: Any) -> None:
    message = Message.objects.compose(
        channel=desk, to=_addresses("to", 48), cc=_addresses("cc", 1), bcc=_addresses("bcc", 1),
        text="Hi.", actor=desk.owner,
    )
    with system_context(reason="tests.messaging.compose.bound"):
        assert Recipient._base_manager.filter(message=message).count() == 50


def test_more_attachments_than_the_bound_are_refused_before_any_file_is_read(desk: Any, settings: Any) -> None:
    files = [_file(desk.owner, f"attachment {index}".encode(), name=f"a{index}.txt") for index in range(3)]
    with CaptureQueriesContext(connection) as queries, pytest.raises(ValidationError) as refused:
        Message.objects.compose(
            channel=desk, to=["bound@example.test"], text="Hi.", attachments=[files[0]] * 21, actor=desk.owner,
        )
    assert [(field, error.code) for field, errors in refused.value.error_dict.items() for error in errors] == [
        ("attachments", "too_many"),
    ]
    assert not queries.captured_queries
    settings.ANGEE_MESSAGING_MAX_ATTACHMENTS = 2
    with _refused(key="attachments", code="too_many"):
        Message.objects.compose(
            channel=desk, to=["bound@example.test"], text="Hi.", attachments=files, actor=desk.owner,
        )
    message = Message.objects.compose(
        channel=desk, to=["bound@example.test"], text="Hi.", attachments=files[:2], actor=desk.owner,
    )
    with system_context(reason="tests.messaging.compose.bound"):
        assert Part._base_manager.filter(message=message, file__isnull=False).count() == 2


def test_the_channels_sender_handle_has_no_creator_and_a_typed_contact_keeps_its_composer(desk: Any) -> None:
    """The first composer on a channel holds nothing of its sender; the person who types a contact holds that."""

    replier = make_user("compose-first-replier")
    grant(desk.integration_ptr, "commenter", replier)
    message = Message.objects.compose(channel=desk, to=["first-contact@example.test"], text="Hi.", actor=replier)
    with system_context(reason="tests.messaging.compose.sender_creator"):
        sender = Handle._base_manager.get(pk=message.sender_id)
        recipient = Recipient._base_manager.select_related("handle").get(message=message).handle
    assert sender.created_by_id is None
    for action in ("read", "write", "delete"):
        assert not Handle._base_manager.get(pk=sender.pk).with_actor(replier).has_access(action), action
    assert recipient.created_by_id == replier.pk


def test_every_writer_lands_an_email_address_on_one_handle(db: None, settings: Any) -> None:
    """The channel's sender, a typed recipient and ingest each land an address on its one handle, as first written."""

    del db
    settings.MAILERS = MAILERS
    channel = make_integration("compose-case", model=Channel, backend_class="email",
                               config={"from_email": "Desk <Desk@Example.TEST>"})
    with system_context(reason="tests.messaging.compose.case"):
        Message.objects.ingest([ParsedMessage(
            external_id="<case@example.test>", platform="email", subject="Hello",
            # The form the IMAP parser emits: trimmed and lower-cased.
            sender=ParsedHandle(platform="email", value="client@example.test"),
            recipients=(ParsedRecipient(handle=ParsedHandle(platform="email", value="desk@example.test")),),
            body=ParsedPart(text="Hello."),
        )], channel=channel)
    message = Message.objects.compose(channel=channel, to=["CLIENT@example.test"], text="Hi.", actor=channel.owner)
    with system_context(reason="tests.messaging.compose.case.read"):
        values = sorted(Handle._base_manager.filter(value__iendswith="@example.test").values_list("value", flat=True))
        recipient = Recipient._base_manager.get(message=message).handle_id
        assert (message.sender.value, values) == ("desk@example.test", ["client@example.test", "desk@example.test"])
        assert recipient == Handle._base_manager.get(value="client@example.test").pk


def test_a_typed_name_never_renames_a_known_handle_and_an_invalid_address_writes_no_handle(desk: Any) -> None:
    with system_context(reason="tests.messaging.compose.names"):
        known = Handle.objects.upsert(platform="email", value="known@example.test", display_name="Known")
        blank = Handle.objects.upsert(platform="email", value="blank@example.test")
    Message.objects.compose(
        channel=desk, to=["Other <Known@Example.test>", "New <new@example.test>"], cc=["Typed <blank@example.test>"],
        text="Hello.", actor=desk.owner,
    )
    names = dict(Handle._base_manager.filter(
        value__in=("known@example.test", "new@example.test", "blank@example.test"),
    ).values_list("value", "display_name"))
    assert names == {"known@example.test": "Known", "new@example.test": "New", "blank@example.test": "Typed"}
    assert Handle._base_manager.get(pk=known.pk).display_name == "Known"
    assert Handle._base_manager.get(pk=blank.pk).display_name == "Typed"
    with _refused(key="to", code="invalid"):
        Message.objects.compose(channel=desk, to=["fresh@example.test", "broken@"], text="Hello.", actor=desk.owner)


def test_a_keyed_compose_replays_its_message_and_refuses_changed_or_discarded_intent(desk: Any) -> None:
    owner = desk.owner
    values = {"channel": desk, "to": ["reader@example.test"], "subject": "Keyed", "text": "Once.", "actor": owner}
    first = Message.objects.compose(**values, idempotency_key="once")
    rows, count = _rows(), Thread._base_manager.get(pk=first.thread_id).message_count
    replay = Message.objects.compose(**values, idempotency_key="once", scheduled_at=timezone.now() + timedelta(days=1))
    assert replay.pk == first.pk
    assert (replay.status, replay.scheduled_at) == ("draft", None)
    assert _rows() == rows
    assert Thread._base_manager.get(pk=first.thread_id).message_count == count == 1
    with pytest.raises(CreationKeyConflict):
        Message.objects.compose(**{**values, "text": "Twice."}, idempotency_key="once")
    with system_context(reason="tests.messaging.compose.discard"):
        Message._base_manager.filter(pk=first.pk).update(is_trashed=True)
    with pytest.raises(ValidationError) as refused:
        Message.objects.compose(**values, idempotency_key="once")
    assert refused.value.error_dict["idempotency_key"][0].code == "discarded"
    assert _rows() == rows


def test_compose_refuses_an_elevated_call(desk: Any) -> None:
    """No elevation is carried into compose, for its owner or anyone else."""

    for actor in (desk.owner, make_user("compose-elevated-outsider")):
        with system_context(reason="tests.messaging.compose.elevated"), _refused(RuntimeError):
            Message.objects.compose(channel=desk, to=["reader@example.test"], text="Hi.", actor=actor,
                                    idempotency_key="elevated")


@pytest.mark.entrypoint_boundaries
@pytest.mark.django_db
def test_compose_runs_as_its_actor_under_a_requests_changeset_with_none_process_wide(settings: Any) -> None:
    """A request or a task opens its own changeset and publishes none process-wide; that one holds compose's rows."""

    settings.MAILERS = MAILERS
    with changeset(fresh=True, change_reason="setup"):
        desk = make_integration("compose-request", model=Channel, backend_class="email", config={"from_email": DESK})
    owner = desk.owner
    with changeset(fresh=True, change_reason="request"):
        plain = Message.objects.compose(channel=desk, to=["fresh-a@example.test"], text="Hi.", actor=owner)
        keyed = Message.objects.compose(channel=desk, to=["fresh-b@example.test"], text="Hi.", actor=owner,
                                        idempotency_key="request-keyed")
    assert plain.pk != keyed.pk
    with system_context(reason="tests.messaging.compose.history"):
        recorded = Thread.history.filter(id=plain.thread_id).values_list("changeset_id", flat=True).first()
        reason = changeset_model()._base_manager.filter(pk=recorded).values_list("change_reason", flat=True).first()
    assert reason == "request"


def test_a_queued_message_is_handed_to_delivery_once_on_commit_and_a_held_one_waits(
    desk: Any, django_capture_on_commit_callbacks: Any,
) -> None:
    owner = desk.owner
    values = {"channel": desk, "to": ["reader@example.test"], "text": "Hello.", "actor": owner}
    with django_capture_on_commit_callbacks(execute=True):
        queued = Message.objects.compose(**values, queued=True)
    assert (queued.status, desk.sent) == ("queued", [DELIVER_MESSAGE_TASK])
    before = _rows()
    with django_capture_on_commit_callbacks(execute=True), pytest.raises(RuntimeError), transaction.atomic():
        Message.objects.compose(**values, queued=True)
        raise RuntimeError("the caller rolls back")
    assert (_rows(), desk.sent) == (before, [DELIVER_MESSAGE_TASK])
    with django_capture_on_commit_callbacks(execute=True):
        held = Message.objects.compose(**values)
        scheduled = Message.objects.compose(**values, scheduled_at=timezone.now() + timedelta(hours=1))
    assert (held.status, held.scheduled_at, scheduled.status) == ("draft", None, "draft")
    assert desk.sent == [DELIVER_MESSAGE_TASK]
    with system_context(reason="tests.messaging.compose.release"):
        assert Message.objects.release_held_messages(now=timezone.now()) == 0
        Message._base_manager.filter(pk=scheduled.pk).update(scheduled_at=timezone.now() - timedelta(seconds=1))
        with django_capture_on_commit_callbacks(execute=True):
            assert Message.objects.release_held_messages(now=timezone.now()) == 1
    assert desk.sent == [DELIVER_MESSAGE_TASK, DELIVER_MESSAGE_TASK]
    assert Message._base_manager.get(pk=held.pk).status == "draft"


SEATS = {
    # seat: (answers a message, sends on the channel, sends on the record)
    "owner": (True, True, True),
    "replier": (True, True, True),
    "reader": (False, False, False),
    "poster": (False, False, False),
    "replier-without-post": (True, True, False),
    "admin": (True, True, True),
    "outsider": (False, False, False),
    "none": (False, False, False),
}


@pytest.mark.parametrize("seat", SEATS)
@pytest.mark.parametrize("anchor", ["reply", "channel", "record"])
def test_the_channels_reply_and_the_records_post_decide_who_composes(desk: Any, seat: str, anchor: str) -> None:
    request = _receive(desk, f"seat-{seat}-{anchor}")
    with system_context(reason="tests.messaging.compose.seat"):
        doc = ChatterDoc.objects.create(title="Seat record")
    actor = (
        desk.owner if seat == "owner" else None if seat == "none"
        else create_platform_admin(f"compose-admin-{anchor}") if seat == "admin" else make_user(f"compose-{seat}")
    )
    grants = {
        "owner": ((doc, "manager"),),
        "replier": ((desk.integration_ptr, "commenter"), (doc, "manager")),
        "reader": ((desk.integration_ptr, "viewer"), (doc, "manager")),
        "poster": ((doc, "manager"),),
        "replier-without-post": ((desk.integration_ptr, "commenter"), (doc, "writer")),
    }
    for row, relation in grants.get(seat, ()):
        grant(row, relation, actor)
    values = {
        "reply": {"reply_to": request},
        "channel": {"channel": desk, "to": ["reader@example.test"]},
        "record": {"channel": desk, "record": doc, "to": ["reader@example.test"]},
    }[anchor]
    allowed = SEATS[seat][("reply", "channel", "record").index(anchor)]
    key = f"seat-{seat}-{anchor}"
    if allowed:
        message = Message.objects.compose(**values, text="Hello.", actor=actor, idempotency_key=key)
        assert message.direction == "outbound"
        return
    with _refused(PermissionDenied):
        Message.objects.compose(**values, text="Hello.", actor=actor, idempotency_key=key)


def test_an_attachment_the_actor_cannot_read_is_refused(desk: Any) -> None:
    stranger = make_user("compose-file-owner")
    with system_context(reason="tests.messaging.compose.hidden_file"):
        private = Drive.objects.create(
            backend=Drive.objects.get(slug="assets").backend,
            slug="private-attachments", name="Private attachments", prefix="private-attachments", owner=stranger,
        )
        hidden, _ = File.objects.ingest_bytes(b"Not yours", filename="hidden.txt", drive_slug=private.slug)
    with _refused(PermissionDenied):
        Message.objects.compose(
            channel=desk, to=["reader@example.test"], text="Hello.", attachments=[hidden], actor=desk.owner,
        )


def test_compose_writes_each_recipient_on_its_messages_thread(desk: Any) -> None:
    request = _receive(desk, "rows", reply_to="Applicant <applicant@example.test>")
    Message.objects.compose(reply_to=request, text="Thanks.", actor=desk.owner)
    Message.objects.compose(channel=desk, to=["a@example.test"], cc=["b@example.test"], text="Hi.", actor=desk.owner)
    _assert_recipients_on_their_messages_threads()


def test_an_email_reply_goes_to_its_reply_to_else_its_sender_and_a_reply_to_without_an_address_is_refused(
    desk: Any,
) -> None:
    """A relay's sender is never answered in place of a Reply-To the handle owner cannot take."""

    owner = desk.owner
    rejected = ("Applicant <applicant@intranet>", "applicant@example.test.", '"a b"@example.test')
    for index, reply_to in enumerate(rejected):
        relayed = _receive(desk, f"relayed-{index}", sender="noreply@forms.example.test", reply_to=reply_to)
        assert relayed.reply_error(actor=owner).error_dict["reply_to"][0].code == "reply_to_invalid"
        with _refused(key="reply_to", code="reply_to_invalid"):
            Message.objects.compose(reply_to=relayed, text="Thanks.", actor=owner)
    answered = {
        "reply-to": _receive(desk, "relayed-ok", sender="relay@example.test", reply_to="Ann <Ann@Example.test>"),
        "sender": _receive(desk, "direct", sender="requester@example.test"),
    }
    replies = {
        name: Message.objects.compose(reply_to=reply_to, text="Thanks.", actor=owner)
        for name, reply_to in answered.items()
    }
    with system_context(reason="tests.messaging.compose.reply_to.read"):
        to = {name: list(Recipient._base_manager.filter(message=reply).values_list("handle__value", flat=True))
              for name, reply in replies.items()}
    assert to == {"reply-to": ["Ann@Example.test"], "sender": ["requester@example.test"]}
    unaddressed = _receive(desk, "unaddressed", sender=None)
    assert unaddressed.reply_error(actor=owner).error_dict["reply_to"][0].code == "reply_unaddressed"


def test_an_answer_goes_once_to_each_new_address_a_reply_to_names_as_the_header_first_spells_it(desk: Any) -> None:
    """Two spellings of one address in a Reply-To are one recipient, addressed as the header first spells it."""

    relayed = _receive(
        desk, "relayed-twice", sender="relay@example.test",
        reply_to="Ann <Ann@Example.test>, ann@EXAMPLE.test, Bob <bob@xn--bcher-kva.example>, bob@bücher.example",
    )
    assert relayed.reply_addresses(actor=desk.owner) == {"Ann@Example.test": "Ann", "bob@xn--bcher-kva.example": "Bob"}
    reply = Message.objects.compose(reply_to=relayed, text="Thanks.", actor=desk.owner)
    with system_context(reason="tests.messaging.compose.reply_to.twice"):
        to = list(Recipient._base_manager.filter(message=reply).order_by("pk").values_list("handle__value", flat=True))
    assert to == ["Ann@Example.test", "bob@xn--bcher-kva.example"]
    assert _wire(desk, reply)["To"] == "Ann <Ann@Example.test>, Bob <bob@xn--bcher-kva.example>"


def test_an_answer_to_an_address_a_handle_holds_goes_as_that_handle_stores_it_with_its_name(desk: Any) -> None:
    """The header's spelling and name only fill a handle that has none: compose first stored the address, inbound
    mail and a named third spelling landed on it, and an answer to a fourth spelling is addressed as stored."""

    first = Message.objects.compose(channel=desk, to=["Client@Example.test"], text="Hello.", actor=desk.owner)
    relayed = _receive(desk, "relayed-held", sender="client@example.test", reply_to="Relay <CLIENT@EXAMPLE.TEST>")
    with system_context(reason="tests.messaging.compose.reply_to.held"):
        (held,) = Recipient._base_manager.filter(message=first).values_list("handle_id", flat=True)
        assert Handle.objects.upsert(platform="email", value="CLIENT@example.TEST", display_name="Third").pk == held
    assert relayed.sender_id == held
    reply = Message.objects.compose(reply_to=relayed, text="Thanks.", actor=desk.owner)
    with system_context(reason="tests.messaging.compose.reply_to.held"):
        assert list(Recipient._base_manager.filter(message=reply).values_list("handle_id", flat=True)) == [held]
    assert _wire(desk, reply)["To"] == "Third <Client@Example.test>"


@pytest.mark.parametrize("local", ["a\x1bb", "a\u202eb", "a\u2028b", "a\u200bb", "a\x85b"])
def test_an_answer_to_a_sender_whose_address_is_not_one_is_refused_unwritten(desk: Any, local: str) -> None:
    """The sender an answer falls back to is checked as a Reply-To is, so no unprintable address reaches the wire."""

    reply_to = _receive(desk, f"sender-{ord(local[1])}", sender=f"{local}@example.test")
    assert reply_to.reply_error(actor=desk.owner).error_dict["reply_to"][0].code == "reply_unaddressed"
    with _refused(key="reply_to", code="reply_unaddressed"):
        Message.objects.compose(reply_to=reply_to, text="Thanks.", actor=desk.owner)


def test_an_answer_to_a_reply_to_over_the_recipient_bound_is_refused_and_one_at_it_is_written(desk: Any) -> None:
    """The bound on to, cc and bcc holds for the addresses an answer takes from its parent's Reply-To."""

    owner = desk.owner
    over = _receive(desk, "reply-to-over", reply_to=", ".join(_addresses("reply", 51)))
    assert over.reply_error(actor=owner).error_dict["reply_to"][0].code == "too_many"
    with _refused(key="reply_to", code="too_many"):
        Message.objects.compose(reply_to=over, text="Thanks.", actor=owner)
    at = _receive(desk, "reply-to-at", reply_to=", ".join(_addresses("reply", 50)))
    assert at.reply_error(actor=owner) is None
    answer = Message.objects.compose(reply_to=at, text="Thanks.", actor=owner)
    with system_context(reason="tests.messaging.compose.reply_to_bound"):
        assert Recipient._base_manager.filter(message=answer).count() == 50


def test_an_answer_to_a_message_with_a_channel_and_no_thread_is_refused_unwritten(desk: Any) -> None:
    """``Message.thread`` is nullable and nothing ties it to the channel, so the envelope refuses such a parent."""

    with system_context(reason="tests.messaging.compose.threadless"):
        reply_to = Message._base_manager.create(channel=desk, platform="email", message_type="email")
    assert reply_to.reply_error(actor=desk.owner).error_dict["reply_to"][0].code == "reply_incomplete"
    with _refused(key="reply_to", code="reply_incomplete"):
        Message.objects.compose(reply_to=reply_to, text="Thanks.", actor=desk.owner)


@given(st.text())
def test_a_plain_body_previews_as_its_first_280_characters(text: str) -> None:
    """The chatter writers' previews did not change when they moved to the one preview rule."""

    assert _preview(ParsedPart(text=text)) == text[:280]


def test_a_recipient_row_is_inserted_on_its_messages_thread(db: None) -> None:
    """The binding is checked against the locked persisted message, including when a cached parent is supplied."""

    del db
    loaded = f'"{Message._meta.db_table}"."thread_id"'
    with system_context(reason="fixtures.load"):
        thread, other = Thread._base_manager.create(), Thread._base_manager.create()
        message = Message._base_manager.create(thread=thread)
        handle = Handle._base_manager.create(platform="email", value="row@example.test")
        elsewhere = Handle._base_manager.create(platform="email", value="elsewhere@example.test")
        with CaptureQueriesContext(connection) as given:
            row = Recipient._base_manager.create(message=message, handle=handle, role="to")
        with CaptureQueriesContext(connection) as by_id:
            Recipient._base_manager.create(message_id=message.pk, handle=handle, role="cc")
        assert row.thread_id == thread.pk
        # Cached and bare-id parents both use the authoritative binding reads.
        assert len([query for query in given if loaded in query["sql"]]) == 3
        assert len([query for query in by_id if loaded in query["sql"]]) == 3
        same = Recipient._base_manager.create(message=message, thread=thread, handle=handle, role="bcc")
        assert same.thread_id == thread.pk
        with pytest.raises(ValidationError, match="A recipient belongs to its message's thread"), transaction.atomic():
            Recipient._base_manager.create(message=message, thread=other, handle=elsewhere, role="to")
    assert Recipient._base_manager.filter(message=message).count() == 3


def test_ingest_writes_each_recipient_on_its_messages_thread(db: None) -> None:
    """The ingest writer passes its message; every row it writes is on that message's thread."""

    del db
    channel: Any = make_integration("recipient-ingest", model=Channel, backend_class="manual")
    with system_context(reason="tests.messaging.recipient.ingest"):
        Message.objects.ingest(
            [
                ParsedMessage(
                    external_id=f"<ingest-{index}@example.test>",
                    platform="email",
                    subject="Shared subject",
                    sender=ParsedHandle(platform="email", value="from@example.test"),
                    recipients=(
                        ParsedRecipient(handle=ParsedHandle(platform="email", value="to@example.test")),
                        ParsedRecipient(handle=ParsedHandle(platform="email", value="to@example.test")),
                        ParsedRecipient(handle=ParsedHandle(platform="email", value="cc@example.test"), role="cc"),
                    ),
                    body=ParsedPart(text=f"Body {index}"),
                )
                for index in range(2)
            ],
            channel=channel,
        )
    assert Recipient._base_manager.count() == 4
    _assert_recipients_on_their_messages_threads()


STATEMENTS = {1: 124, 20: 504}
"""Statements one compose to 1 and to 20 known recipients executes: the measured count is the ceiling."""


def test_a_compose_executes_a_bounded_number_of_statements_per_known_recipient(desk: Any) -> None:
    """Known recipients resolve in one read; what each further one costs is its recipient row's own insert.

    That insert runs the REBAC relation checks for its thread and message and the
    timeline's invalidation plus canonical parent locks (twenty statements); a new address adds the
    handle owner's create.
    """

    known = [f"known-{index}@example.test" for index in range(20)]
    for size in STATEMENTS:
        Message.objects.compose(channel=desk, to=known[:size], text="Hi.", actor=desk.owner)
    counts = {}
    for size in STATEMENTS:
        with CaptureQueriesContext(connection) as queries:
            Message.objects.compose(channel=desk, to=known[:size], text="Hi.", actor=desk.owner)
        counts[size] = len(queries)
    assert all(counts[size] <= ceiling for size, ceiling in STATEMENTS.items()), counts


def test_a_compose_to_another_letter_case_of_a_contacts_address_lands_on_its_handle_and_is_mailed_as_typed(
    desk: Any,
) -> None:
    """One address is one handle, which keeps the contact's spelling; the recipient row records the spelling
    typed, which the wire carries."""

    with system_context(reason="tests.messaging.compose.spelling"):
        contact = Handle.objects.upsert(platform="email", value="Client@Example.test")
    message = Message.objects.compose(channel=desk, to=["client@example.test"], text="Hi.", actor=desk.owner)
    with system_context(reason="tests.messaging.compose.spelling"):
        assert list(Recipient._base_manager.filter(message=message).values_list("handle_id", "address")) == [
            (contact.pk, "client@example.test"),
        ]
        assert Handle._base_manager.filter(platform="email").count() == 2  # The client and the desk.
        assert Handle._base_manager.get(pk=contact.pk).value == "Client@Example.test"
    assert _wire(desk, message)["To"] == "client@example.test"


def test_a_new_recipient_is_stored_as_typed_and_every_other_spelling_lands_on_it_and_is_mailed_as_typed(
    desk: Any,
) -> None:
    """A handle compose creates first keeps the typed spelling; a contact typed later in another letter case, and
    a later compose, land on it, and the later compose is mailed at the spelling it was given."""

    message = Message.objects.compose(channel=desk, to=["Ada@Example.com"], text="Hi.", actor=desk.owner)
    with system_context(reason="tests.messaging.compose.spelling"):
        (written,) = Recipient._base_manager.filter(message=message).values_list("handle_id", flat=True)
        contact = Handle.objects.upsert(platform="email", value="ada@example.com")
    later = Message.objects.compose(channel=desk, to=["ADA@example.COM"], text="Again.", actor=desk.owner)
    with system_context(reason="tests.messaging.compose.spelling"):
        assert list(Recipient._base_manager.filter(message=later).values_list("handle_id", "address")) == [
            (written, "ADA@example.COM"),
        ]
    assert (contact.pk, contact.value) == (written, "Ada@Example.com")
    assert (_wire(desk, message)["To"], _wire(desk, later)["To"]) == ("Ada@Example.com", "ADA@example.COM")


def test_one_new_address_typed_twice_in_one_compose_is_stored_and_sent_once_as_first_typed(desk: Any) -> None:
    """Compose takes its handles by spelling key, which keeps the typed order among spellings of one address."""

    message = Message.objects.compose(
        channel=desk, to=["ada@twice.example", "Ada@TWICE.example"], text="Hi.", actor=desk.owner,
    )
    with system_context(reason="tests.messaging.compose.twice"):
        handles = set(Recipient._base_manager.filter(message=message).values_list("handle__value", flat=True))
    assert handles == {"ada@twice.example"}
    assert _wire(desk, message)["To"] == "ada@twice.example"


def test_a_channels_sender_is_landed_as_configured(db: None, settings: Any) -> None:
    """The desk's configured address is its sender handle's spelling, written on the wire as configured."""

    del db
    settings.MAILERS = MAILERS
    channel = make_integration("compose-sender-case", model=Channel, backend_class="email",
                               config={"from_email": "Desk <Desk@Example.TEST>"})
    message = Message.objects.compose(channel=channel, to=["client@example.test"], text="Hi.", actor=channel.owner)
    with system_context(reason="tests.messaging.compose.sender"):
        assert Message._base_manager.get(pk=message.pk).sender.value == "Desk@Example.TEST"
    assert _wire(channel, message)["From"] == "Desk <Desk@Example.TEST>"


def test_a_channels_sender_is_written_as_configured_over_an_earlier_spelling_of_its_handle(
    db: None, settings: Any,
) -> None:
    """The desk's configured address already has a handle in another spelling: the handle keeps its spelling, and
    From is written as the channel configures it."""

    del db
    settings.MAILERS = MAILERS
    with system_context(reason="tests.messaging.compose.sender"):
        Handle.objects.upsert(platform="email", value="desk@example.test")
    channel = make_integration("compose-sender-spelling", model=Channel, backend_class="email",
                               config={"from_email": "Desk <Desk@Example.TEST>"})
    message = Message.objects.compose(channel=channel, to=["client@example.test"], text="Hi.", actor=channel.owner)
    with system_context(reason="tests.messaging.compose.sender"):
        assert Message._base_manager.get(pk=message.pk).sender.value == "desk@example.test"
    assert _wire(channel, message)["From"] == "Desk <Desk@Example.TEST>"


def _recorded_addresses(message: Any) -> list[str]:
    with system_context(reason="tests.messaging.compose.address"):
        return list(Recipient._base_manager.filter(message=message).order_by("pk").values_list("address", flat=True))


def test_a_named_recipient_records_the_address_alone_as_compose_cleaned_it(desk: Any) -> None:
    """The row records the bare address typed, never the name beside it, which the handle keeps."""

    message = Message.objects.compose(channel=desk, to=["Client Name <Client@Example.test>"], text="Hi.",
                                      actor=desk.owner)
    assert _recorded_addresses(message) == ["Client@Example.test"]
    assert _wire(desk, message)["To"] == "Client Name <Client@Example.test>"


def test_rows_written_from_a_handle_record_no_address(desk: Any) -> None:
    """Ingest and a reply write their rows from handles, so they record nothing: a reply is answered as the handle
    stores it, whether it answers the sender or a Reply-To."""

    raw = (
        "From: Requester <requester@example.test>\r\nTo: Desk <Desk@Example.test>\r\n"
        "Message-ID: <rows-from-handles@example.test>\r\nSubject: Hello\r\n\r\nbody\r\n"
    ).encode()
    with system_context(reason="tests.messaging.compose.address"):
        (ingested,) = Message.objects.ingest([parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)],
                                            channel=desk)
    answered = Message.objects.compose(reply_to=ingested, text="Answer.", actor=desk.owner)
    redirected = Message.objects.compose(
        reply_to=_receive(desk, "rows-reply-to", reply_to="Answers <answers@example.test>"),
        text="Answer.",
        actor=desk.owner,
    )
    assert [_recorded_addresses(message) for message in (ingested, answered, redirected)] == [[""], [""], [""]]


@pytest.mark.parametrize("role", ["to", "cc", "bcc"])
def test_a_reply_is_handed_no_address_of_its_own(desk: Any, role: str) -> None:
    """An answer goes to the message it answers: To, Cc and Bcc on a reply are refused before anything is written, so
    every recipient of a reply is inherited from its parent and records no address."""

    request = _receive(desk, f"reply-handed-{role}")
    with _refused(key=role, code="reply_addressed"):
        Message.objects.compose(reply_to=request, text="Answer.", actor=desk.owner, **{role: ["Other@Example.test"]})


def _rows_of(message: Any) -> dict[str, str]:
    with system_context(reason="fixtures.load"):
        return dict(Recipient._base_manager.filter(message=message).values_list("handle__value", "address"))


def test_a_writers_call_records_only_the_addresses_its_caller_handed(desk: Any) -> None:
    """Given is a fact of each addressee: in one call, an inherited address records nothing and a handed one is
    recorded as handed."""

    message = Message.objects.compose(channel=desk, to=["first@example.test"], text="Hi.", actor=desk.owner)
    with system_context(reason="fixtures.load"):
        Handle.objects.upsert(platform="email", value="Inherited@Example.test")
        Handle.objects.upsert(platform="email", value="Handed@Example.test")
        rows = Message.objects._land_addressees(
            [_Addressee("cc", "inherited@example.test"), _Addressee("cc", "handed@example.test", given=True)],
            actor=desk.owner, created_by_id=None,
        )
        Message.objects._write_recipients(message, rows, created_by_id=None)
    assert _rows_of(message) == {
        "first@example.test": "first@example.test", "Inherited@Example.test": "", "Handed@Example.test":
        "handed@example.test",
    }
    assert _wire(desk, message)["Cc"] == "Inherited@Example.test, handed@example.test"


@pytest.mark.parametrize("order", ["inherited-first", "handed-first"])
def test_an_address_handed_and_inherited_in_one_role_is_one_row_recording_the_handed_spelling(
    desk: Any, order: str,
) -> None:
    """The unique row of a handle in a role records the spelling the caller handed, whichever came first."""

    message = Message.objects.compose(channel=desk, to=["first@example.test"], text="Hi.", actor=desk.owner)
    inherited, handed = _Addressee("cc", "Client@Example.test"), _Addressee("cc", "client@example.test", given=True)
    with system_context(reason="fixtures.load"):
        Handle.objects.upsert(platform="email", value="Client@Example.test")
        rows = Message.objects._land_addressees(
            [inherited, handed] if order == "inherited-first" else [handed, inherited], actor=desk.owner,
            created_by_id=None,
        )
        Message.objects._write_recipients(message, rows, created_by_id=None)
    assert _rows_of(message) == {
        "first@example.test": "first@example.test", "Client@Example.test": "client@example.test",
    }
    assert _wire(desk, message)["Cc"] == "client@example.test"


def _rows_and_addresses(message: Any) -> list[tuple[Any, str]]:
    with system_context(reason="tests.messaging.compose.merge"):
        return list(Recipient._base_manager.filter(message=message).values_list("handle_id", "address"))


@pytest.mark.parametrize(
    ("merged_address", "kept_address", "merge"),
    [("client@example.test", "mine@example.net", "contact-manager"),
     ("client.example@gmail.com", "clientexample@gmail.com", "fold")],
    ids=["two-addresses-merged", "an-alias-folded"],
)
def test_a_persons_mail_to_a_merged_handles_address_follows_the_merge_to_the_kept_handle(
    desk: Any, merged_address: str, kept_address: str, merge: str,
) -> None:
    """A merge redirects the mail a person addresses: the row is the kept handle's and records nothing, so the mail
    goes to the kept handle's address. Another spelling of the kept handle's own address is still mailed as typed."""

    with system_context(reason="tests.messaging.compose.merge"):
        merged = Handle.objects.upsert(platform="email", value=merged_address)
        kept = Handle.objects.upsert(platform="email", value=kept_address)
    if merge == "fold":
        with system_context(reason="tests.messaging.compose.merge"):
            Handle._base_manager.get(pk=kept.pk).fold([Handle._base_manager.get(pk=merged.pk)])
    else:
        _merge_as_contact_manager(kept, merged)
    followed = Message.objects.compose(channel=desk, to=[merged_address], text="Hi.", actor=desk.owner, queued=True)
    typed = Message.objects.compose(channel=desk, to=[kept_address.upper()], text="Hi.", actor=desk.owner,
                                    queued=True)
    with system_context(reason="tests.messaging.compose.merge"):
        assert Handle._base_manager.get(pk=merged.pk).merged_into_id == kept.pk
    assert _rows_and_addresses(followed) == [(kept.pk, "")]
    assert _delivered(followed)["To"] == kept_address
    assert _rows_and_addresses(typed) == [(kept.pk, kept_address.upper())]
    assert _delivered(typed)["To"] == kept_address.upper()


@pytest.mark.parametrize(
    ("typed", "recorded"),
    [(("account@example.test", "kept@example.net"), "kept@example.net"),
     (("account@example.test", "other@example.org"), "")],
    ids=["a-merged-address-and-the-kept-one", "two-merged-addresses"],
)
def test_a_persons_mail_to_two_addresses_merged_into_one_handle_is_one_row_and_one_mail_to_the_kept_address(
    desk: Any, typed: tuple[str, str], recorded: str,
) -> None:
    """A merge redirects the mail a person addresses: an address merged into the kept handle records nothing, so two
    typed addresses on one handle are one row, recording the kept handle's own address when it was typed, and one
    mail to the kept address."""

    with system_context(reason="tests.messaging.compose.merge"):
        kept = Handle.objects.upsert(platform="email", value="kept@example.net")
        merged = [Handle.objects.upsert(platform="email", value=value) for value in typed if value != kept.value]
    for handle in merged:
        _merge_as_contact_manager(kept, handle)
    message = Message.objects.compose(channel=desk, to=list(typed), text="Hi.", actor=desk.owner, queued=True)
    assert _rows_and_addresses(message) == [(kept.pk, recorded)]
    assert _delivered(message)["To"] == "kept@example.net"


def test_a_persons_compose_to_a_merged_handles_address_reads_only_its_redirect_more(desk: Any) -> None:
    """A person's compose to a merged handle's address records nothing, so its row's check reads nothing: what it
    costs beyond one to the kept handle's own is the redirect's own two reads, as before the address was recorded."""

    with system_context(reason="tests.messaging.compose.merge"):
        merged, kept = (
            Handle.objects.upsert(platform="email", value=value)
            for value in ("client@example.test", "mine@example.net")
        )
        Handle._base_manager.get(pk=kept.pk).fold([Handle._base_manager.get(pk=merged.pk)])
    counts: dict[str, int] = {}
    for _round in range(3):
        for address in ("mine@example.net", "client@example.test"):
            with CaptureQueriesContext(connection) as queries:
                Message.objects.compose(channel=desk, to=[address], text="Hi.", actor=desk.owner)
            counts[address] = min(counts.get(address, len(queries)), len(queries))
    assert counts["client@example.test"] - counts["mine@example.net"] == 2, counts


@pytest.mark.django_db(transaction=True)
def test_a_persons_message_written_while_two_addresses_were_merged_still_goes_to_the_kept_handle_after_the_revert(
    desk: Any, caplog: Any,
) -> None:
    """The person's mail followed the merge when it was written, to the kept handle, which its row names and records
    no address for; reverting the merge leaves that message as it was written, with no warning."""

    with system_context(reason="tests.messaging.compose.merge"):
        merged = Handle.objects.upsert(platform="email", value="client@example.test")
        kept = Handle.objects.upsert(platform="email", value="mine@example.net")
    _merge_as_contact_manager(kept, merged)
    message = Message.objects.compose(channel=desk, to=["client@example.test"], text="Hi.", actor=desk.owner,
                                      queued=True)
    assert _rows_and_addresses(message) == [(kept.pk, "")]
    reverter = create_platform_admin("compose-merge-reverter")
    with system_context(reason="tests.messaging.compose.merge"):
        boundary = Handle.history.filter(id=merged.pk).order_by("-history_id").first().changeset
    with actor_context(reverter):
        boundary.with_actor(reverter).revert()
    with system_context(reason="tests.messaging.compose.merge"):
        assert Handle._base_manager.get(pk=merged.pk).merged_into_id is None
    caplog.set_level(logging.WARNING, logger="angee.messaging.models")
    assert _delivered(message)["To"] == "mine@example.net"
    assert [record.getMessage() for record in caplog.records if record.name == "angee.messaging.models"] == []


def test_a_message_whose_channel_is_gone_is_refused_by_the_reader_for_an_address_its_handle_does_not_name(
    desk: Any,
) -> None:
    """The reader cannot tell a message whose channel was deleted from system mail, so it fails closed for a row its
    handle does not name; a row it names is read as before, without asking. Such a message was never deliverable:
    the worker's claim settles it failed for want of a channel before the reader is reached, as it did."""

    with system_context(reason="fixtures.load"):
        message = Message.objects.create(
            thread=Thread.objects.create(owner=desk.owner), direction="outbound", status="queued",
            platform="email", external_id="no-channel@example.test",
        )
        handle = Handle.objects.upsert(platform="email", value="Client@Example.test")
        row = Recipient.objects.create(message=message, handle=handle, role="to", address="Client@Example.test")
        assert row.envelope_address == "Client@Example.test"
        Recipient._base_manager.filter(pk=row.pk).update(address="intruder@elsewhere.test")
        (row,) = Recipient._base_manager.select_related("handle", "message").filter(message=message)
        with pytest.raises(IntegrationError, match="no longer names the address it was written for"):
            row.envelope_address
    sent = len(mail.outbox)
    outcome = deliver_message(message._meta.label_lower, message.pk, message.external_id)
    assert not outcome.get("delivered") and len(mail.outbox) == sent
    with system_context(reason="fixtures.load"):
        stored = Message._base_manager.get(pk=message.pk)
    assert (stored.status, stored.local_fact("delivery_error")) == ("failed", "Integration configuration is invalid.")


NON_ASCII_SPACES = tuple(chr(point) for point in range(0x80, 0x110000) if chr(point).isspace())
PADDED_DOMAINS = tuple(
    pytest.param(domain, id=f"U+{ord(space):04X}-{end}")
    for space in NON_ASCII_SPACES
    for end, domain in (("leading", f"{space}example.test"), ("trailing", f"example.test{space}"))
)


def test_the_transport_carries_an_internationalised_domain_and_the_default_senders_host() -> None:
    """Its IDNA form is a host name, and ``localhost`` is one Django's validator admits."""

    require_carried("kate@m\u00fcnchen.example", key="to")
    require_carried("webmaster@localhost", key="to")
    with pytest.raises(ValidationError):
        require_carried("kate@example.test\u2003", key="to")


def _not_sent_for_its_domain(message: Any) -> None:
    sent = len(mail.outbox)
    assert not deliver_message(message._meta.label_lower, message.pk, message.external_id)["delivered"]
    assert len(mail.outbox) == sent
    with system_context(reason="fixtures.load"):
        stored = Message._base_manager.get(pk=message.pk)
    assert stored.status == "failed"
    assert stored.local_fact("delivery_error").endswith(
        ": its domain is not a host name. Send to another address of this contact.",
    )


def _domain(length: int) -> str:
    """A host name of exactly ``length`` characters: labels of at most 63, the last ``test``."""

    labels, left = [], length - len(".test")
    while left > 0:
        size = min(63, left if left <= 63 else left - 2)
        labels.append("a" * size)
        left -= size + 1
    domain = ".".join(labels) + ".test"
    assert len(domain) == length, (len(domain), length)
    return domain


PADDED_ENTRIES = (
    *PADDED_DOMAINS,
    *(pytest.param(f"{space}kate@example.test", id=f"U+{ord(space):04X}-local") for space in NON_ASCII_SPACES),
)


@pytest.mark.parametrize("domain", PADDED_DOMAINS)
def test_a_persons_mail_to_a_domain_padded_with_a_non_ascii_space_never_puts_it_on_the_wire(
    desk: Any, domain: str,
) -> None:
    """Every non-ASCII space at either end of a domain: the compose is refused before anything is written (the entry
    is no address as written, ``invalid``, or its domain no host name the transport can write, ``cannot_carry``),
    never trimmed onto the address it pads. No codec error escapes."""

    entry, rows = f"kate@{domain}", _rows()
    with pytest.raises(ValidationError) as refused:
        Message.objects.compose(channel=desk, to=[entry], text="Hi.", actor=desk.owner, queued=True)
    assert [error.code for error in refused.value.error_dict["to"]] in (["invalid"], ["cannot_carry"])
    assert _rows() == rows


@pytest.mark.parametrize("entry", PADDED_ENTRIES)
def test_a_typed_recipient_a_non_ascii_space_pads_is_refused_as_typed_and_ascii_whitespace_still_trims(
    desk: Any, entry: str,
) -> None:
    """The recipient rule trims ASCII whitespace only (``ADDRESS_WHITESPACE``): an entry another space pads is no
    address as written, refused ``invalid`` naming the entry as typed."""

    with pytest.raises(ValidationError) as refused:
        Message.objects.clean_recipient(entry)
    assert [error.code for error in refused.value.error_dict["to"]] == ["invalid"]
    assert refused.value.message_dict == {"to": [f"{entry} is not one email address."]}
    assert Message.objects.clean_recipient(" \tKate@Example.test \n") == ("", "Kate@Example.test")


@pytest.mark.parametrize(("length", "carried"), [(253, True), (254, False)], ids=["253", "254"])
def test_a_persons_mail_to_a_domain_longer_than_a_domain_name_may_be_is_refused_before_anything_is_written(
    desk: Any, length: int, carried: bool,
) -> None:
    """``Handle.DOMAIN_NAME_LIMIT``: a domain of 253 characters is carried and sent, one of 254 refused."""

    entry, rows = f"k@{_domain(length)}", _rows()
    if not carried:
        with pytest.raises(ValidationError) as refused:
            Message.objects.compose(channel=desk, to=[entry], text="Hi.", actor=desk.owner, queued=True)
        assert [error.code for error in refused.value.error_dict["to"]] == ["cannot_carry"]
        assert _rows() == rows
        return
    message = Message.objects.compose(channel=desk, to=[entry], text="Hi.", actor=desk.owner, queued=True)
    assert _delivered(message)["To"] == entry


@pytest.mark.parametrize("domain", PADDED_DOMAINS)
def test_a_row_written_before_the_rule_to_a_padded_domain_is_refused_at_delivery(desk: Any, domain: str) -> None:
    """A handle already holding a domain padded with a non-ASCII space (a handle of its own, written before the rule
    or by a sync): the backend trims a stored value of ASCII whitespace only, so the space stays and the delivery is
    refused with the carry rule's reason, at either end of the domain. Never the plain address's mailbox, never the
    codec's error, never a space on the wire."""

    value = f"kate@{domain}"
    with system_context(reason="fixtures.load"):
        try:
            padded = Handle.objects.upsert(platform="email", value=value)
        except ValidationError:
            pytest.skip("The handle owner refuses this value.")
    assert padded.value == value
    message = Message.objects.compose(channel=desk, to=["other@example.test"], text="Hi.", actor=desk.owner,
                                      queued=True)
    with system_context(reason="fixtures.load"):
        Recipient._base_manager.filter(message=message).update(handle=padded, address="")
    _not_sent_for_its_domain(message)


def test_a_row_naming_its_padded_handle_by_its_own_value_names_it_and_ascii_padding_never_does(desk: Any) -> None:
    """A recorded address is its handle's as written: a non-ASCII space is part of the address, ASCII whitespace
    around it is not, and the plain handle is never named by a padded spelling."""

    with system_context(reason="tests.messaging.compose.padded_row"):
        padded = Handle.objects.upsert(platform="email", value="kate@example.test\u3000")
        plain = Handle.objects.upsert(platform="email", value="kate@example.test")
    assert padded.pk != plain.pk
    assert Recipient(address="kate@example.test\u3000", handle=padded)._names_its_handle()
    assert not Recipient(address=" kate@example.test\u3000", handle=padded)._names_its_handle()
    assert not Recipient(address="kate@example.test\u3000", handle=plain)._names_its_handle()


def _received_by_imap(channel: Any, key: str, reply_to: str) -> Any:
    """Land one raw message through the IMAP parser and messaging's ingest: the adapter's envelope is kept, so the
    Reply-To is read as received, not as the trimmed header part."""

    raw = (
        f"From: Relay <noreply@forms.example.test>\r\nTo: desk@example.test\r\nReply-To: {reply_to}\r\n"
        f"Subject: Access request\r\nMessage-ID: <{key}@example.test>\r\n"
        "Date: Wed, 25 Nov 2026 10:00:00 +0000\r\n\r\nPlease add me.\r\n"
    ).encode()
    parsed = parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)
    with system_context(reason="tests.messaging.compose.imap_reply_to"):
        (message,) = Message.objects.ingest([parsed], channel=channel)
    return Message._base_manager.get(pk=message.pk)


@pytest.mark.parametrize("reply_to", [
    "\u00a0ada@example.test", "ada@example.test\u00a0", "\u0085ada@example.test", "\u00a0", "\u3000", "\u00a0\u00a0",
])
def test_a_lone_reply_to_a_non_ascii_space_pads_into_no_address_is_answered_at_no_one(desk: Any, reply_to: str) -> None:
    """Read as received from the IMAP envelope, the padded entry, or a Reply-To that is only a non-ASCII space, is no
    address: the message still carries a Reply-To, which names none, so the answer is refused (``reply_to_invalid``),
    never sent to the trimmed address nor to the relay that sent it."""

    relayed = _received_by_imap(desk, f"padded-{len(reply_to)}-{ord(reply_to[0])}-{ord(reply_to[-1])}", reply_to)
    assert relayed.reply_addresses(actor=desk.owner) == {}
    with pytest.raises(ValidationError) as named_none:
        relayed.reply_addressees(actor=desk.owner)
    assert [error.code for error in named_none.value.error_dict["reply_to"]] == ["reply_to_invalid"]
    with _refused(key="reply_to", code="reply_to_invalid"):
        Message.objects.compose(reply_to=relayed, text="Thanks.", actor=desk.owner)


@pytest.mark.parametrize(("reply_to", "carried"), [
    ("", False), (" \t", False), ("(nobody)", False), ("Nobody:;", True),
])
def test_an_empty_or_blank_reply_to_is_none_and_one_with_any_text_is_carried(
    desk: Any, reply_to: str, carried: bool,
) -> None:
    """Read from the IMAP envelope: a Reply-To with nothing but ASCII whitespace is no Reply-To, so the answer goes to
    the sender (the mail parser renders a lone comment as an empty header); one with any text, an empty group here, is
    carried and names no address (``reply_to_invalid``)."""

    relayed = _received_by_imap(desk, f"blank-{len(reply_to)}-{carried}", reply_to)
    if carried:
        with _refused(key="reply_to", code="reply_to_invalid"):
            Message.objects.compose(reply_to=relayed, text="Thanks.", actor=desk.owner)
        return
    assert relayed.reply_addressees(actor=desk.owner).handle == relayed.sender
    answer = Message.objects.compose(reply_to=relayed, text="Thanks.", actor=desk.owner, queued=True)
    assert [address.addr_spec for address in _delivered(answer)["To"].addresses] == ["noreply@forms.example.test"]


def test_a_lone_reply_to_padded_into_an_address_of_its_own_is_answered_there_and_its_delivery_fails(desk: Any) -> None:
    """A space the domain rule reads as a letter (U+3000) makes the padded entry an address of its own: the answer
    goes to it as written, a handle of its own, and the delivery fails with the carry reason, never the plain
    address's mailbox."""

    relayed = _received_by_imap(desk, "padded-domain", "ada@example.test\u3000")
    assert relayed.reply_addresses(actor=desk.owner) == {"ada@example.test\u3000": ""}
    answer = Message.objects.compose(reply_to=relayed, text="Thanks.", actor=desk.owner, queued=True)
    with system_context(reason="tests.messaging.compose.imap_reply_to"):
        assert list(Recipient._base_manager.filter(message=answer).values_list("handle__value", flat=True)) == [
            "ada@example.test\u3000"
        ]
    _not_sent_for_its_domain(answer)


@pytest.mark.parametrize("reply_to", [" \tAda <ada@example.test> (the applicant) ", "\r\n ada@example.test (Ada)"])
def test_a_lone_reply_to_with_folding_white_space_or_a_comment_is_still_answered_at_its_address(
    desk: Any, reply_to: str,
) -> None:
    """RFC 5322's folding white space and comments are syntax the mail parser removes, never part of the address."""

    relayed = _received_by_imap(desk, f"folded-{len(reply_to)}", reply_to)
    assert list(relayed.reply_addresses(actor=desk.owner)) == ["ada@example.test"]
    answer = Message.objects.compose(reply_to=relayed, text="Thanks.", actor=desk.owner, queued=True)
    assert [address.addr_spec for address in _delivered(answer)["To"].addresses] == ["ada@example.test"]


def test_a_persons_recipient_written_past_its_validation_is_mailed_at_its_handle_with_a_warning(
    desk: Any, caplog: Any,
) -> None:
    """A person's row follows its handle: an unrelated address put on it by a queryset update is not mailed, the
    handle's own address is, and the warning names the row, not either address."""

    message = Message.objects.compose(channel=desk, to=["Client@Example.test"], text="Hi.", actor=desk.owner,
                                      queued=True)
    with system_context(reason="fixtures.load"):
        (row,) = Recipient._base_manager.filter(message=message)
        Recipient._base_manager.filter(pk=row.pk).update(address="intruder@elsewhere.test")
    caplog.set_level(logging.WARNING, logger="angee.messaging.models")
    assert _delivered(message)["To"] == "Client@Example.test"
    assert [record.getMessage() for record in caplog.records if record.name == "angee.messaging.models"] == [
        f"Recipient {row.pk} holds an address its handle does not name; it is mailed at the handle's own.",
    ]


@pytest.mark.parametrize(
    ("given", "existing"),
    [("\u212aate@example.test", "kate@example.test"), ("M\u00dcLLER@example.test", "m\u00fcller@example.test")],
    ids=["the-kelvin-sign-its-own-handle", "a-spelling-of-a-handle-it-cannot-carry"],
)
@pytest.mark.parametrize("queued", [True, False], ids=["queued", "a-draft"])
def test_an_address_the_transport_cannot_carry_as_given_is_refused_before_anything_is_written(
    desk: Any, given: str, existing: str, queued: bool,
) -> None:
    """A spelling of an ASCII mailbox is ASCII (``normalize_local_part`` keeps a character whose lower case
    would be ASCII), so only a name part outside ASCII is one no transport here carries. A compose to one, queued or
    held as a draft, is refused under its role as typed before anything is written, whether it would have been a
    handle of its own (the Kelvin sign) or landed on another's (``MÜLLER@`` on ``müller@``'s): no message, no
    recipient row, and no handle."""

    with system_context(reason="fixtures.load"):
        handle = Handle.objects.upsert(platform="email", value=existing)
        handles, rows = Handle._base_manager.count(), _rows()
    assert (Handle.spelling_key_of("email", given) == handle.spelling_key) is (given[0] != "\u212a")
    with _refused(key="to", code="cannot_carry") as refused:
        Message.objects.compose(channel=desk, to=[given], text="Hi.", actor=desk.owner, queued=queued)
    assert refused.value.message_dict == {
        "to": [f"This mail transport cannot carry {given}: its part before the @ is outside ASCII."],
    }
    with system_context(reason="fixtures.load"):
        assert (Handle._base_manager.count(), _rows()) == (handles, rows)


@pytest.mark.parametrize("erasure", ["the-handle-deleted", "the-channel-purged"])
def test_a_recipients_address_leaves_with_its_handle_and_with_its_channels_purge(desk: Any, erasure: str) -> None:
    """The address a row records is a second copy of the handle's address: it goes wherever the row goes."""

    with system_context(reason="tests.messaging.compose.erasure"):
        contact = Handle.objects.upsert(platform="email", value="Client@Example.test")
    message = Message.objects.compose(channel=desk, to=["client@example.test"], text="Hi.", actor=desk.owner)
    assert _recorded_addresses(message) == ["client@example.test"]
    if erasure == "the-handle-deleted":
        with system_context(reason="tests.messaging.compose.erasure"):
            Handle._base_manager.filter(pk=contact.pk).delete()
    else:
        with actor_context(desk.owner):
            Channel.objects.purge(desk)
    with system_context(reason="tests.messaging.compose.erasure"):
        assert not Recipient._base_manager.filter(address__iexact="client@example.test").exists()


def test_a_providers_alias_is_a_handle_of_its_own_and_is_sent_as_typed(desk: Any) -> None:
    """A Gmail plus-tag is the same person's address, not the same address: its own handle, its tag kept."""

    with system_context(reason="tests.messaging.compose.alias"):
        mailbox = Handle.objects.upsert(platform="email", value="ab@gmail.com")
    message = Message.objects.compose(channel=desk, to=["a.b+promo@gmail.com"], text="Hi.", actor=desk.owner)
    with system_context(reason="tests.messaging.compose.alias"):
        (handle_id,) = Recipient._base_manager.filter(message=message).values_list("handle_id", flat=True)
    assert handle_id != mailbox.pk
    assert _wire(desk, message)["To"] == "a.b+promo@gmail.com"


def test_inbound_mail_from_another_letter_case_of_a_contacts_address_lands_on_the_contacts_handle(desk: Any) -> None:
    raw = (
        b"From: Client <client@example.test>\r\nTo: desk@example.test\r\nMessage-ID: <spelled@example.test>\r\n"
        b"Subject: Hello\r\n\r\nbody\r\n"
    )
    with system_context(reason="tests.messaging.compose.inbound"):
        contact = Handle.objects.upsert(platform="email", value="Client@Example.test")
        (inbound,) = Message.objects.ingest([parse_message(raw, mailbox="INBOX", uid=1, uidvalidity=1)], channel=desk)
    assert inbound.sender_id == contact.pk


def test_after_the_key_repair_folds_two_spellings_a_compose_lands_on_the_older_and_is_mailed_as_typed(
    desk: Any,
) -> None:
    """Rows an earlier rule kept apart are one handle after the repair: a compose lands on the survivor, and the
    spelling it was given is on the wire."""

    with system_context(reason="tests.messaging.compose.repair"):
        older, newer = Handle._base_manager.bulk_create(
            Handle(
                platform="email", value=value, normalized_value=Handle.normalize_value("email", value),
                normalized_version=1, spelling_key="", created_by=desk.owner,
            )
            for value in ("Ada@Example.test", "ada@example.test")
        )
    assert Handle.objects.renormalize_handles().folded == 1

    message = Message.objects.compose(channel=desk, to=["ADA@example.test"], text="Hi.", actor=desk.owner)
    with system_context(reason="tests.messaging.compose.repair"):
        assert list(Recipient._base_manager.filter(message=message).values_list("handle_id", flat=True)) == [older.pk]
        assert Handle._base_manager.get(pk=newer.pk).merged_into_id == older.pk
    assert _wire(desk, message)["To"] == "ADA@example.test"
