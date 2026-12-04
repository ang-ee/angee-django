"""System mail is recorded on the system channel and sent once through the one transport mailer."""

from __future__ import annotations

import copy
import email.policy
import logging
import logging.config
import smtplib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from email import message_from_bytes
from types import SimpleNamespace
from typing import Any

import pytest
from anymail.message import AnymailMessage
from django.apps import apps
from django.core import mail
from django.core.checks import Tags, run_checks
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage, EmailMultiAlternatives, send_mail
from django.core.mail.backends.base import BaseEmailBackend
from django.core.mail.backends.locmem import EmailBackend as LocmemEmailBackend
from django.db import DatabaseError, connection, transaction
from django.db.models.signals import post_save
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.log import AdminEmailHandler, configure_logging
from kombu.exceptions import OperationalError
from rebac import PermissionDenied, actor_context, current_evaluator, is_sudo, system_context, to_subject_ref
from rebac.models import PermissionAuditEvent, active_relationship_model

from angee.base.fields.implementation import impl_choices_enum
from angee.base.models.identity import public_id_of
from angee.iam.testing import create_platform_admin
from angee.integrate.errors import IntegrationError
from angee.integrate.testing.records import make_integration
from angee.jobs.enqueue import celery_app
from angee.messaging.backends import (
    DeliveryUncertain,
    OutboundEmailChannelMissing,
    OutboundEmailNotConfigured,
    SystemChannelMissing,
)
from angee.messaging.constants import (
    DELIVER_MESSAGE_TASK,
    DELIVERY_TASK_EXPIRES,
    SYSTEM_CHANNEL_BACKEND,
    SYSTEM_MAILER_BACKEND,
)
from angee.messaging.delivery import ConfirmedDeliveryAbsent, DeliveryAdmission, DeliveryAdmissionRef, DeliveryDeferred
from angee.messaging.email import AnymailEmailChannelBackend, SystemChannelBackend, SystemMailer, require_carried
from angee.messaging.tasks import deliver_message
from angee.messaging.testing.campaign import make_user
from angee.messaging.testing.fixtures import LOCMEM as LOCMEM
from angee.messaging.testing.fixtures import SENDER as SENDER
from angee.messaging.testing.fixtures import UNNAMED as UNNAMED
from angee.messaging.testing.fixtures import FailingTransport as FailingTransport
from angee.messaging.testing.fixtures import delivery_messages as _delivery_logged
from angee.messaging.testing.fixtures import exception_chain as _chained
from angee.messaging.testing.fixtures import fail_matching_statement as _failing
from angee.messaging.testing.fixtures import install_system_channel as _install
from angee.messaging.testing.fixtures import message_insert_statement as _message_insert
from angee.messaging.testing.fixtures import reported_secret as _reported_secret
from angee.messaging.tests.test_messaging_compose import PADDED_DOMAINS, _domain
from angee.parties.testing.contacts import merge_as_contact_administrator as _merge_as_contact_administrator
from angee.provenance.context import changeset, changeset_model
from angee.provenance.evidence import EvidenceReference

Channel = apps.get_model("messaging", "Channel")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
Recipient = apps.get_model("messaging", "Recipient")
Thread = apps.get_model("messaging", "Thread")

pytestmark = pytest.mark.filterwarnings("error::django.utils.deprecation.RemovedInDjango2028Warning")

SYSTEM = {"BACKEND": SYSTEM_MAILER_BACKEND}


@pytest.fixture
def system_channel(db: None, settings: Any) -> Any:
    """The installed system channel, with a transport mailer and a valid default sender."""

    del db
    settings.MAILERS = {"transport": LOCMEM}
    settings.DEFAULT_FROM_EMAIL = SENDER
    return _install()


def test_the_installed_system_channel_is_ownerless_grant_free_connected_and_found_by_its_one_lookup(
    system_channel: Any,
) -> None:
    found = Channel.objects.system_channel()
    assert found == system_channel
    with system_context(reason="tests.messaging.system_mail.row"):
        row = Channel._base_manager.select_related("vendor").get(pk=found.pk)
    assert (row.backend_class, row.owner_id, row.lifecycle, row.vendor.slug) == (
        SYSTEM_CHANNEL_BACKEND, None, Channel.Lifecycle.CONNECTED, "email",
    )
    assert row.config in ({}, None)
    stored = active_relationship_model().objects.filter(resource_type="messaging/channel", resource_id=str(row.pk))
    assert not stored.exists()
    # A renamed channel keeps its name when the shipped rows load again.
    with system_context(reason="tests.messaging.system_mail.rename"):
        Channel._base_manager.filter(pk=row.pk).update(display_name="Platform mail")
    assert _install().pk == row.pk
    with system_context(reason="tests.messaging.system_mail.row"):
        assert Channel._base_manager.get(pk=row.pk).display_name == "Platform mail"


def test_a_missing_system_channel_is_refused_with_its_code(db: None) -> None:
    del db
    with pytest.raises(SystemChannelMissing) as missing:
        Channel.objects.system_channel()
    assert isinstance(missing.value, ValidationError)
    assert missing.value.code == "SYSTEM_CHANNEL_MISSING"
    assert [error.code for error in missing.value.error_dict["channel"]] == ["SYSTEM_CHANNEL_MISSING"]


@pytest.mark.parametrize(
    ("mailers", "sender", "configured"),
    [
        pytest.param({"transport": LOCMEM}, SENDER, True, id="transport-and-sender"),
        pytest.param({"default": LOCMEM}, SENDER, False, id="no-transport"),
        pytest.param({}, SENDER, False, id="no-mailers"),
        pytest.param({"transport": LOCMEM}, "not an address", False, id="invalid-sender"),
        pytest.param({"transport": LOCMEM}, "Angee <noreply@exa mple.test>", False, id="sender-the-handle-refuses"),
    ],
)
def test_system_mail_is_configured_exactly_when_the_system_channel_has_a_sender(
    system_channel: Any, mailers: dict[str, Any], sender: str, configured: bool,
) -> None:
    """The settings-only predicate and the connected channel's sender answer alike."""

    with override_settings(MAILERS=mailers, DEFAULT_FROM_EMAIL=sender):
        assert Channel.objects.system_mail_configured() is SystemChannelBackend.system_mail_configured() is configured
        if configured:
            sender = ("Angee", "noreply@example.test")
            assert system_channel.outbound_sender() == SystemChannelBackend.default_sender() == sender
        else:
            with pytest.raises(ValidationError) as refused:
                system_channel.outbound_sender()
            assert "channel" in refused.value.error_dict


def _rows() -> tuple[int, ...]:
    return tuple(model._base_manager.count() for model in (Message, Part, Recipient, Thread, Handle))


@contextmanager
def _refused(expected: type[Exception], *, key: str | None = None, code: str | None = None) -> Iterator[Any]:
    """Expect a refusal that wrote no row and no permission audit row."""

    rows, audits = _rows(), PermissionAuditEvent.objects.count()
    with pytest.raises(expected) as refused:
        yield refused
    assert (_rows(), PermissionAuditEvent.objects.count()) == (rows, audits)
    if key is not None:
        assert isinstance(refused.value, ValidationError)
        assert key in refused.value.error_dict, refused.value
        if code is not None:
            assert refused.value.error_dict[key][0].code == code


def test_a_blank_reason_is_refused(system_channel: Any) -> None:
    for reason in ("", "   "):
        with _refused(ValueError):
            Message.objects.compose_as_system(reason=reason, to=["reader@example.test"], text="Hello.")


@pytest.mark.parametrize(
    ("values", "key", "code"),
    [
        pytest.param({"to": ["not an address"]}, "to", "invalid", id="invalid-to"),
        pytest.param({"cc": ["a<b@example.test"]}, "cc", "invalid", id="re-read-cc"),
        pytest.param({"to": []}, "to", "required", id="no-recipient"),
        pytest.param({"text": "", "html": ""}, "text", "required", id="empty-body"),
        pytest.param({"subject": "One\nTwo"}, "subject", "invalid", id="two-line-subject"),
        pytest.param({"bcc": [f"r{index}@example.test" for index in range(51)]}, "bcc", "too_many", id="too-many"),
        pytest.param({"cc": ["jörg@example.test"]}, "cc", "cannot_carry", id="uncarriable-cc"),
    ],
)
def test_compose_refusals_come_first_and_write_nothing(
    system_channel: Any, values: dict[str, Any], key: str, code: str,
) -> None:
    arguments = {"to": ["reader@example.test"], "text": "Hello.", **values}
    with _refused(ValidationError, key=key, code=code):
        Message.objects.compose_as_system(reason="tests.system_mail", **arguments)


@pytest.mark.parametrize(
    ("mailers", "sender", "code"),
    [
        pytest.param({"default": LOCMEM}, SENDER, "OUTBOUND_EMAIL_NOT_CONFIGURED", id="no-transport"),
        pytest.param({"transport": LOCMEM}, "not an address", "invalid", id="invalid-default-sender"),
    ],
)
def test_unconfigured_system_mail_is_refused_from_settings_before_the_lookup(
    system_channel: Any, mailers: dict[str, Any], sender: str, code: str,
) -> None:
    with override_settings(MAILERS=mailers, DEFAULT_FROM_EMAIL=sender), _refused(ValidationError, key="channel",
                                                                                 code=code):
        Message.objects.compose_as_system(reason="tests.system_mail", to=["reader@example.test"], text="Hello.")


def test_an_absent_or_paused_system_channel_is_refused(db: None, settings: Any) -> None:
    del db
    settings.MAILERS = {"transport": LOCMEM}
    settings.DEFAULT_FROM_EMAIL = SENDER
    rows = _rows()
    with pytest.raises(SystemChannelMissing):
        Message.objects.compose_as_system(reason="tests.system_mail", to=["reader@example.test"], text="Hello.")
    channel = _install()
    with system_context(reason="tests.messaging.system_mail.pause"):
        channel.pause()
    rows = _rows()
    with pytest.raises(OutboundEmailChannelMissing):
        Message.objects.compose_as_system(reason="tests.system_mail", to=["reader@example.test"], text="Hello.")
    assert _rows() == rows


def test_system_mail_records_the_causing_actor_and_lands_its_handles_with_no_creator(system_channel: Any) -> None:
    """The regression of handing the composer a creator's read, write and delete on the handles it lands."""

    member = make_user("system-mail-cause")
    with changeset(fresh=True, change_reason="tests.system_mail.request"), actor_context(member):
        message = Message.objects.compose_as_system(
            reason="tests.system_mail", to=["New Person <new-person@example.test>"], subject="Welcome", text="Hello.",
        )
    assert message.actor() is None
    with system_context(reason="tests.messaging.system_mail.read"):
        row = Message._base_manager.select_related("thread", "sender").get(pk=message.pk)
        (recipient,) = Handle._base_manager.filter(recipient_rows__message=row)
        sender = row.sender
        parts = list(Part._base_manager.filter(message=row))
        def recorded(history: Any) -> set[tuple[str, str]]:
            changesets = set(history.values_list("changeset_id", flat=True))
            return set(changeset_model()._base_manager.filter(pk__in=changesets).values_list(
                "change_reason", "actor_ref",
            ))

        thread_history = recorded(Thread.history.filter(id=row.thread_id))
        handle_history = recorded(Handle.history.filter(id__in=(recipient.pk, sender.pk)))
    assert (row.channel_id, row.status, row.direction) == (system_channel.pk, "queued", "outbound")
    assert (row.created_by_id, row.thread.created_by_id, row.thread.owner_id) == (member.pk, member.pk, None)
    assert row.original_author_id is None
    assert (recipient.value, recipient.display_name, recipient.created_by_id) == (
        "new-person@example.test", "New Person", None,
    )
    assert (sender.value, sender.created_by_id) == ("noreply@example.test", None)
    # The caller's changeset holds the conversation under the causing user; the handles are recorded beside
    # it under the same change reason, and their history names no user.
    assert thread_history == {("tests.system_mail.request", str(to_subject_ref(member)))}
    assert {reason for reason, _actor in handle_history} == {"tests.system_mail.request"}
    user_type = to_subject_ref(member).subject_type
    assert not any(actor.startswith(f"{user_type}:") for _reason, actor in handle_history), handle_history
    for handle in (recipient, sender):
        for action in ("read", "write", "delete"):
            assert not handle.with_actor(member).has_access(action), (handle.value, action)
    for target in (row, row.thread, *parts):
        assert not target.with_actor(member).has_access("read"), target


def test_system_mail_with_no_actor_has_no_creator_anywhere(system_channel: Any) -> None:
    message = Message.objects.compose_as_system(reason="tests.system_mail", to=["solo@example.test"], text="Hello.")
    with system_context(reason="tests.messaging.system_mail.read"):
        row = Message._base_manager.select_related("thread").get(pk=message.pk)
        handles = Handle._base_manager.filter(value__in=("solo@example.test", "noreply@example.test"))
        assert {row.created_by_id, row.thread.created_by_id, *handles.values_list("created_by_id", flat=True)} == {None}


def test_each_call_is_a_new_message_and_no_channel_can_be_named(system_channel: Any) -> None:
    values = {"reason": "tests.system_mail", "to": ["twice@example.test"], "text": "Hello."}
    first, second = (Message.objects.compose_as_system(**values) for _ in range(2))
    assert first.pk != second.pk and first.external_id != second.external_id
    with pytest.raises(TypeError):
        Message.objects.compose_as_system(channel=system_channel, **values)  # type: ignore[call-arg]


@pytest.fixture
def system_mailer(system_channel: Any, settings: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Django's default mailer is the system mailer; the test mailer is the transport; nothing reaches a broker."""

    settings.MAILERS = {"default": SYSTEM, "transport": LOCMEM}
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    return system_channel


def _recorded(channel: Any) -> list[Any]:
    with system_context(reason="tests.messaging.system_mail.recorded"):
        return list(Message._base_manager.filter(channel=channel).order_by("pk"))


def _deliver(message: Any) -> Any:
    """Deliver ``message`` as the worker does; return what the transport sent."""

    outcome = deliver_message(message._meta.label_lower, message.pk, message.external_id)
    assert outcome["delivered"], outcome
    return mail.outbox[-1]


@pytest.mark.parametrize("earlier", [False, True], ids=["no-handle-yet", "an-earlier-spelling"])
def test_the_system_sender_and_a_recipient_land_on_one_handle_whatever_their_spelling(
    system_mailer: Any, settings: Any, earlier: bool,
) -> None:
    """The handle owner's rule: an address lands on the handle of any earlier spelling, which keeps its own.

    With no handle yet, the sender and the recipient are stored as typed; after an earlier lower-case
    spelling, they land on its handle. Either way the mail is from the sender as configured and to the
    recipient as given, which its row records.
    """

    settings.DEFAULT_FROM_EMAIL = "Ops <Ops@Example.test>"
    if earlier:
        with system_context(reason="tests.messaging.system_mail.spelling"):
            for address in ("ops@example.test", "reader@example.test"):
                Handle.objects.upsert(platform="email", value=address)
    send_mail("Report", "Body.", None, ["Reader@Example.test"])
    (message,) = _recorded(system_mailer)
    sent = _deliver(message)
    with system_context(reason="tests.messaging.system_mail.spelling"):
        handles = sorted(Handle._base_manager.filter(
            spelling_key__in=("ops@example.test", "reader@example.test"),
        ).values_list("spelling_key", "value"))
        sender = Message._base_manager.get(pk=message.pk).sender_id
    typed = {"ops@example.test": "Ops@Example.test", "reader@example.test": "Reader@Example.test"}
    assert handles == [(key, key if earlier else typed[key]) for key in sorted(typed)]
    assert sender == Handle._base_manager.get(spelling_key="ops@example.test").pk
    with system_context(reason="tests.messaging.system_mail.spelling"):
        assert list(Recipient._base_manager.filter(message=message).values_list("address", flat=True)) == [
            "Reader@Example.test",
        ]
    assert (sent.from_email, sent.to) == ("Ops <Ops@Example.test>", ["Reader@Example.test"])


def _given(message: Any) -> list[tuple[Any, str]]:
    """The message's recipient rows as ``(handle id, address)``, in their order."""

    with system_context(reason="tests.messaging.system_mail.given"):
        return list(Recipient._base_manager.filter(message=message).order_by("pk").values_list("handle_id", "address"))


@pytest.mark.parametrize("entry", ["send-mail", "compose-as-system"])
def test_a_system_mail_is_mailed_at_the_address_its_caller_gave_on_the_handle_of_its_first_spelling(
    system_mailer: Any, entry: str,
) -> None:
    """An account's address and a handle's first spelling differ in letter case: the mail goes to the account's
    spelling, which its row records, on that one handle, with no second handle or party."""

    party_model = apps.get_model("parties", "Party")
    with system_context(reason="tests.messaging.system_mail.given"):
        handle = Handle.objects.upsert(platform="email", value="Reader@Example.test")
        parties = party_model._base_manager.count()
    if entry == "send-mail":
        assert send_mail("Report", "Body.", None, ["reader@example.test"]) == 1
        (message,) = _recorded(system_mailer)
    else:
        message = Message.objects.compose_as_system(
            reason="tests.messaging.system_mail.given", to=["reader@example.test"], subject="Report", text="Body.",
        )
    assert _deliver(message).to == ["reader@example.test"]
    assert _given(message) == [(handle.pk, "reader@example.test")]
    with system_context(reason="tests.messaging.system_mail.given"):
        assert list(Handle._base_manager.filter(spelling_key="reader@example.test").values_list("pk", "value")) == [
            (handle.pk, "Reader@Example.test"),
        ]
        assert party_model._base_manager.count() == parties


def test_two_system_mails_to_two_spellings_of_one_handle_are_each_mailed_at_their_own(system_mailer: Any) -> None:
    """Two accounts whose addresses differ only in letter case share one handle; each mail goes to its own."""

    for address in ("Guest.Case@Example.COM", "guest.case@example.com"):
        assert send_mail("Your link", "Body.", None, [address]) == 1
    first, second = _recorded(system_mailer)
    assert [_deliver(message).to for message in (first, second)] == [
        ["Guest.Case@Example.COM"], ["guest.case@example.com"],
    ]
    ((handle_id, _first),), ((second_handle_id, _second),) = _given(first), _given(second)
    assert handle_id == second_handle_id
    with system_context(reason="tests.messaging.system_mail.given"):
        assert Handle._base_manager.filter(spelling_key="guest.case@example.com").count() == 1


def test_a_system_recipient_records_the_address_alone_as_its_rule_cleaned_it(system_mailer: Any) -> None:
    """A named entry records its bare address, never its name or a header's text; the name is the handle's."""

    assert send_mail("Report", "Body.", None, ["Reader Name <Reader@Example.test>"]) == 1
    (message,) = _recorded(system_mailer)
    ((_handle_id, address),) = _given(message)
    assert address == "Reader@Example.test"
    assert _deliver(message).to == ["Reader Name <Reader@Example.test>"]


@pytest.mark.parametrize("first_try", ["a-failed-hand-off", "a-transient-refusal"])
def test_a_system_mail_sent_again_is_mailed_at_the_address_its_caller_gave(
    system_mailer: Any, settings: Any, monkeypatch: pytest.MonkeyPatch, django_capture_on_commit_callbacks: Any,
    first_try: str,
) -> None:
    """The release after a failed hand-off, and the retry after a transient refusal, mail the address given."""

    with system_context(reason="tests.messaging.system_mail.again"):
        Handle.objects.upsert(platform="email", value="Reader@Example.test")
    if first_try == "a-failed-hand-off":
        def refused(name: str, **options: Any) -> None:
            raise OperationalError("[Errno 61] Connection refused")

        monkeypatch.setattr(celery_app, "send_task", refused)
    with django_capture_on_commit_callbacks(execute=True):
        assert send_mail("Again", "Body.", None, ["reader@example.test"]) == 1
    (message,) = _recorded(system_mailer)
    if first_try == "a-transient-refusal":
        settings.MAILERS = {"default": SYSTEM, "transport": {
            "BACKEND": f"{FailingTransport.__module__}.FailingTransport",
            "OPTIONS": {"failure": smtplib.SMTPRecipientsRefused({"reader@example.test": (450, b"Try again later")})},
        }}
        assert not deliver_message(message._meta.label_lower, message.pk, message.external_id)["delivered"]
        settings.MAILERS = {"default": SYSTEM, "transport": LOCMEM}
    with system_context(reason="tests.messaging.system_mail.again"):
        assert Message._base_manager.get(pk=message.pk).status == "queued"
        Message._base_manager.filter(pk=message.pk).update(
            scheduled_at=timezone.now() - timedelta(hours=1), delivery_lease_until=timezone.now() - timedelta(hours=1),
        )
    handed: list[dict[str, Any]] = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: handed.append(options["kwargs"]))
    with django_capture_on_commit_callbacks(execute=True):
        assert Message.objects.release_held_messages() == 1
    assert deliver_message(**handed[0])["delivered"]
    assert [sent.to for sent in mail.outbox] == [["reader@example.test"]]


def test_a_recipient_row_refuses_an_address_its_handle_does_not_name(system_mailer: Any) -> None:
    """The row's validation, on save and on ``full_clean``: another address, or the address with surrounding space or a
    line break, is refused before anything is written."""

    assert send_mail("Report", "Body.", None, ["Reader@Example.test"]) == 1
    (message,) = _recorded(system_mailer)
    with system_context(reason="tests.messaging.system_mail.invariant"):
        row = Recipient._base_manager.get(message=message)
        for written in ("intruder@elsewhere.test", "Reader@Example.test\r\n", " Reader@Example.test"):
            row.address = written
            for check in (row.save, row.full_clean):
                with pytest.raises(ValidationError) as refused:
                    check()
                assert [error.code for error in refused.value.error_dict["address"]] == ["not_its_handle"]
        assert Recipient._base_manager.get(pk=row.pk).address == "Reader@Example.test"
        row.address = "READER@example.test"
        row.save()
        assert Recipient._base_manager.get(pk=row.pk).address == "READER@example.test"


def _system_mail(system_mailer: Any, entry: str, *addresses: str) -> Any:
    """One system mail to ``addresses``, through Django's ``send_mail`` or ``compose_as_system``."""

    if entry == "send-mail":
        before = {message.pk for message in _recorded(system_mailer)}
        assert send_mail("Your link", "Body.", None, list(addresses)) == 1
        (message,) = [message for message in _recorded(system_mailer) if message.pk not in before]
        return message
    return Message.objects.compose_as_system(
        reason="tests.messaging.system_mail.merged", to=list(addresses), subject="Your link", text="Body.",
    )


@pytest.mark.parametrize("entry", ["send-mail", "compose-as-system"])
@pytest.mark.parametrize(
    ("merged_address", "kept_address", "merge"),
    [("Account@Example.test", "kept@example.net", "contact-administrator"),
     ("client.example@gmail.com", "clientexample@gmail.com", "fold")],
    ids=["two-addresses-merged", "an-alias-folded"],
)
def test_a_system_mail_to_a_merged_handles_address_is_delivered_to_that_address_on_the_kept_handle(
    system_mailer: Any, entry: str, merged_address: str, kept_address: str, merge: str,
) -> None:
    """A merge never redirects system mail: the account's address is recorded on the kept handle's row as given and
    the mail goes there, whoever merged it into another."""

    with system_context(reason="tests.messaging.system_mail.merged"):
        merged = Handle.objects.upsert(platform="email", value=merged_address)
        kept = Handle.objects.upsert(platform="email", value=kept_address)
    if merge == "fold":
        with system_context(reason="tests.messaging.system_mail.merged"):
            Handle._base_manager.get(pk=kept.pk).fold([Handle._base_manager.get(pk=merged.pk)])
    else:
        _merge_as_contact_administrator(kept, merged)
    given = merged_address.lower()
    message = _system_mail(system_mailer, entry, given)
    assert _given(message) == [(kept.pk, given)]
    assert _deliver(message).to == [given]


def test_a_system_mail_to_an_address_two_merges_deep_is_delivered_to_it_and_the_merges_are_one_read(
    system_mailer: Any,
) -> None:
    """A fold re-points what was merged into the folded handle at the survivor, so the kept handle's merges are one
    read at any depth; the system mail is recorded on the kept handle and delivered as given."""

    with system_context(reason="tests.messaging.system_mail.merged"):
        first, middle, kept = (
            Handle.objects.upsert(platform="email", value=value)
            for value in ("first@example.test", "middle@example.test", "kept@example.test")
        )
        Handle._base_manager.get(pk=middle.pk).fold([Handle._base_manager.get(pk=first.pk)])
        survivor = Handle._base_manager.get(pk=kept.pk)
        survivor.fold([Handle._base_manager.get(pk=middle.pk)])
        assert Handle._base_manager.get(pk=first.pk).merged_into_id == kept.pk
        with CaptureQueriesContext(connection) as merges:
            assert survivor.is_spelling_of("FIRST@example.test", merged=True)
        assert len(merges) == 1
        assert not survivor.is_spelling_of("other@example.test", merged=True)
    message = _system_mail(system_mailer, "send-mail", "FIRST@example.test")
    assert _given(message) == [(kept.pk, "FIRST@example.test")]
    assert _deliver(message).to == ["FIRST@example.test"]


def test_a_system_mail_to_a_merged_handles_address_reads_only_its_redirect_more(system_mailer: Any) -> None:
    """The writer holds the handle the address named, so the row's check reads nothing for the merge: what a system
    mail to a merged handle's address costs beyond one to the kept handle's own is the redirect's own two reads."""

    with system_context(reason="tests.messaging.system_mail.merged"):
        merged, kept = (
            Handle.objects.upsert(platform="email", value=value)
            for value in ("client@example.test", "mine@example.net")
        )
        Handle._base_manager.get(pk=kept.pk).fold([Handle._base_manager.get(pk=merged.pk)])
    counts: dict[str, int] = {}
    for _round in range(3):
        for address in ("mine@example.net", "client@example.test"):
            with CaptureQueriesContext(connection) as queries:
                Message.objects.compose_as_system(
                    reason="tests.messaging.system_mail.merged", to=[address], subject="Hi", text="Hi.",
                )
            counts[address] = min(counts.get(address, len(queries)), len(queries))
    assert counts["client@example.test"] - counts["mine@example.net"] == 2, counts


@pytest.mark.parametrize("domain", PADDED_DOMAINS)
def test_a_system_mail_to_a_domain_padded_with_a_non_ascii_space_never_puts_it_on_the_wire(
    system_mailer: Any, domain: str,
) -> None:
    """The recipient rule (``clean_sendable_recipient``) refuses what the transport cannot carry before anything is
    recorded; a space it strips from the entry's end leaves the cleaned address, which is what is recorded and sent."""

    entry, rows = f"kate@{domain}", _rows()
    try:
        message = Message.objects.compose_as_system(
            reason="tests.messaging.system_mail.carry", to=[entry], subject="Hi", text="Hi.",
        )
    except ValidationError as refused:
        assert [error.code for error in refused.error_dict["to"]] in (["invalid"], ["cannot_carry"])
        assert _rows() == rows
        assert mail.outbox == []
        return
    ((_handle, recorded),) = _given(message)
    assert recorded == entry.strip()
    require_carried(recorded, key="to")
    assert _deliver(message).to == [recorded]


@pytest.mark.parametrize(("length", "carried"), [(253, True), (254, False)], ids=["253", "254"])
def test_a_system_mail_and_a_sender_whose_domain_is_longer_than_a_domain_name_may_be_are_refused(
    system_mailer: Any, length: int, carried: bool,
) -> None:
    """``Handle.DOMAIN_NAME_LIMIT``, through ``compose_as_system`` and the sender rule: a domain of 253 characters is
    carried and sent, one of 254 refused ``cannot_carry`` before anything is written."""

    address, rows = f"k@{_domain(length)}", _rows()
    sender = AnymailEmailChannelBackend(SimpleNamespace(config={"from_email": f"Desk <{address}>"}))
    if not carried:
        with pytest.raises(ValidationError) as refused:
            Message.objects.compose_as_system(
                reason="tests.messaging.system_mail.long_domain", to=[address], subject="Hi", text="Hi.",
            )
        assert [error.code for error in refused.value.error_dict["to"]] == ["cannot_carry"]
        with pytest.raises(ValidationError) as refused:
            sender.outbound_sender()
        assert [error.code for error in refused.value.error_dict["channel"]] == ["cannot_carry"]
        assert _rows() == rows
        return
    assert sender.outbound_sender() == ("Desk", address)
    message = Message.objects.compose_as_system(
        reason="tests.messaging.system_mail.long_domain", to=[address], subject="Hi", text="Hi.",
    )
    assert _deliver(message).to == [address]


def test_a_queued_mail_whose_configured_sender_became_invalid_is_sent_from_its_recorded_sender(
    system_mailer: Any, settings: Any,
) -> None:
    """The sender rule refuses the deployment's sender after the mail was written: From is the sender's own, as
    recorded, and the mail is sent."""

    settings.DEFAULT_FROM_EMAIL = "Ops <Ops@Example.test>"
    assert send_mail("Report", "Body.", None, ["reader@example.test"]) == 1
    (message,) = _recorded(system_mailer)
    settings.DEFAULT_FROM_EMAIL = "not an address"
    assert _deliver(message).from_email == "Ops <Ops@Example.test>"




def _not_sent(message: Any) -> None:
    """Delivering ``message`` hands nothing to the transport and settles it failed, with the reason stored."""

    sent = len(mail.outbox)
    outcome = deliver_message(message._meta.label_lower, message.pk, message.external_id)
    assert not outcome["delivered"], outcome
    assert len(mail.outbox) == sent
    with system_context(reason="tests.messaging.system_mail.unnamed"):
        stored = Message._base_manager.get(pk=message.pk)
    assert (stored.status, stored.local_fact("delivery_error")) == ("failed", UNNAMED)


@pytest.mark.parametrize("recipients", [1, 2], ids=["its-one-recipient", "one-of-two-recipients"])
def test_a_system_mail_whose_recipient_was_written_past_its_validation_is_not_sent_to_anyone(
    system_mailer: Any, recipients: int,
) -> None:
    """A queryset update puts an unrelated address on a system mail's row: the whole message is refused, settled
    failed with its reason, and nothing reaches the handle's mailbox, that address, or the other recipient."""

    addresses = ["Reader@Example.test", "other@example.test"][:recipients]
    assert send_mail("Report", "Body.", None, addresses) == 1
    (message,) = _recorded(system_mailer)
    with system_context(reason="tests.messaging.system_mail.unnamed"):
        row = Recipient._base_manager.get(message=message, handle__value="Reader@Example.test")
        Recipient._base_manager.filter(pk=row.pk).update(address="intruder@elsewhere.test")
    _not_sent(message)


def _revert_merge(merged: Any) -> None:
    """Revert the changeset that merged ``merged`` away, as a platform administrator."""

    reverter = create_platform_admin(f"system-mail-merge-reverter-{merged.pk}")
    with system_context(reason="tests.messaging.system_mail.revert"):
        boundary = Handle.history.filter(id=merged.pk).order_by("-history_id").first().changeset
    with actor_context(reverter):
        boundary.with_actor(reverter).revert()
    with system_context(reason="tests.messaging.system_mail.revert"):
        assert Handle._base_manager.get(pk=merged.pk).merged_into_id is None


@pytest.mark.django_db(transaction=True)
def test_a_sign_in_mail_written_while_its_address_was_merged_is_refused_after_the_revert_and_a_new_one_is_sent(
    system_mailer: Any,
) -> None:
    """The account's address was merged into another when its link was written; the merge is reverted before
    delivery. The link goes to neither mailbox: it is refused with its reason, and a new link lands on the account's
    own handle, live again, and is delivered to it."""

    with system_context(reason="tests.messaging.system_mail.revert"):
        merged = Handle.objects.upsert(platform="email", value="account@example.test")
        kept = Handle.objects.upsert(platform="email", value="kept@example.net")
    _merge_as_contact_administrator(kept, merged)
    written = _system_mail(system_mailer, "compose-as-system", "account@example.test")
    assert _given(written) == [(kept.pk, "account@example.test")]
    _revert_merge(merged)
    _not_sent(written)
    again = _system_mail(system_mailer, "compose-as-system", "account@example.test")
    assert _given(again) == [(merged.pk, "account@example.test")]
    assert _deliver(again).to == ["account@example.test"]


@pytest.mark.parametrize("merger", ["contact-administrator", "platform-administrator"])
def test_a_system_mail_whose_kept_handle_is_merged_again_before_delivery_is_delivered_to_its_address(
    system_mailer: Any, merger: str,
) -> None:
    """The account's address was merged into another when the mail was written; that handle is then merged into a
    third, by a contact administrator or a platform administrator. The fold re-points the account's redirect at the
    third, the survivor of the row's handle, whose merges still hold the address: the mail goes there."""

    with system_context(reason="tests.messaging.system_mail.merged_again"):
        account, kept, outer = (
            Handle.objects.upsert(platform="email", value=value)
            for value in ("account@example.test", "kept@example.net", "outer@example.org")
        )
    _merge_as_contact_administrator(kept, account)
    message = _system_mail(system_mailer, "compose-as-system", "account@example.test")
    assert _given(message) == [(kept.pk, "account@example.test")]
    if merger == "contact-administrator":
        _merge_as_contact_administrator(outer, kept)
    else:
        administrator = create_platform_admin("system-mail-second-merger")
        with actor_context(administrator):
            Handle._base_manager.get(pk=outer.pk).with_actor(administrator).merge(records=[public_id_of(kept)])
    with system_context(reason="tests.messaging.system_mail.merged_again"):
        assert Handle._base_manager.get(pk=account.pk).merged_into_id == outer.pk
    assert _deliver(message).to == ["account@example.test"]


@pytest.mark.django_db(transaction=True)
def test_a_system_mail_written_on_a_twice_merged_handle_is_refused_after_the_outer_merge_is_reverted(
    system_mailer: Any,
) -> None:
    """The account's address, merged into one handle and that one into a third, is written on the third's row; the
    outer merge is reverted, so the third's merges no longer hold it: the mail is refused, never sent to the third."""

    with system_context(reason="tests.messaging.system_mail.merged_again"):
        account, kept, outer = (
            Handle.objects.upsert(platform="email", value=value)
            for value in ("account@example.test", "kept@example.net", "outer@example.org")
        )
    _merge_as_contact_administrator(kept, account)
    _merge_as_contact_administrator(outer, kept)
    message = _system_mail(system_mailer, "compose-as-system", "account@example.test")
    assert _given(message) == [(outer.pk, "account@example.test")]
    _revert_merge(kept)
    _not_sent(message)


def _merged_into_kept() -> tuple[Any, Any]:
    """``account@example.test`` merged into ``kept@example.net`` by a contact administrator; return both handles."""

    with system_context(reason="tests.messaging.system_mail.two_mailboxes"):
        account = Handle.objects.upsert(platform="email", value="account@example.test")
        kept = Handle.objects.upsert(platform="email", value="kept@example.net")
    _merge_as_contact_administrator(kept, account)
    return account, kept


@pytest.mark.parametrize("entry", ["send-mail", "compose-as-system"])
@pytest.mark.parametrize("spelled", [False, True], ids=["two-addresses", "and-a-spelling-of-the-first"])
def test_a_system_mail_to_two_addresses_merged_into_one_handle_is_a_row_and_a_mailbox_for_each(
    system_mailer: Any, entry: str, spelled: bool,
) -> None:
    """A recipient row is one mailbox of one handle in one role: two addresses merged into one handle are two rows on
    the kept handle, each recording its own address, and the mail goes to both, once each. Another spelling of one
    of them is that address's row (``Handle.spelling_key_of``)."""

    _account, kept = _merged_into_kept()
    addresses = ("account@example.test", "kept@example.net", *(("ACCOUNT@example.test",) if spelled else ()))
    message = _system_mail(system_mailer, entry, *addresses)
    assert _given(message) == [(kept.pk, "account@example.test"), (kept.pk, "kept@example.net")]
    sent = _deliver(message)
    assert sent.to == ["account@example.test", "kept@example.net"]
    assert sent.message()["To"] == "account@example.test, kept@example.net"


def test_a_system_mail_to_two_merged_addresses_in_to_and_cc_is_a_row_in_each_role(system_mailer: Any) -> None:
    """One address in each role is a row in each, as it was before a row named its mailbox."""

    _account, kept = _merged_into_kept()
    message = Message.objects.compose_as_system(
        reason="tests.messaging.system_mail.two_mailboxes", to=["account@example.test"], cc=["kept@example.net"],
        subject="Your link", text="Body.",
    )
    with system_context(reason="tests.messaging.system_mail.two_mailboxes"):
        rows = list(Recipient._base_manager.filter(message=message).order_by("pk").values_list(
            "handle_id", "role", "address",
        ))
    assert rows == [(kept.pk, "to", "account@example.test"), (kept.pk, "cc", "kept@example.net")]
    sent = _deliver(message)
    assert (sent.to, sent.cc) == (["account@example.test"], ["kept@example.net"])


@pytest.mark.django_db(transaction=True)
def test_a_system_mail_to_two_merged_addresses_is_sent_to_neither_once_one_merge_is_reverted(
    system_mailer: Any,
) -> None:
    """Delivery is all or nothing: once the merge is reverted, the kept handle no longer names the merged address its
    row records, so the whole message is refused with that reason, and the kept handle's own address, whose row
    still names it, is not mailed either."""

    account, kept = _merged_into_kept()
    message = _system_mail(system_mailer, "compose-as-system", "account@example.test", "kept@example.net")
    assert _given(message) == [(kept.pk, "account@example.test"), (kept.pk, "kept@example.net")]
    _revert_merge(account)
    _not_sent(message)


@pytest.mark.django_db(transaction=True)
def test_the_release_meets_the_same_refusal_for_a_system_mail_whose_merge_was_reverted(
    system_mailer: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hand-off failed while the address was merged; the merge is reverted; the release hands the mail off again
    and its delivery is refused, and a refused mail is not handed off again."""

    with system_context(reason="tests.messaging.system_mail.revert"):
        merged = Handle.objects.upsert(platform="email", value="account@example.test")
        kept = Handle.objects.upsert(platform="email", value="kept@example.net")
    _merge_as_contact_administrator(kept, merged)

    def refused(name: str, **options: Any) -> None:
        raise OperationalError("[Errno 61] Connection refused")

    monkeypatch.setattr(celery_app, "send_task", refused)
    message = _system_mail(system_mailer, "send-mail", "account@example.test")
    _revert_merge(merged)
    handed: list[dict[str, Any]] = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: handed.append(options["kwargs"]))
    with system_context(reason="tests.messaging.system_mail.revert"):
        Message._base_manager.filter(pk=message.pk).update(delivery_lease_until=timezone.now() - timedelta(hours=1))
    assert Message.objects.release_held_messages() == 1
    assert [kwargs["pk"] for kwargs in handed] == [message.pk]
    _not_sent(message)
    assert Message.objects.release_held_messages() == 0
    assert len(handed) == 1


def test_a_django_email_is_recorded_on_the_system_channel_and_sent_once_through_the_transport(
    system_mailer: Any,
) -> None:
    assert send_mail("Welcome", "Hello there.", None, ["Reader <reader@example.test>"]) == 1
    assert mail.outbox == []
    (message,) = _recorded(system_mailer)
    with system_context(reason="tests.messaging.system_mail.read"):
        assert (message.status, message.message_type, message.created_by_id) == ("queued", "email", None)
        assert (message.sender.value, message.title()) == ("noreply@example.test", "Welcome")
        assert list(message.recipients.values_list("handle__value", "role")) == [("reader@example.test", "to")]
        assert list(Part._base_manager.filter(message=message, role="body").values_list("type", flat=True)) == [
            "text/plain",
        ]
    sent = _deliver(message)
    wire = sent.message()
    assert sent.sent_using == "transport"
    assert (wire["From"], wire["To"], wire["Subject"]) == (SENDER, "Reader <reader@example.test>", "Welcome")
    assert wire["Message-ID"] == f"<{message.external_id}>"
    # Delivering did not hand the email back to the system mailer.
    assert len(_recorded(system_mailer)) == 1


@pytest.mark.parametrize(
    ("build", "plain", "html"),
    [
        pytest.param(lambda: _alternatives("Text.", "<p>Html.</p>"), "Text.", "<p>Html.</p>", id="text-and-html"),
        pytest.param(lambda: _html_body("<p>Html.</p>"), "", "<p>Html.</p>", id="html-body"),
        pytest.param(lambda: _alternatives("", b"<p>Html.</p>"), "", "<p>Html.</p>", id="html-alternative-only"),
    ],
)
def test_the_bodies_a_django_email_carries_are_the_parts_on_the_wire(
    system_mailer: Any, build: Any, plain: str, html: str,
) -> None:
    assert build().send() == 1
    (message,) = _recorded(system_mailer)
    wire = message_from_bytes(_deliver(message).message().as_bytes(), policy=email.policy.default)
    bodies = {part.get_content_type(): part.get_content().strip() for part in wire.walk() if not part.is_multipart()}
    assert bodies == {key: value for key, value in (("text/plain", plain), ("text/html", html)) if value}


def _alternatives(text: str, html: Any) -> EmailMultiAlternatives:
    email_ = EmailMultiAlternatives("Bodies", text, None, ["reader@example.test"])
    email_.attach_alternative(html, "text/html")
    return email_


def _html_body(html: str) -> EmailMessage:
    email_ = EmailMessage("Bodies", html, None, ["reader@example.test"])
    email_.content_subtype = "html"
    return email_


def _with(**changes: Any) -> Any:
    def build() -> EmailMultiAlternatives:
        email_ = EmailMultiAlternatives("Refused", "Body.", None, ["reader@example.test"])
        for name, value in changes.items():
            if name == "alternatives":
                for content, mimetype in value:
                    email_.attach_alternative(content, mimetype)
            elif name == "attach":
                email_.attach("invoice.txt", b"total", "text/plain")
            else:
                setattr(email_, name, value)
        return email_
    return build


@pytest.mark.parametrize(
    ("build", "refused", "key"),
    [
        pytest.param(_with(attach=True), ValueError, None, id="attachment"),
        pytest.param(_with(reply_to=["other@example.test"]), ValueError, None, id="reply-to"),
        pytest.param(_with(extra_headers={"Reply-To": "other@example.test"}), ValueError, None, id="reply-to-header"),
        pytest.param(_with(extra_headers={"X-Foo": "bar"}), ValueError, None, id="other-header"),
        pytest.param(_with(alternatives=[("BEGIN:VCALENDAR", "text/calendar")]), ValueError, None, id="calendar"),
        pytest.param(_with(alternatives=[("<p>a</p>", "text/html"), ("<p>b</p>", "text/html")]), ValueError, None,
                     id="two-html"),
        pytest.param(_with(content_subtype="html", alternatives=[("<p>b</p>", "text/html")]), ValueError, None,
                     id="html-body-and-alternative"),
        pytest.param(lambda: AnymailMessage("Refused", "Body.", None, ["reader@example.test"]), ValueError, None,
                     id="anymail-message"),
        pytest.param(_with(to=["not an address"]), ValidationError, "to", id="invalid-address"),
        pytest.param(_with(body=""), ValidationError, "text", id="empty-body"),
        pytest.param(_with(subject="One\nTwo"), ValidationError, "subject", id="two-line-subject"),
    ],
)
def test_what_a_django_email_cannot_carry_is_refused_and_nothing_is_recorded(
    system_mailer: Any, build: Any, refused: type[Exception], key: str | None,
) -> None:
    rows = _rows()
    with pytest.raises(refused) as error:
        SystemMailer().send_messages([build()])
    if key is not None:
        assert key in error.value.error_dict
    assert _rows() == rows


def test_a_callers_message_id_date_and_sender_are_not_kept(system_mailer: Any) -> None:
    for _ in range(2):
        EmailMessage(
            "Repeat", "Body.", "Other <other@example.test>", ["reader@example.test"],
            headers={"message-id": "<same@example.test>", "Date": "Mon, 01 Jan 2001 00:00:00 +0000"},
        ).send()
    first, second = _recorded(system_mailer)
    assert len({first.external_id, second.external_id, "same@example.test"}) == 3
    wire = _deliver(first).message()
    assert (wire["Message-ID"], wire["From"]) == (f"<{first.external_id}>", SENDER)
    assert wire["Date"] != "Mon, 01 Jan 2001 00:00:00 +0000"


def test_a_django_email_to_an_address_the_transport_cannot_carry_is_refused_and_nothing_is_recorded(
    system_mailer: Any,
) -> None:
    """Never recorded as sent: a sign-in link to such an address would replace the working one and arrive nowhere."""

    rows = _rows()
    with pytest.raises(ValidationError) as refused:
        send_mail("Sign in", "Your link.", None, ["jörg@example.test"])
    assert [error.code for error in refused.value.error_dict["to"]] == ["cannot_carry"]
    assert _rows() == rows


@pytest.mark.parametrize("address", ["reader@example.test\u3000", "\u00a0reader@example.test"])
def test_a_django_email_to_an_address_a_non_ascii_space_pads_is_refused_whole_and_nothing_is_recorded(
    system_mailer: Any, address: str,
) -> None:
    """Only ASCII whitespace trims a recipient: the padded entry is no address as written, and the batch it is in is
    refused, never sent to the plain address."""

    rows = _rows()
    with pytest.raises(ValidationError) as refused:
        send_mail("Sign in", "Your link.", None, ["other@example.test", address])
    assert [error.code for error in refused.value.error_dict["to"]] == ["invalid"]
    assert _rows() == rows


def test_an_email_with_no_recipient_is_skipped(system_mailer: Any) -> None:
    rows = _rows()
    assert SystemMailer().send_messages([EmailMessage("Nobody", "Body.")]) == 0
    assert _rows() == rows


def test_a_batch_is_recorded_whole_or_not_at_all(system_mailer: Any) -> None:
    rows = _rows()
    batch = [EmailMessage("One", "Body.", None, ["one@example.test"]), _with(extra_headers={"X-Foo": "bar"})()]
    with pytest.raises(ValueError):
        SystemMailer().send_messages(batch)
    assert _rows() == rows
    assert SystemMailer(fail_silently=True).send_messages(batch) == 0
    assert _rows() == rows


def test_mail_sent_in_a_transaction_that_rolls_back_is_never_sent(
    system_mailer: Any, django_capture_on_commit_callbacks: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: sent.append(name))
    rows = _rows()
    with django_capture_on_commit_callbacks(execute=True), pytest.raises(RuntimeError), transaction.atomic():
        send_mail("Rolled back", "Body.", None, ["reader@example.test"])
        raise RuntimeError("the caller rolls back")
    assert (_rows(), sent) == (rows, [])
    with django_capture_on_commit_callbacks(execute=True):
        send_mail("Committed", "Body.", None, ["reader@example.test"])
    assert sent == [DELIVER_MESSAGE_TASK]



def test_a_system_mail_whose_hand_off_fails_waits_queued_and_the_release_sends_it_once(
    system_mailer: Any, monkeypatch: pytest.MonkeyPatch, django_capture_on_commit_callbacks: Any, caplog: Any,
) -> None:
    """The broker is down when the mail is recorded: the caller's send returns, the row waits queued with its lease.

    The release (``messaging.release_held_messages``, every minute) takes it once its dispatch lease has passed
    (``DELIVERY_TASK_EXPIRES`` seconds after recording), hands it off again, and it is delivered once, no delivery
    attempt spent on the failed hand-off.
    """

    def refused(name: str, **options: Any) -> None:
        raise OperationalError("[Errno 61] Connection refused")

    monkeypatch.setattr(celery_app, "send_task", refused)
    caplog.set_level(logging.ERROR, logger="django.db.backends.base")
    with django_capture_on_commit_callbacks(execute=True):
        assert send_mail("While the broker is down", "Body.", None, ["reader@example.test"]) == 1
    (message,) = _recorded(system_mailer)
    assert (message.status, message.delivery_claim, message.delivery_attempts) == ("queued", None, 0)
    assert message.delivery_lease_until is not None
    assert [record.levelname for record in caplog.records if "on_commit()" in record.getMessage()] == ["ERROR"]
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: sent.append(options["kwargs"]))
    with django_capture_on_commit_callbacks(execute=True):
        assert Message.objects.release_held_messages() == 0
    assert sent == []
    with system_context(reason="tests.messaging.system_mail.lease_passed"):
        Message._base_manager.filter(pk=message.pk).update(
            delivery_lease_until=message.delivery_lease_until - timedelta(seconds=DELIVERY_TASK_EXPIRES),
        )
    with django_capture_on_commit_callbacks(execute=True):
        assert Message.objects.release_held_messages() == 1
    assert len(sent) == 1
    assert deliver_message(**sent[0])["delivered"]
    assert [sent_mail.subject for sent_mail in mail.outbox] == ["While the broker is down"]
    with django_capture_on_commit_callbacks(execute=True):
        assert Message.objects.release_held_messages() == 0
    with system_context(reason="tests.messaging.system_mail.lease_passed"):
        delivered = Message._base_manager.get(pk=message.pk)
    assert (delivered.status, delivered.delivery_attempts, len(sent), len(mail.outbox)) == ("sent", 1, 1, 1)


def test_with_no_transport_django_mail_is_refused_and_nothing_is_recorded(system_mailer: Any, settings: Any) -> None:
    settings.MAILERS = {"default": SYSTEM}
    rows = _rows()
    with pytest.raises(OutboundEmailNotConfigured):
        send_mail("No transport", "Body.", None, ["reader@example.test"])
    assert _rows() == rows


def test_with_no_system_channel_django_mail_is_refused_with_its_code(db: None, settings: Any) -> None:
    del db
    settings.MAILERS = {"default": SYSTEM, "transport": LOCMEM}
    settings.DEFAULT_FROM_EMAIL = SENDER
    rows = _rows()
    with pytest.raises(SystemChannelMissing) as missing:
        send_mail("No channel", "Body.", None, ["reader@example.test"])
    assert missing.value.error_dict["channel"][0].code == "SYSTEM_CHANNEL_MISSING"
    assert _rows() == rows


class _HandsBack(SystemMailer):
    """A transport that is the system mailer under another name."""


class _Delegates(BaseEmailBackend):
    """A transport that hands every email to Django's default mailer."""

    def send_messages(self, email_messages: Any) -> int:
        return mail.mailers.default.send_messages(email_messages)


@pytest.mark.parametrize("transport", [_HandsBack, _Delegates], ids=["subclass", "delegating-wrapper"])
def test_a_transport_that_hands_delivery_back_fails_that_delivery_and_records_nothing_again(
    system_mailer: Any, settings: Any, transport: type,
) -> None:
    send_mail("Loop", "Body.", None, ["reader@example.test"])
    (message,) = _recorded(system_mailer)
    settings.MAILERS = {"default": SYSTEM, "transport": {"BACKEND": f"{__name__}.{transport.__name__}"}}
    outcome = deliver_message(message._meta.label_lower, message.pk, message.external_id)
    assert not outcome["delivered"]
    with system_context(reason="tests.messaging.system_mail.loop"):
        message.refresh_from_db()
        assert message.status == "failed"
        assert "hands delivery back" in str(message.metadata.get("local", {}).get("delivery_error", ""))
    assert len(_recorded(system_mailer)) == 1
    # The mark ends with the delivery: the next email is recorded.
    send_mail("After", "Body.", None, ["reader@example.test"])
    assert len(_recorded(system_mailer)) == 2


def test_error_mail_goes_through_the_transport_never_the_system_channel(system_mailer: Any, settings: Any) -> None:
    """Messaging's contributed LOGGING, as dictConfig builds it, sends an error report through the transport."""

    settings.ADMINS = ["ops@example.test"]
    settings.DEBUG = False
    assert settings.LOGGING["formatters"]["django.server"]["format"] == "[{server_time}] {message}"
    logging.config.dictConfig(settings.LOGGING)
    (handler,) = [item for item in logging.getLogger("django").handlers if isinstance(item, AdminEmailHandler)]
    record = logging.LogRecord("django.request", logging.ERROR, __file__, 1, "Boom", None, None)
    handler.handle(record)
    (sent,) = mail.outbox
    assert (sent.sent_using, sent.to) == ("transport", ["ops@example.test"])
    assert _recorded(system_mailer) == []
    # Django's own handler sends through the default mailer, which records the report on the system channel.
    AdminEmailHandler().emit(record)
    assert len(_recorded(system_mailer)) == 1


@pytest.fixture
def host_logging(settings: Any) -> Iterator[Any]:
    """State a host's ``LOGGING`` and build it as ``django.setup()`` does; restore the logger tree after."""

    loggers = [logging.getLogger(), *(item for item in logging.root.manager.loggerDict.values()
                                      if isinstance(item, logging.Logger))]
    before = {id(logger): (logger, logger.handlers[:], logger.level, logger.propagate, logger.disabled)
              for logger in loggers}
    contributed = copy.deepcopy(settings.LOGGING)

    def state(block: dict[str, Any]) -> None:
        settings.LOGGING = block
        configure_logging(settings.LOGGING_CONFIG, block)

    yield SimpleNamespace(state=state, contributed=contributed)
    for item in list(logging.root.manager.loggerDict.values()):
        if isinstance(item, logging.Logger) and id(item) not in before:
            item.handlers, item.propagate, item.disabled = [], True, False
            item.setLevel(logging.NOTSET)
    for logger, handlers, level, propagate, disabled in before.values():
        logger.handlers, logger.propagate, logger.disabled = handlers, propagate, disabled
        logger.setLevel(level)


def _with_app_handler(block: dict[str, Any], **handler: str) -> dict[str, Any]:
    """``block`` with one more ``AdminEmailHandler``, on the ``myapp`` logger."""

    block = copy.deepcopy(block)
    block["handlers"]["ops"] = {"class": "django.utils.log.AdminEmailHandler", "level": "ERROR", **handler}
    block.setdefault("loggers", {})["myapp"] = {"handlers": ["ops"], "level": "ERROR"}
    return block


_BARE = {"version": 1, "disable_existing_loggers": False}


@pytest.mark.parametrize(
    ("default", "block", "warned"),
    [
        pytest.param(SYSTEM, lambda contributed: _BARE, ["django"], id="django-own-handler-kept"),
        pytest.param(SYSTEM, lambda contributed: _with_app_handler(contributed), ["myapp"], id="no-using"),
        pytest.param(SYSTEM, lambda contributed: _with_app_handler(contributed, using="default"), ["myapp"],
                     id="using-default"),
        pytest.param(SYSTEM, lambda contributed: _with_app_handler(contributed, using="transport"), [],
                     id="using-transport"),
        pytest.param(LOCMEM, lambda contributed: _BARE, [], id="default-is-not-the-system-mailer"),
    ],
)
def test_a_configured_logger_that_would_record_error_mail_is_reported(
    settings: Any, host_logging: Any, default: dict[str, str], block: Any, warned: list[str],
) -> None:
    """Django applies its own logging first, so a host block that leaves the django logger keeps its handler."""

    settings.MAILERS = {"default": default, "transport": LOCMEM}
    host_logging.state(block(host_logging.contributed))
    reported = [message for message in run_checks(tags=[Tags.mail]) if message.id == "messaging.W001"]
    assert [[name for name in ("django", "myapp") if f"'{name}'" in message.msg] for message in reported] == (
        [warned] if warned else []
    )


def test_messagings_own_logging_is_not_reported(settings: Any) -> None:
    settings.MAILERS = {"default": SYSTEM, "transport": LOCMEM}
    assert "messaging.W001" not in {message.id for message in run_checks(tags=[Tags.mail])}


SECRET = "https://example.test/sign-in#token=SECRET-7f3a"
"""A credential in a system mail's subject, text and HTML, as a sign-in link or a one-time code carries one."""




def test_an_error_report_of_an_email_the_system_mailer_refuses_shows_none_of_its_body(
    system_mailer: Any, settings: Any,
) -> None:
    """Refused while the mailer reads it: the reported frames hold the body under the mailer's marked names."""

    settings.DEBUG = False
    email = EmailMultiAlternatives(f"Sign in: {SECRET}", SECRET, None, ["reader@example.test"])
    email.attach_alternative(f"<p>{SECRET}</p>", "text/calendar")
    with pytest.raises(ValueError) as refused:
        email.send()
    assert _reported_secret(refused.value) == []


def test_an_error_report_of_system_mail_with_no_system_channel_shows_none_of_its_text(
    db: None, settings: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused inside the writer, below the mailer: neither the recorded arguments nor the writer's text show."""

    del db
    settings.DEBUG = False
    settings.MAILERS = {"default": SYSTEM, "transport": LOCMEM}
    settings.DEFAULT_FROM_EMAIL = SENDER
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    email = EmailMultiAlternatives(f"Sign in: {SECRET}", SECRET, None, ["reader@example.test"])
    email.attach_alternative(f"<p>{SECRET}</p>", "text/html")
    with pytest.raises(SystemChannelMissing) as missing:
        email.send()
    assert _reported_secret(missing.value) == []


def test_an_error_report_of_system_mail_its_arguments_refuse_shows_none_of_its_text(
    system_channel: Any, settings: Any,
) -> None:
    settings.DEBUG = False
    with pytest.raises(ValidationError) as refused:
        Message.objects.compose_as_system(reason="tests.messaging.system_mail.report", to=["reader@example.test"],
                                          subject=f"Sign in:\n{SECRET}", text=SECRET, html=f"<p>{SECRET}</p>")
    assert _reported_secret(refused.value) == []


def test_an_error_report_of_a_system_mail_write_that_fails_shows_none_of_its_text(
    system_channel: Any, settings: Any,
) -> None:
    """Failing while its recipients land, after the row is written: the writer's frame holds the text and the row."""

    settings.DEBUG = False

    def fail(sender: Any, instance: Any, **kwargs: Any) -> None:
        if instance.value == "failing@example.test":
            raise RuntimeError("The recipient cannot be landed.")

    post_save.connect(fail, sender=Handle, weak=False)
    try:
        with pytest.raises(RuntimeError) as failed:
            Message.objects.compose_as_system(reason="tests.messaging.system_mail.report", to=["failing@example.test"],
                                              subject=f"Sign in: {SECRET}", text=SECRET, html=f"<p>{SECRET}</p>")
    finally:
        post_save.disconnect(fail, sender=Handle)
    assert _reported_secret(failed.value) == []



def _flat(params: Any) -> list[Any]:
    """A statement's parameters, one batch's rows flattened."""

    return [value for row in params for value in (row if isinstance(row, list | tuple) else (row,))] if params else []




def _body_fragment_insert(sql: str, params: Any) -> bool:
    table = apps.get_model("messaging", "Fragment")._meta.db_table
    return sql.startswith(f'INSERT INTO "{table}"') and any(
        isinstance(value, str) and value.startswith("Body ") for value in _flat(params)
    )




def _delivery_reservation(sql: str, params: Any) -> bool:
    return sql.startswith(f'UPDATE "{Message._meta.db_table}" ') and "delivery_lease_until" in sql


_STATEMENTS = [
    pytest.param(_body_fragment_insert, id="body-fragment-insert"),
    pytest.param(_message_insert, id="message-insert"),
    pytest.param(_delivery_reservation, id="delivery-reservation"),
]


@pytest.mark.parametrize("statement", _STATEMENTS)
def test_an_error_report_of_a_failing_statement_in_the_system_mail_write_shows_none_of_the_mail(
    system_channel: Any, settings: Any, statement: Callable[[str, Any], bool],
) -> None:
    """A real statement fails inside the write: no frame, the ORM's and the SQL's included, shows the mail."""

    settings.DEBUG = False
    with _failing(statement), pytest.raises(DatabaseError) as failed:
        Message.objects.compose_as_system(reason="tests.messaging.system_mail.report", to=["reader@example.test"],
                                          subject=f"Sign in: {SECRET}", text=f"Body {SECRET}", html=f"<p>{SECRET}</p>")
    assert _reported_secret(failed.value) == []


@pytest.mark.parametrize("statement", _STATEMENTS)
def test_an_error_report_of_a_failing_compose_hides_every_frame_below_the_shared_writer(
    db: None, settings: Any, monkeypatch: pytest.MonkeyPatch, statement: Callable[[str, Any], bool],
) -> None:
    """A person's own mail: ``compose``'s frame is not marked; from the writer down, nothing shows."""

    del db
    settings.DEBUG = False
    settings.MAILERS = {"transport": LOCMEM}
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    desk = make_integration("report-desk", model=Channel, backend_class="email",
                            config={"from_email": "Desk <desk@example.test>"})
    with _failing(statement), pytest.raises(DatabaseError) as failed:
        Message.objects.compose(channel=desk, to=["reader@example.test"], subject=f"Sign in: {SECRET}",
                                text=f"Body {SECRET}", html=f"<p>{SECRET}</p>", actor=desk.owner, queued=True)
    assert ("compose", "text") in _reported_secret(failed.value)
    assert _reported_secret(failed.value, below="_write_outgoing") == []





def _queued_system_mail(monkeypatch: pytest.MonkeyPatch) -> Any:
    """One system mail, queued, its subject, text and HTML carrying ``SECRET``; nothing reaches a broker."""

    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    return Message.objects.compose_as_system(
        reason="tests.messaging.system_mail.report", to=["reader@example.test"], subject=f"Sign in: {SECRET}",
        text=f"Body {SECRET}", html=f"<p>{SECRET}</p>",
    )


def _lost(message: Any) -> None:
    """Expire the message's dispatch lease, as a lost broker submission leaves it: due to be sent again."""

    with system_context(reason="tests.messaging.system_mail.lost"):
        Message._base_manager.filter(pk=message.pk).update(delivery_lease_until=timezone.now() - timedelta(hours=1))






def test_an_error_report_of_a_failing_transport_shows_none_of_the_system_mail(
    system_channel: Any, settings: Any, monkeypatch: pytest.MonkeyPatch, caplog: Any,
) -> None:
    """The worker's path from the claim to the transport: the transport fails, then recording it fails too.

    The recording's failure leaves the task on its own, with no context: the transport's error is not chained
    and is logged by its types alone. No frame of the report shows the mail.
    """

    settings.DEBUG = False
    settings.MAILERS = {"transport": {"BACKEND": f"{FailingTransport.__module__}.FailingTransport",
                                      "OPTIONS": {"failure": ConnectionError("The transport is down.")}}}
    label, pk, token = (lambda message: (message._meta.label_lower, message.pk, message.external_id))(
        _queued_system_mail(monkeypatch),
    )
    caplog.set_level(logging.ERROR, logger="angee.messaging.delivery")

    def recording(sql: str, params: Any) -> bool:
        raised = settings.MAILERS["transport"]["OPTIONS"]["failure"].__traceback__ is not None
        return raised and sql.startswith(f'UPDATE "{Message._meta.db_table}" ')

    with _failing(recording), pytest.raises(DatabaseError) as failed:
        deliver_message(label, pk, token)
    assert _reported_secret(failed.value) == []
    assert [type(error) for error in _chained(failed.value)] == [DatabaseError]
    assert _delivery_logged(caplog) == [
        "Recording a failed delivery failed (DatabaseError); the delivery had failed with "
        "DeliveryUncertain (ConnectionError).",
    ]


def test_a_transport_error_never_leaves_the_task_when_recording_its_failure_fails(
    system_channel: Any, settings: Any, monkeypatch: pytest.MonkeyPatch, caplog: Any,
) -> None:
    """A server's refusal that quotes the recipient and a link in the mail stays inside the delivery task.

    Recording that failure fails too: the recording's failure is raised on its own, and neither the recipient
    nor the link is in any chained exception's message, any frame of the report or the log, which names the
    errors' types alone.
    """

    settings.DEBUG = False
    settings.MAILERS = {"transport": {"BACKEND": f"{FailingTransport.__module__}.FailingTransport", "OPTIONS": {
        "failure": smtplib.SMTPDataError(554, f"Refused for <reader@example.test>: {SECRET}".encode()),
    }}}
    label, pk, token = (lambda message: (message._meta.label_lower, message.pk, message.external_id))(
        _queued_system_mail(monkeypatch),
    )
    caplog.set_level(logging.ERROR, logger="angee.messaging.delivery")

    def recording(sql: str, params: Any) -> bool:
        raised = settings.MAILERS["transport"]["OPTIONS"]["failure"].__traceback__ is not None
        return raised and sql.startswith(f'UPDATE "{Message._meta.db_table}" ')

    with _failing(recording), pytest.raises(DatabaseError) as failed:
        deliver_message(label, pk, token)
    in_frames = [*_reported_secret(failed.value, needle="reader@example.test"), *_reported_secret(failed.value)]
    assert in_frames == []
    chained = _chained(failed.value)
    assert [type(error) for error in chained] == [DatabaseError]
    logged = _delivery_logged(caplog)
    assert logged == [
        "Recording a failed delivery failed (DatabaseError); the delivery had failed with "
        "IntegrationError (SMTPDataError).",
    ]
    quoted = [text for text in (*map(str, chained), *logged) if "reader@example.test" in text or "SECRET-7f3a" in text]
    assert quoted == []


def test_an_error_report_of_a_failing_reservation_hides_every_frame_from_deliver_down(
    system_channel: Any, settings: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Message.deliver`` holds the row, whose str is its preview; its caller's frame is the caller's."""

    settings.DEBUG = False
    message = _queued_system_mail(monkeypatch)
    _lost(message)
    with system_context(reason="tests.messaging.system_mail.report"):
        row = Message._base_manager.get(pk=message.pk)
    with _failing(_delivery_reservation), pytest.raises(DatabaseError) as failed:
        row.deliver()
    assert _reported_secret(failed.value, below="deliver") == []


def test_an_error_report_of_a_failing_release_shows_none_of_the_system_mail(
    system_channel: Any, settings: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release task sends a lost system mail again; its frame holds the rows it sends."""

    settings.DEBUG = False
    message = _queued_system_mail(monkeypatch)
    _lost(message)
    with _failing(_delivery_reservation), pytest.raises(DatabaseError) as failed:
        Message.objects.release_held_messages()
    assert _reported_secret(failed.value, below="release_held_messages") == []




def _acknowledgement(sql: str, params: Any) -> bool:
    return sql.startswith(f'UPDATE "{Message._meta.db_table}" ') and "acknowledged_by" in sql


def _retried_reservation(sql: str, params: Any) -> bool:
    return _delivery_reservation(sql, params) and "acknowledged_by" not in sql


@pytest.mark.parametrize(
    ("verb", "status", "statement"),
    [
        pytest.param("retry_delivery", "failed", _retried_reservation, id="retry-failed"),
        pytest.param("acknowledge_delivery", "uncertain", _acknowledgement, id="acknowledge-uncertain"),
    ],
)
def test_an_error_report_of_a_failing_operator_verb_hides_every_frame_from_the_verb_down(
    db: None, settings: Any, monkeypatch: pytest.MonkeyPatch, verb: str, status: str,
    statement: Callable[[str, Any], bool],
) -> None:
    """An operator retries or acknowledges an ordinary mail and a statement fails: nothing shows from the verb down."""

    del db
    settings.DEBUG = False
    settings.MAILERS = {"transport": LOCMEM}
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    desk = make_integration("operator-desk", model=Channel, backend_class="email",
                            config={"from_email": "Desk <desk@example.test>"})
    sent = Message.objects.compose(channel=desk, to=["reader@example.test"], subject=f"Sign in: {SECRET}",
                                   text=f"Body {SECRET}", html=f"<p>{SECRET}</p>", actor=desk.owner, queued=True)
    with system_context(reason="tests.messaging.system_mail.operator"):
        Message._base_manager.filter(pk=sent.pk).update(
            status=status, delivery_possibly_accepted=True, delivery_lease_until=None, delivery_claim=None,
        )
        revision = Message._base_manager.get(pk=sent.pk).revision
    with _failing(statement), pytest.raises(DatabaseError) as failed:
        getattr(sent, verb)(actor=desk.owner, expected_revision=revision)
    assert _reported_secret(failed.value, below=verb) == []


@pytest.mark.parametrize("retry", [True, False], ids=["retry", "acknowledge"])
def test_nobody_retries_or_acknowledges_a_system_mail_whose_delivery_is_uncertain(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch, retry: bool,
) -> None:
    """Both write the message, whose seal admits nobody, administrators included; the release sends a lost one."""

    admin = create_platform_admin("delivery-admin")
    message = _queued_system_mail(monkeypatch)
    with system_context(reason="tests.messaging.system_mail.uncertain"):
        Message._base_manager.filter(pk=message.pk).update(
            status="uncertain", delivery_possibly_accepted=True, delivery_lease_until=None, delivery_claim=None,
        )
        revision = Message._base_manager.get(pk=message.pk).revision
    with pytest.raises(PermissionDenied), transaction.atomic():
        Message.objects.resolve_uncertain_delivery(message, actor=admin, expected_revision=revision, retry=retry)
    with system_context(reason="tests.messaging.system_mail.uncertain"):
        assert Message._base_manager.get(pk=message.pk).status == "uncertain"


class UnconfiguredSystemBackend(SystemChannelBackend):
    """A host's own system backend, bound to the system key, that never has system mail configured."""

    @classmethod
    def system_mail_configured(cls) -> bool:
        return False


def test_a_rebound_system_backend_gives_callers_and_the_writer_one_answer(system_channel: Any, settings: Any) -> None:
    """The registry decides: callers ask the channel manager, never a backend class by name."""

    assert Channel.objects.system_mail_configured()
    settings.ANGEE_CHANNEL_BACKEND_CLASSES = {
        **settings.ANGEE_CHANNEL_BACKEND_CLASSES,
        SYSTEM_CHANNEL_BACKEND: "angee.messaging.tests.test_messaging_system_mail.UnconfiguredSystemBackend",
    }
    assert SystemChannelBackend.system_mail_configured()
    assert not Channel.objects.system_mail_configured()
    with _refused(ValidationError, key="channel", code="OUTBOUND_EMAIL_NOT_CONFIGURED"):
        Message.objects.compose_as_system(reason="tests.system_mail", to=["reader@example.test"], text="Hello.")


@override_settings(MAILERS={"transport": LOCMEM}, DEFAULT_FROM_EMAIL=SENDER)
def test_whether_system_mail_is_configured_and_can_reach_an_address_is_answered_with_no_database() -> None:
    assert Channel.objects.system_mail_configured()
    assert Message.objects.clean_sendable_recipient("Reader <reader@example.test>") == ("Reader", "reader@example.test")
    with pytest.raises(ValidationError) as refused:
        Message.objects.clean_sendable_recipient("jörg@example.test")
    assert [error.code for error in refused.value.error_dict["to"]] == ["cannot_carry"]


def _refusals(call: Any) -> list[tuple[str, str]]:
    try:
        call()
    except ValidationError as error:
        return [(key, item.code) for key, items in error.error_dict.items() for item in items]
    return []


@pytest.mark.parametrize(
    ("entry", "refusal"),
    [
        pytest.param("reader@example.test", None, id="ordinary"),
        pytest.param("jörg@example.test", "cannot_carry", id="local-part-outside-ascii"),
        pytest.param('"a b"@example.test', "invalid", id="quoted-local-part-with-a-space"),
        pytest.param("", "invalid", id="blank"),
    ],
)
def test_system_mail_refuses_exactly_the_recipients_its_recipient_rule_refuses(
    system_channel: Any, entry: str, refusal: str | None,
) -> None:
    """Django's email validator refuses the first odd address and admits the second; system mail's rule decides."""

    expected = [] if refusal is None else [("cc", refusal)]
    assert _refusals(lambda: Message.objects.clean_sendable_recipient(entry, key="cc")) == expected
    assert _refusals(lambda: Message.objects.compose_as_system(
        reason="tests.system_mail", to=["reader@example.test"], cc=[entry], text="Hello.",
    )) == expected


class ReportDeliveryAdmission(DeliveryAdmission):
    key = "test_report"

    @classmethod
    def admit(cls, message, context):
        # Outside the delivery's system scope, and with an evaluator scope of its own for the policy's reads.
        assert not is_sudo() and current_evaluator() is not None
        match context["result"]:
            case "pending":
                raise DeliveryDeferred
            case "revoked":
                raise PermissionDenied("Access was revoked.")


@pytest.fixture
def guarded_mail(system_channel, settings, monkeypatch):
    settings.ANGEE_MESSAGING_DELIVERY_ADMISSION_CLASSES = {
        **settings.ANGEE_MESSAGING_DELIVERY_ADMISSION_CLASSES,
        ReportDeliveryAdmission.key: f"{__name__}.ReportDeliveryAdmission",
    }
    monkeypatch.setattr(
        Message._meta.get_field("delivery_admission_kind"), "choices_enum", impl_choices_enum(DeliveryAdmission),
    )
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)

    def send(result, *, key="report-instance"):
        return Message.objects.compose_as_system(
            reason="tests.messaging.guarded_report", to=["reviewer@example.test"], text="Report.",
            idempotency_key=key,
            delivery_admission=DeliveryAdmissionRef(
                ReportDeliveryAdmission.key, EvidenceReference.of(system_channel), {"result": result},
            ),
        )

    return system_channel, send


def test_guarded_system_mail_reuses_the_message_and_keeps_superseded_history(guarded_mail):
    subject, send = guarded_mail
    first = send("revoked")
    assert send("revoked").pk == first.pk
    assert Message.objects.claim_delivery(first.pk, token=first.external_id) is None
    with system_context(reason="tests.messaging.admission.history"):
        retained = Message.objects.for_delivery_admission(ReportDeliveryAdmission.key, subject=subject).get()
        assert retained.pk == first.pk and retained.delivery_superseded
        assert retained.status == retained.MessageStatus.FAILED
        assert retained.delivery_resolution_error(retry=True)
        assert retained.delivery_admission_ref.context["result"] == "revoked"


def test_guarded_system_mail_defers_without_spending_a_delivery_attempt(guarded_mail):
    _, send = guarded_mail
    pending = send("pending")
    assert Message.objects.claim_delivery(pending.pk, token=pending.external_id) is None
    pending.refresh_from_db()
    assert pending.status == pending.MessageStatus.QUEUED
    assert pending.scheduled_at is not None
    assert pending.delivery_claim is None and pending.delivery_attempts == 0
    assert not pending.delivery_superseded


def test_confirmed_absent_superseded_mail_is_fenced_from_fresh_provider_effect(guarded_mail):
    _, send = guarded_mail
    first = send("readable")
    claimed = Message.objects.claim_delivery(first.pk, token=first.external_id)
    assert claimed is not None
    with pytest.raises(PermissionDenied):
        Message.objects.supersede_delivery(first, reason="tests.messaging.admission.supersede")
    with system_context(reason="tests.messaging.admission.owner"):
        Message.objects.supersede_delivery(first, reason="tests.messaging.admission.supersede")
    first.refresh_from_db()
    assert first.delivery_needs_reconciliation and first.delivery_superseded
    with pytest.raises(ConfirmedDeliveryAbsent) as stopped:
        Message.objects.confirm_delivery_absent(claimed)
    assert stopped.value.status == "failed"
    first.refresh_from_db()
    assert first.delivery_superseded and first.status == first.MessageStatus.FAILED
    assert not first.delivery_needs_reconciliation and first.delivery_claim is None


@pytest.mark.parametrize("settlement", [{"contention": True}, {"error": IntegrationError("Transport refused.")}])
def test_superseded_fresh_claim_accepts_same_claim_proof_of_no_effect(guarded_mail, settlement):
    _, send = guarded_mail
    first = send("readable")
    claimed = Message.objects.claim_delivery(first.pk, token=first.external_id)
    with system_context(reason="tests.messaging.admission.owner"):
        Message.objects.supersede_delivery(first, reason="tests.messaging.admission.supersede")
    assert Message.objects.record_delivery(
        first.pk, token=first.external_id, claim=claimed.delivery_claim, fresh_claim=True, **settlement,
    ) == "failed"
    first.refresh_from_db()
    assert first.delivery_superseded and not first.delivery_needs_reconciliation


def test_the_guard_is_evaluated_after_transport_discovery(guarded_mail, monkeypatch):
    _, send = guarded_mail
    message = send("readable")
    discovered = []

    def check_stored(_channel):
        discovered.append(True)

    def refuse_after_preparation(cls, candidate, context):
        assert discovered
        raise PermissionDenied("Access was revoked during transport preparation.")

    monkeypatch.setattr(Channel, "require_stored_discovery_ready", check_stored)
    monkeypatch.setattr(ReportDeliveryAdmission, "admit", classmethod(refuse_after_preparation))
    assert not deliver_message(message._meta.label_lower, message.pk, message.external_id).get("delivered")
    message.refresh_from_db()
    assert message.delivery_superseded
    assert message.delivery_claim is None


class OpeningTransport(LocmemEmailBackend):
    def __init__(self, *, on_open: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.on_open = on_open

    def open(self) -> None:
        self.on_open()


@pytest.mark.parametrize("possible_prior", [False, True], ids=["fresh", "operator-retry"])
def test_guarded_smtp_rechecks_access_after_open(guarded_mail, settings, mailoutbox, monkeypatch, possible_prior):
    _, send = guarded_mail
    message = send("readable")
    if possible_prior:
        # An operator may retry writable mail. The system channel remains sealed.
        desk = make_integration(
            "guarded-retry-desk", model=Channel, backend_class="email",
            config={"from_email": "Desk <desk@example.test>"},
        )
        with system_context(reason="tests.messaging.guarded_retry_desk"):
            Message._base_manager.filter(pk=message.pk).update(channel=desk)
            message.refresh_from_db()
        claimed = Message.objects.claim_delivery(message.pk, token=message.external_id)
        assert Message.objects.record_delivery(
            message.pk, token=message.external_id, claim=claimed.delivery_claim,
            error=DeliveryUncertain("The earlier SMTP outcome is unknown."),
        ) == "uncertain"
        message.refresh_from_db()
        message.retry_delivery(actor=desk.owner, expected_revision=message.revision)
        message.refresh_from_db()
        assert message.status == message.MessageStatus.QUEUED and message.delivery_needs_reconciliation
    opened = False

    def mark_opened() -> None:
        nonlocal opened
        opened = True

    def refuse_after_open(cls, candidate, context):
        if opened:
            raise PermissionDenied("Access was revoked while opening SMTP.")

    settings.MAILERS = {"transport": {
        "BACKEND": f"{__name__}.OpeningTransport",
        "OPTIONS": {"on_open": mark_opened},
    }}
    monkeypatch.setattr(ReportDeliveryAdmission, "admit", classmethod(refuse_after_open))
    outcome = deliver_message(message._meta.label_lower, message.pk, message.external_id)
    assert opened and not mailoutbox and not outcome["delivered"]
    message.refresh_from_db()
    expected = message.MessageStatus.UNCERTAIN if possible_prior else message.MessageStatus.FAILED
    assert message.delivery_superseded and message.status == expected
    assert message.delivery_needs_reconciliation is possible_prior
