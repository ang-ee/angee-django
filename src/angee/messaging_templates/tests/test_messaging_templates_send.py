"""A message template sent on messaging's system channel: as named system work (``send_as_system``), and as an
administrator's test send (``send_test``)."""

from __future__ import annotations

import ast
import email.policy
import logging
import re
import traceback
from collections.abc import Callable
from contextlib import nullcontext
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils.html import escape
from django.views.debug import ExceptionReporter
from rebac import (
    PermissionDenied,
    actor_context,
    anonymous_actor,
    current_actor,
    is_sudo,
    system_context,
    to_subject_ref,
)
from rebac.backends import backend
from rebac.models import PermissionAuditEvent
from rebac.roles import revoke as revoke_role
from rebac.schema.ast import PermBinOp, PermRef

from angee.base.serialization import canonical_json_sha256
from angee.base.testing.permissions import grant_test_relation as grant
from angee.iam.testing import create_platform_admin, create_user
from angee.jobs.enqueue import celery_app
from angee.messaging.backends import OutboundEmailChannelMissing, OutboundEmailNotConfigured, SystemChannelMissing
from angee.messaging.constants import DELIVER_MESSAGE_TASK
from angee.messaging.managers import ChannelManager, MessageManager
from angee.messaging.tasks import deliver_message
from angee.messaging.testing.fixtures import LOCMEM, SENDER
from angee.messaging.testing.fixtures import install_system_channel as _install
from angee.messaging.testing.fixtures import refused_composition as _refused
from angee.messaging_templates.engine import (
    INVALID_VALUES,
    MESSAGE_TEMPLATE_REFUSED,
    NOT_A_TEMPLATE,
    NOT_EFFECTIVE,
    REFUSAL_SOURCE,
    RENDER_BUDGET_EXCEEDED,
    RENDER_FAILED,
    SEND_CODES,
    SUBJECT_TOO_LONG,
    VALUE_NOT_LINKABLE,
    VALUE_NOT_PRINTED,
    VALUES_TOO_LARGE,
    RefusalSource,
    item_sources,
    refusal_item,
    refusal_sources,
)
from angee.messaging_templates.models import CONTENT_HASH_FIELDS, MessageTemplateQuerySet
from angee.messaging_templates.rendering import validate_must_print
from angee.messaging_templates.testing.faults import failing_filter, failing_render
from angee.messaging_templates.tests.test_messaging_templates import _load
from angee.messaging_templates.tests.test_messaging_templates_render import (
    ANGEE,
    _mail,
    _recording,
    _render,
    _row,
    _unsaved,
)
from angee.messaging_templates.tests.test_messaging_templates_render import kit as kit
from angee.messaging_templates.tests.test_messaging_templates_render import plain as plain
from angee.messaging_templates.walker import TemplateWalker, TemplateWarningCode
from angee.provenance.context import changeset_model
from angee.provenance.contrib.angee.exceptions import CreationKeyConflict
from angee.resources.exceptions import ResourceLoadError

BrandKit = apps.get_model("brandkit", "BrandKit")
Channel = apps.get_model("messaging", "Channel")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
MessageTemplate = apps.get_model("messaging_templates", "MessageTemplate")
Part = apps.get_model("messaging", "Part")
Recipient = apps.get_model("messaging", "Recipient")

ADDRESS = "reader@example.test"
REASON = "tests.messaging_templates.send"
TEST_SEND_REASON = "messaging_templates.message_template.send_test"
"""The reason a test send's system work is audited under."""
GREETING = {"name": "The recipient's name.", "title": "What the mail is about."}
"""The variables of :func:`_greeting`, a template reading a name in its body and a title in its subject."""


def _greeting(**values: Any) -> Any:
    return _mail("Hello {{ name }}.", GREETING, subject="{{ title }} from {{ brand.name }}", **values)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The delivery hand-offs published, recorded and never made."""

    tasks: list[str] = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: tasks.append(name))
    return tasks


@pytest.fixture
def mailing(kit: Any, settings: Any, sent: list[str]) -> None:
    """A transport mailer, a valid default sender and the default kit; no system channel yet."""

    del kit, sent
    settings.MAILERS = {"transport": LOCMEM}
    settings.DEFAULT_FROM_EMAIL = SENDER


@pytest.fixture
def installed(mailing: None) -> Any:
    """The installed system channel, beside :func:`mailing`."""

    del mailing
    return _install()


@pytest.fixture
def system_channel(installed: Any, plain: Any) -> Any:
    """The installed system channel and the minimal layout the templates here sit in."""

    del plain
    return installed


def _send(row: Any, values: dict[str, Any], **arguments: Any) -> Any:
    return MessageTemplate.objects.send_as_system(row, **{"reason": REASON, "to": ADDRESS, "values": values,
                                                          **arguments})


def _stored(message: Any) -> tuple[str, str, str]:
    """The subject, plain text and HTML the message's stored parts carry, as its backend reads them to send."""

    with system_context(reason="tests.messaging_templates.send.read"):
        row: Any = Message._base_manager.select_related("channel").get(pk=message.pk)
        written = row.channel.backend.email_message(row)
    (html,) = [alternative.content for alternative in written.alternatives if alternative.mimetype == "text/html"]
    return written.subject, written.body, html


def _delivered(message: Any) -> EmailMessage:
    """Deliver ``message`` through the in-memory transport as the worker does, and return what it sent, parsed."""

    assert deliver_message(message._meta.label_lower, message.pk, message.external_id)["delivered"]
    return message_from_bytes(mail.outbox[-1].message().as_bytes(), policy=email.policy.default)


def _walks(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record every walk, so a test can say nothing rendered."""

    walked: list[Any] = []
    _recording(monkeypatch, TemplateWalker, "walk", lambda walker, row, rows: walked.append(row))
    return walked


def _audits() -> list[tuple[str, str]]:
    return list(PermissionAuditEvent.objects.order_by("pk").values_list("kind", "reason"))


# ---------- what one call records and sends ----------


def test_each_call_records_one_queued_message_holding_the_render_and_hands_it_off_once(
    system_channel: Any, kit: Any, sent: list[str], django_capture_on_commit_callbacks: Any,
) -> None:
    row = _greeting()
    values = {"name": "Ana", "title": "Welcome"}
    rendered = _render(row, values, kit)
    messages = []
    for calls in (1, 2):
        with django_capture_on_commit_callbacks(execute=True):
            messages.append(_send(row, values))
        assert sent == [DELIVER_MESSAGE_TASK] * calls
    first, second = messages
    assert first.pk != second.pk and first.external_id != second.external_id
    assert first.actor() is None
    with system_context(reason="tests.messaging_templates.send.read"):
        stored = Message._base_manager.get(pk=first.pk)
        recipients = list(Recipient._base_manager.filter(message=stored).values_list("role", "handle__value"))
    assert (stored.channel_id, stored.status, stored.direction, stored.message_type) == (
        system_channel.pk, "queued", "outbound", "email",
    )
    assert recipients == [("to", ADDRESS)]
    assert _stored(first) == (rendered.subject, rendered.plain_text.strip(), rendered.html)  # compose trims text
    assert rendered.subject == "Welcome from Acme"


def test_on_the_wire_it_is_from_the_system_sender_to_the_address_its_text_first_and_its_html_utf8(
    system_channel: Any, kit: Any,
) -> None:
    del system_channel
    row = _mail("¿Qué tal, {{ name }}?", {"name": "The recipient's name."})
    rendered = _render(row, {"name": "Zoë"}, kit)
    wire = _delivered(_send(row, {"name": "Zoë"}))
    assert (str(wire["From"]), str(wire["To"])) == (SENDER, ADDRESS)
    assert wire.get_content_type() == "multipart/alternative"
    text, html = wire.iter_parts()
    assert (text.get_content_type(), html.get_content_type()) == ("text/plain", "text/html")
    assert html.get_content_charset() == "utf-8"
    # MIME ends each part with a line break; compose stores the text trimmed.
    assert (text.get_content(), html.get_content()) == (rendered.plain_text, rendered.html + "\n")


@pytest.mark.parametrize(
    ("title", "subject"),
    [
        pytest.param("=?utf-8?q?=E2=80=AE?=moc.evil", "= ?utf-8?q?=E2=80=AE?=moc.evil", id="encoded-override"),
        pytest.param("=?utf-8?q?=E2=80=AE b", "= ?utf-8?q?=E2=80=AE b", id="unterminated"),
        pytest.param("Hi =?utf-8?q?a=0D=0AX-Injected:_1?=", "Hi = ?utf-8?q?a=0D=0AX-Injected:_1?=", id="encoded-crlf"),
        pytest.param("2+2=?", "2+2=?", id="kept"),
    ],
)
def test_the_wire_subject_is_exactly_the_rendered_one_on_one_line(
    system_channel: Any, kit: Any, title: str, subject: str,
) -> None:
    """A value spelled as an encoded word reaches the wire as written: no override, no line break, no header."""

    del system_channel
    row = _greeting()
    rendered = _render(row, {"name": "Ana", "title": title}, kit)
    message = _send(row, {"name": "Ana", "title": title})
    wire = _delivered(message)
    assert str(wire["Subject"]) == _stored(message)[0] == rendered.subject == f"{subject} from Acme"
    assert "‮" not in str(wire["Subject"]) and "X-Injected" not in wire


def test_rendered_output_is_never_compiled_again(system_channel: Any, kit: Any) -> None:
    del system_channel, kit
    wire = _delivered(_send(_greeting(), {"name": "{{ brand.name }}", "title": "{% if 1 %}x{% endif %}"}))
    text, html = (part.get_content() for part in wire.iter_parts())
    assert "Hello {{ brand.name }}." in text and "Hello {{ brand.name }}." in html
    assert str(wire["Subject"]) == "{% if 1 %}x{% endif %} from Acme"


# ---------- what every mail of a key must print ----------


BASELINE_COLUMNS = (
    "Only an override holds the hash of the shipped default it overrides (baseline_hash), and only a shipped "
    "template states what every mail of its key must print (must_print)."
)
"""The baseline columns' one constraint, in words that name both columns by the row's role."""


def test_only_a_shipped_template_states_what_every_mail_of_its_key_must_print(db: None) -> None:
    """The column is a list of distinct names, a bare string refused rather than read one character at a time; one
    check constraint keeps it empty on every row but a shipped template: an override, a deployment's own row, and a
    shipped layout, block or part."""

    for paths, words in (("link", "as a list of names"), (["link", "link"], "once"), ([""], "as a list of names")):
        with pytest.raises(ValidationError, match=words):
            validate_must_print(paths)
    validate_must_print(["link", "person.first_name"])
    for kind, is_baseline in (("template", False), ("block", True)):
        row = _unsaved(kind, key="tests.must_print", is_baseline=is_baseline, must_print=["link"])
        with system_context(reason="tests.messaging_templates.send.must_print"):
            with pytest.raises(ValidationError, match=re.escape(BASELINE_COLUMNS)):
                row.validate_constraints()
            with pytest.raises(IntegrityError), transaction.atomic():
                row.save()


def test_every_row_of_a_key_is_held_to_the_union_of_its_baselines_read_at_no_further_statement(db: None) -> None:
    """What a key must print is the union of its baselines' in every language, whichever row renders: the row
    ``effective_rows`` chooses carries it from its read's own statement; a row loaded another way reads it once and
    keeps it; a key no baseline declares has none."""

    key, variables = "tests.must_print_union", {"link": "A link.", "code": "A code."}
    _mail("[Go]({{ link }}) {{ code }}", variables, key=key, is_baseline=True, must_print=["link"])
    _mail("[Ir]({{ link }}) {{ code }}", variables, key=key, language="es", is_baseline=True, must_print=["code"])
    override = _mail("[Ir]({{ link }}) {{ code }}", variables, key=key, language="es")
    with system_context(reason="tests.messaging_templates.send.must_print"):
        with CaptureQueriesContext(connection) as unread:
            MessageTemplate.objects.effective_rows(["template"], keys=[key], language="es")
        with CaptureQueriesContext(connection) as read:
            chosen = MessageTemplate.objects.effective("template", key, language="es")
            assert (chosen.pk, chosen.must_print, chosen.key_must_print) == (override.pk, [], ("code", "link"))
    assert len(read.captured_queries) == len(unread.captured_queries)
    loaded = MessageTemplate._base_manager.get(pk=override.pk)
    with CaptureQueriesContext(connection) as once:
        assert loaded.key_must_print == loaded.key_must_print == ("code", "link")
    assert len(once.captured_queries) == 1
    assert MessageTemplate.objects.key_must_print("template", "tests.no_baseline") == ()


def test_the_row_effective_rows_chooses_reads_its_keys_paths_whatever_rows_its_queryset_reads(db: None) -> None:
    """The union is read from every baseline of the key in the read's own statement, not taken from the rows the
    queryset happens to load: one filtered to a language, to deployment rows, or deferring the column reads it whole."""

    key, variables = "tests.must_print_scoped", {"link": "A link.", "code": "A code."}
    _mail("[Go]({{ link }}) {{ code }}", variables, key=key, is_baseline=True, must_print=["link"])
    _mail("[Ir]({{ link }}) {{ code }}", variables, key=key, language="es", is_baseline=True, must_print=["code"])
    override = _mail("Hola, [ir]({{ link }}) {{ code }}.", variables, key=key, language="es")
    with system_context(reason="tests.messaging_templates.send.must_print"):
        rows = MessageTemplate.system_queryset()
        for scoped in (rows, rows.filter(language="es"), rows.filter(is_baseline=False), rows.defer("must_print")):
            with CaptureQueriesContext(connection) as read:
                chosen = scoped.effective_rows(["template"], keys=[key], language="es")[("template", key)]
                assert (chosen.pk, chosen.key_must_print) == (override.pk, ("code", "link"))
            assert [query["sql"].split()[0] for query in read.captured_queries if "rebac_" not in query["sql"]] == [
                "SELECT"]


def test_the_rows_a_walk_names_are_the_ones_a_recipient_in_its_language_reads(db: None) -> None:
    """``named_rows`` picks for a language its own row, else the default language's, else a shipped language's,
    English first and then by code; a language it does not try is not its to choose unless the key has a baseline in
    it."""

    _row("part", "only_german", "de", source="Nur.")
    _row("part", "shipped_french", "fr", source="Livré.", is_baseline=True)
    _row("part", "shipped_french", "de", source="Unser.")
    _row("part", "english", source="Ours.")
    for language in ("it", "fr"):
        _row("part", "two_shipped", language, source="Shipped.", is_baseline=True)
    names = ["parts/only_german", "parts/shipped_french", "parts/english", "parts/two_shipped", "parts/missing"]
    with system_context(reason="tests.messaging_templates.send.named"):
        rows = MessageTemplate.system_queryset()
        picked = {language: {name: row.language for name, row in rows.named_rows(names, language=language).items()}
                  for language in ("de", "fr", "es")}
    assert picked == {
        "de": {"parts/only_german": "de", "parts/shipped_french": "de", "parts/english": "en",
               "parts/two_shipped": "fr"},
        "fr": {"parts/shipped_french": "fr", "parts/english": "en", "parts/two_shipped": "fr"},
        "es": {"parts/shipped_french": "fr", "parts/english": "en", "parts/two_shipped": "fr"},
    }


def test_reloading_a_row_whole_reads_what_its_key_must_print_again(db: None) -> None:
    """The paths a row read, and its row facts, are kept until the row is reloaded whole, as Django keeps a row's
    prefetched relations: a reload that adds a path, which moves the shipped row's hash, is seen by a row read before
    it once ``refresh_from_db`` reloads it, however it was read, its default then updated."""

    key = "tests.must_print_refreshed"
    variables = {"link": "A link.", "code": "A code."}
    baseline = _mail("[Go]({{ link }}) {{ code }}", variables, key=key, is_baseline=True, must_print=["link"])
    override = _mail("[Ir]({{ link }}) {{ code }}", variables, key=key)
    with system_context(reason="tests.messaging_templates.send.must_print"):
        rows = [MessageTemplate._base_manager.get(pk=override.pk),
                MessageTemplate.system_queryset().with_key_must_print().with_row_facts().get(pk=override.pk),
                MessageTemplate.objects.effective("template", key)]
        assert [(row.key_must_print, row.has_updated_default) for row in rows] == [(("link",), False)] * 3
        baseline.must_print = ["code", "link"]
        baseline.save(update_fields=["must_print"])
        assert [row.key_must_print for row in rows] == [("link",)] * 3
        assert rows[1].has_updated_default is False
        for row in rows:
            row.refresh_from_db()
        assert [(row.key_must_print, row.has_updated_default) for row in rows] == [(("code", "link"), True)] * 3


def test_a_save_of_a_stored_row_reads_what_its_key_must_print_with_the_stored_row(
    plain: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An update reads its key's paths with the stored row its clean reads already, so it asks nothing more; an
    insert, which has no stored row, asks once."""

    del plain
    _mail("[Go]({{ link }})", LINKED, key="tests.saved_paths", is_baseline=True, must_print=["link"])
    _mail("[Ir]({{ link }})", LINKED, key="tests.saved_paths", language="es", is_baseline=True, must_print=["link"])
    override = _mail("[Go]({{ link }}) now.", LINKED, key="tests.saved_paths")
    asked: list[str] = []
    _recording(monkeypatch, MessageTemplateQuerySet, "key_must_print", lambda rows, kind, key: asked.append(key))
    with system_context(reason="tests.messaging_templates.send.save"):
        edited = MessageTemplate._base_manager.get(pk=override.pk)
        edited.source = "[Go]({{ link }}) again."
        edited.full_clean()
        edited.save()
        assert asked == []
        inserted = _unsaved(key="tests.saved_paths", language="es", source="[Ir]({{ link }}) ya.", variables=LINKED)
        inserted.full_clean()
        inserted.save()
    assert asked == ["tests.saved_paths"]


def _codes_and_words(error: ValidationError) -> list[tuple[str, str]]:
    """Each item of a save's refusal (keyed by Django under its non-field key) or a send's, by code and words."""

    items = [item for listed in error.error_dict.values() for item in listed] if hasattr(error, "error_dict") else (
        error.error_list)
    return [(str(item.code), item.messages[0]) for item in items]


NOT_PRINTED = [(VALUE_NOT_PRINTED, f"The {body} body does not print link, which this mail is sent for.")
               for body in ("HTML", "plain-text")]
SHIPPED_LAYOUT = {"layout": "tests_shipped"}
"""A shipped template's layout: a baseline walks among the shipped rows alone."""


def _shipped_layout() -> Any:
    return _row("layout", "tests_shipped", is_baseline=True)


def test_a_save_refuses_a_template_that_cannot_print_a_path_its_key_must_print(plain: Any) -> None:
    """The static part, at save, as ``value_not_printed`` (never ``message_template_refused``): a shipped row against
    its own declaration, any other row of the key against the key's; a row that prints it saves, and so does an edit
    of only its name, which walks nothing."""

    del plain
    _shipped_layout()
    _mail("[Sign in]({{ link }})", LINKED, key="tests.save_must", is_baseline=True, must_print=["link"],
          **SHIPPED_LAYOUT)
    rows = (
        _unsaved(key="tests.save_must", source="Hello, and welcome.", variables=LINKED),
        _unsaved(key="tests.save_shipped", source="Hello.", variables=LINKED, is_baseline=True, must_print=["link"],
                 **SHIPPED_LAYOUT),
    )
    with system_context(reason="tests.messaging_templates.send.save"):
        for row in rows:
            with pytest.raises(ValidationError) as refused:
                row.full_clean()
            assert _codes_and_words(refused.value) == NOT_PRINTED, row.key
        printing = _unsaved(key="tests.save_must", source="Hello. [Sign in]({{ link }})", variables=LINKED)
        printing.full_clean()
        printing.save()
        printing.name = "Renamed"
        printing.full_clean()


def test_both_previews_and_the_test_send_are_held_to_what_the_key_must_print_as_a_render_refusal(
    system_channel: Any, sent: list[str],
) -> None:
    """The saved preview of a row whose sample leaves the link out shows no rendering and the render's words; the
    preview of edits that drop the link is the save's refusal; the test send refuses as the real send would."""

    del system_channel
    tester = create_platform_admin("messaging-templates-printing-tester")
    source, variables = "{% if flag %}[Sign in]({{ link }}){% endif %} Hello.", {**LINKED, "flag": "A flag."}
    _mail(source, variables, key="tests.preview_must", is_baseline=True, must_print=["link"])
    row = _mail(source, variables, key="tests.preview_must",
                sample={"link": "https://app.example.test/sign-in/once", "flag": ""})
    hidden = [(TemplateWarningCode.RENDER_ERROR, f"The {body} body of this mail does not show link, which it is sent "
               "for.") for body in ("HTML", "plain-text")]
    with actor_context(tester):
        saved = row.preview()
        patched = row.preview(patch={"source": "Hello."})
    assert (saved.rendered, [(warning.code, warning.detail) for warning in saved.warnings]) == (None, hidden)
    assert (patched.rendered, [(warning.code, warning.detail) for warning in patched.warnings]) == (
        None, [(TemplateWarningCode.SAVE_REFUSED, words) for _, words in NOT_PRINTED])
    with pytest.raises(ValidationError) as refused:
        MessageTemplate.objects.send_test(row, actor=tester)
    assert {item.code for item in refused.value.error_list} == {VALUE_NOT_PRINTED} and sent == []


def test_an_override_that_cannot_print_a_path_a_reload_adds_is_logged_and_never_kept(
    system_channel: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    """A reload adds a path an override's text cannot print: its baseline's hash moves, so the override shows
    "default updated"; the load logs it, naming the row; "Keep override" refuses it, and keeps one that prints it."""

    del system_channel
    admin = create_platform_admin("messaging-templates-printing-keeper")
    _shipped_layout()
    baseline = _mail("[Sign in]({{ link }})", LINKED, key="tests.keep_must", is_baseline=True, **SHIPPED_LAYOUT)
    linkless = _mail("Hello, and welcome.", LINKED, key="tests.keep_must")
    other = _mail("[Sign in]({{ link }})", LINKED, key="tests.keep_must", language="es", is_baseline=True,
                  **SHIPPED_LAYOUT)
    printing = _mail("[Entrar]({{ link }})", LINKED, key="tests.keep_must", language="es")
    assert not linkless.has_updated_default
    with system_context(reason="tests.messaging_templates.send.reload"):
        baseline.must_print = ["link"]
        baseline.save(update_fields=["must_print"])
    linkless = MessageTemplate._base_manager.get(pk=linkless.pk)
    assert linkless.has_updated_default
    with (caplog.at_level(logging.WARNING, logger="angee.messaging_templates.models"),
          system_context(reason="tests.messaging_templates.send.reload")):
        MessageTemplate.after_resource_load([baseline, other], tier="install", source="tests")
    assert [record.getMessage() for record in caplog.records if "cannot print" in record.getMessage()] == [
        "The deployment's message template tests.keep_must (en) cannot print a path its key must print, so every "
        "send of it refuses until fixed: " + " ".join(words for _, words in NOT_PRINTED)]
    with actor_context(admin):
        refusal = MessageTemplate._base_manager.get(pk=linkless.pk).keep_override_refusal()
        kept = MessageTemplate._base_manager.get(pk=printing.pk).keep_override_refusal()
    assert refusal is not None and _codes_and_words(refusal) == NOT_PRINTED and kept is None
    with system_context(reason="tests.messaging_templates.send.keep"), pytest.raises(ValidationError) as unkept:
        MessageTemplate.objects.keep_override(MessageTemplate._base_manager.get(pk=linkless.pk))
    assert _codes_and_words(unkept.value) == NOT_PRINTED
    assert MessageTemplate._base_manager.get(pk=linkless.pk).has_updated_default


def test_a_reload_reports_a_row_of_the_key_that_does_not_render_as_that_and_completes(
    system_channel: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An override of the key that includes a part no longer there is reported as not rendering, by the reload's log
    and by the keep gate, never as not printing the path; a walk failing for a reason nobody foresaw is logged too,
    and neither fails the load."""

    del system_channel
    admin = create_platform_admin("messaging-templates-broken-keeper")
    _shipped_layout()
    baseline = _mail("[Sign in]({{ link }})", LINKED, key="tests.broken_must", is_baseline=True, must_print=["link"],
                     **SHIPPED_LAYOUT)
    broken = _mail('[Sign in]({{ link }})\n\n{% include "parts/tests_gone" only %}', LINKED, key="tests.broken_must")
    with actor_context(admin):
        refusal = MessageTemplate._base_manager.get(pk=broken.pk).keep_override_refusal()
    assert isinstance(refusal, ValidationError) and {item.code for item in refusal.error_list} == {
        MESSAGE_TEMPLATE_REFUSED}
    original = TemplateWalker.judge

    def judge(walker: Any, root: Any, rows: Any) -> Any:
        if root.language == "es":
            raise refusal_item("The message template did not render.", RENDER_FAILED, RefusalSource.UNKNOWN)
        return original(walker, root, rows)

    _mail("[Entrar]({{ link }})", LINKED, key="tests.broken_must", language="es")
    monkeypatch.setattr(TemplateWalker, "judge", judge)
    with (caplog.at_level(logging.WARNING, logger="angee.messaging_templates.models"),
          system_context(reason="tests.messaging_templates.send.reload")):
        MessageTemplate.after_resource_load([baseline], tier="install", source="tests")
    assert [record.getMessage() for record in caplog.records if "deployment's message template" in
            record.getMessage()] == [
        "The deployment's message template tests.broken_must (en) does not render, so every send of it refuses until "
        "fixed: tests.broken_must: no message template parts/tests_gone in en",
        "The deployment's message template tests.broken_must (es) does not render, so every send of it refuses until "
        "fixed: The message template did not render.",
    ]


_SHIPPED_TEMPLATE_HEADERS = [
    "_xref", "kind", "key", "language", "name", "format", "subject", "source", "text_source", "layout", "variables",
    "must_print",
]


def _shipped_template(language: str, source: str, must_print: list[str]) -> tuple[Any, ...]:
    """One resource row of the key ``tests.languages_must``, as a shipped file states it."""

    return (f"languages_must_{language}", "template", "tests.languages_must", language, f"Languages ({language})",
            "markdown", "Hello", source, "", SHIPPED_LAYOUT["layout"], LINKED, must_print)


def test_a_reload_fails_naming_a_shipped_row_that_cannot_print_a_path_its_key_must_print_whichever_loads_last(
    plain: Any,
) -> None:
    """What a key must print is the union of its baselines in every language, stored by this load or an earlier one:
    an English row declaring the link fails a Spanish row of the key that does not print it, loaded together or in
    two loads in either order; the loader's refusal names the file, then the row's template and language."""

    del plain
    _shipped_layout()
    english = _shipped_template("en", "[Sign in]({{ link }})", ["link"])
    spanish = _shipped_template("es", "Hola.", [])
    refusal = "angee.messaging_templates:resources/install/010_messaging_templates.messagetemplate.yaml: " + "; ".join(
        f"tests.languages_must (es): {words}" for _, words in NOT_PRINTED)
    for loads in ([[english, spanish]], [[english], [spanish]], [[spanish], [english]]):
        with transaction.atomic():
            for rows in loads[:-1]:
                _load(*rows, headers=_SHIPPED_TEMPLATE_HEADERS)
            with pytest.raises(ResourceLoadError) as failed:
                _load(*loads[-1], headers=_SHIPPED_TEMPLATE_HEADERS)
            transaction.set_rollback(True)
        assert str(failed.value) == refusal, loads
        assert isinstance(failed.value.__cause__, ValidationError)
        assert _codes_and_words(failed.value.__cause__) == [
            (code, f"tests.languages_must (es): {words}") for code, words in NOT_PRINTED]


def test_the_content_hash_holds_must_print_only_when_the_row_states_a_path(plain: Any) -> None:
    """No row that states no path hashes otherwise than before ``must_print`` was a column; a stated one is
    part of what the row is."""

    del plain
    stating = _mail("[Sign in]({{ link }})", LINKED, key="tests.hash_must", is_baseline=True, must_print=["link"])
    silent = _mail("[Sign in]({{ link }})", LINKED, key="tests.hash_silent", is_baseline=True)
    before = {name: getattr(silent, name) for name in CONTENT_HASH_FIELDS if name != "must_print"}
    assert silent.content_hash == "sha256:" + canonical_json_sha256(before)
    assert stating.content_hash == "sha256:" + canonical_json_sha256({**before, "must_print": ["link"]})


# ---------- what is refused, before anything is written ----------


def test_a_layout_block_or_overridden_default_is_refused_before_anything_renders_or_is_elevated(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del system_channel
    shipped = _greeting(key="tests.shipped", is_baseline=True)
    _greeting(key="tests.shipped")
    with system_context(reason="tests.messaging_templates.send.load"):
        refused = {
            NOT_A_TEMPLATE: [MessageTemplate.objects.get(kind="layout"), _row("block", "card"), _row("part", "end")],
            NOT_EFFECTIVE: [MessageTemplate._base_manager.get(pk=shipped.pk)],
        }
    walked, audits = _walks(monkeypatch), _audits()
    for code, rows in refused.items():
        for row in rows:
            with _refused(ValidationError) as refusal:
                _send(row, {"name": "Ana", "title": "Welcome"})
            assert refusal.value.code == code, row.kind
    assert (walked, _audits()) == ([], audits)


def test_a_render_refusal_reads_no_system_channel_and_leaves_the_bypass_entry_alone(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entering the system context writes its audit row at once; it stays when the render then refuses."""

    del system_channel
    looked_up: list[Any] = []
    _recording(monkeypatch, ChannelManager, "system_channel", lambda manager: looked_up.append(manager))
    row, audits = _greeting(), _audits()
    with _refused(ValidationError) as refusal:
        _send(row, {"title": "Welcome"})
    ((code, message),) = [(item.code, item.message) for item in refusal.value.error_list]
    assert code == INVALID_VALUES and message.startswith("name ")
    assert looked_up == []
    assert _audits() == [*audits, (PermissionAuditEvent.KIND_SUDO_BYPASS, REASON)]


def _paused(channel: Any) -> None:
    with system_context(reason="tests.messaging_templates.send.pause"):
        channel.pause()


@pytest.mark.parametrize(
    ("state", "to", "key", "code", "looked_up"),
    [
        pytest.param(None, "not an address", "to", "invalid", False, id="address"),
        pytest.param(None, "Two <a@example.test>, b@example.test", "to", "invalid", False, id="two-addresses"),
        pytest.param(None, "rëader@example.test", "to", "cannot_carry", False,
                     id="recipient-the-transport-cannot-carry"),
        pytest.param("unconfigured", ADDRESS, "channel", OutboundEmailNotConfigured.code, False, id="unconfigured"),
        pytest.param("invalid sender", ADDRESS, "channel", "invalid", False, id="sender-not-one-address"),
        pytest.param("uncarried sender", ADDRESS, "channel", "cannot_carry", False,
                     id="sender-the-transport-cannot-carry"),
        pytest.param("missing", ADDRESS, "channel", SystemChannelMissing.code, True, id="missing"),
        pytest.param("paused", ADDRESS, "channel", OutboundEmailChannelMissing.code, True, id="paused"),
    ],
)
def test_what_the_system_channel_refuses_comes_back_under_its_argument_with_nothing_written(
    mailing: None, plain: Any, settings: Any, sent: list[str], django_capture_on_commit_callbacks: Any,
    state: str | None, to: str, key: str, code: str, looked_up: bool,
) -> None:
    """Nothing written, and nothing handed to delivery: the on-commit callbacks run, and none was registered.

    In ``compose_as_system``'s own order, after the render: its argument checks and an address the transport cannot
    carry, then system mail not configured, from settings, none of which reads the system channel; then, after the
    lookup's own audit row, the missing channel and a channel not connected. The render's audit row comes first.
    Each is messaging's, keyed: the documented reader of a send's sources reads none from it, and does not fail.
    """

    del mailing, plain
    if state != "missing":
        channel = _install()
        if state == "paused":
            _paused(channel)
    if state == "unconfigured":
        settings.MAILERS = {}
    if state == "uncarried sender":
        settings.DEFAULT_FROM_EMAIL = "Angee <nöreply@example.test>"
    if state == "invalid sender":
        settings.DEFAULT_FROM_EMAIL = "Angee <noreply@example.test>, other@example.test"
    row, audits = _greeting(), _audits()
    with (django_capture_on_commit_callbacks(execute=True) as callbacks,
          _refused(ValidationError, key=key, code=code) as refusal):
        _send(row, {"name": "Ana", "title": "Welcome"}, to=to)
    assert refusal_sources(refusal.value) == frozenset()
    assert (callbacks, sent) == ([], [])
    reasons = [reason for _, reason in _audits()[len(audits):]]
    assert reasons[0] == REASON, reasons
    assert ("messaging.system_channel" in reasons) is looked_up, reasons


LINKED = {"link": "Where the reader signs in."}
UNLINKABLE_HOST = ("link is not a link this mail can carry: its host is neither a domain name of two labels or more,"
                   " the last a name, with an optional port, nor this deployment's public origin.")
LINK = {"link": "https://app.example.test/sign-in/once"}


def _as_shipped(row: Any, paths: list[str]) -> Any:
    """``row`` as the shipped template of its key, declaring ``paths``: what every mail of the key must print. A
    row's flag is written once, so it is written again as the baseline a resource load would write."""

    fields = {name: getattr(row, name) for name in ("kind", "key", "language", *MessageTemplate.edited_fields)}
    with system_context(reason="tests.messaging_templates.send.shipped"):
        row.delete()
        shipped = MessageTemplate(**fields, is_baseline=True, must_print=paths)
        shipped.save()
    return shipped


def test_an_override_that_no_longer_prints_a_path_its_key_must_print_is_refused_with_nothing_sent(
    system_channel: Any, sent: list[str], django_capture_on_commit_callbacks: Any,
) -> None:
    """A deployment's override of a shipped sign-in mail that drops ``{{ link }}`` (and one that drops its
    declaration too) is refused, in both bodies: whatever row renders is held to what its key's shipped row
    declares. The shipped text sends, and so does a deployment's own key, which no shipped row declares."""

    del system_channel
    _mail("Hello. [Sign in]({{ link }})", LINKED, key="tests.signin", is_baseline=True, must_print=["link"])
    override = _mail("Hello, and welcome.", LINKED, key="tests.signin")
    _mail("Hello. [Sign in]({{ link }})", LINKED, key="tests.signin_bare", is_baseline=True, must_print=["link"])
    undeclared = _mail("Hello, and welcome.", {}, key="tests.signin_bare")
    for row, expected in (
        (override, [f"The {body} body does not print link, which this mail is sent for."
                    for body in ("HTML", "plain-text")]),
        (undeclared, ["This message template does not declare link, so neither body prints it."]),
    ):
        with django_capture_on_commit_callbacks(execute=True) as callbacks, _refused(ValidationError) as refusal:
            _send(row, LINK)
        assert [(item.code, item.message) for item in refusal.value.error_list] == [
            (VALUE_NOT_PRINTED, message) for message in expected], row.key
        assert (callbacks, sent) == ([], [])
    own = _mail("Hello, and welcome.", LINKED, key="tests.own_signin")
    assert "sign-in/once" not in _stored(_send(own, LINK))[1]
    shipped = _mail("Hello. [Sign in]({{ link }})", LINKED, key="tests.signin_shipped", is_baseline=True,
                    must_print=["link"])
    subject, text, html = _stored(_send(shipped, LINK))
    assert "https://app.example.test/sign-in/once" in text and "https://app.example.test/sign-in/once" in html


@pytest.mark.parametrize(
    ("make", "must_print", "unprinted"),
    [
        pytest.param(lambda: _mail("[Sign in]({{ link }})", LINKED), ["link"], [], id="both-bodies"),
        pytest.param(
            lambda: _row("template", "tests.html_only", format="html", variables=LINKED,
                         source='<p><a href="{{ link|url }}">Sign in</a></p>', text_source="Sign in."),
            ["link"], ["plain-text"], id="html-body-only",
        ),
        pytest.param(lambda: _mail("{% if link %}Sign in.{% endif %}", LINKED), ["link"], ["HTML", "plain-text"],
                     id="only-tested-is-not-printed"),
        pytest.param(lambda: _mail("{% if link %}[Sign in]({{ link }}){% endif %}", LINKED), ["link"], [],
                     id="printed-under-a-condition"),
        pytest.param(lambda: _mail("Hi {{ person.first_name }}.", {"person.first_name": "A name."}),
                     ["person.first_name"], [], id="a-nested-path"),
        pytest.param(lambda: (_row("part", "signin_line", source="[Sign in]({{ url }})", variables={"url": "Where."}),
                              _mail('{% include "parts/signin_line" with url=link only %}', LINKED))[1],
                     ["link"], [], id="printed-by-an-included-part"),
    ],
)
def test_a_path_its_key_must_print_is_printed_by_each_body_through_any_include(
    system_channel: Any, make: Callable[[], Any], must_print: list[str], unprinted: list[str],
) -> None:
    del system_channel
    row = _as_shipped(make(), must_print)
    values = {"link": "https://app.example.test/sign-in/once", "person": {"first_name": "Ana"}}
    if not unprinted:
        _send(row, {key: value for key, value in values.items() if key in {p.split(".")[0] for p in must_print}})
        return
    with _refused(ValidationError) as refusal:
        _send(row, {"link": values["link"]})
    assert [(item.code, item.message) for item in refusal.value.error_list] == [
        (VALUE_NOT_PRINTED, f"The {body} body does not print {must_print[0]}, which this mail is sent for.")
        for body in unprinted]


SIGN_IN = "https://app.example.test/sign-in#token=a&b"
GATED = {**LINKED, "first_name": "The reader's first name."}
HTML_BODY = "The HTML body of this mail does not show link, which it is sent for."
TEXT_BODY = "The plain-text body of this mail does not show link, which it is sent for."
QUESTION_LIST = {"questions.*.title": "A question's title.", "questions.*.link": "Where it is answered."}


@pytest.mark.parametrize(
    ("make", "values", "must_print", "refusals"),
    [
        pytest.param(lambda: _mail("{% if first_name %}[Sign in]({{ link }}){% endif %}Hello.", GATED),
                     {"link": SIGN_IN, "first_name": ""}, ["link"], [HTML_BODY, TEXT_BODY], id="a-false-condition"),
        pytest.param(lambda: _mail("{% if first_name %}[Sign in]({{ link }}){% endif %}Hello.", GATED),
                     {"link": SIGN_IN, "first_name": "Ana"}, ["link"], [], id="a-true-condition"),
        pytest.param(lambda: _mail("[Sign in]({{ link }})", LINKED), {"link": ""}, ["link"],
                     ["link is empty, and this mail is sent for it."], id="a-blank-value"),
        pytest.param(lambda: _mail("Your code: {{ code }}", {"code": "A code."}), {"code": 123456}, ["code"],
                     ["code is not text, and this mail is sent for its text."], id="a-number"),
        pytest.param(lambda: _mail("Hi {{ name }}.", {"name": "A name."}), {"name": "Tom & 'Jerry' <x>"}, ["name"],
                     [], id="escaped-in-the-html"),
        pytest.param(lambda: _mail("Code {{ code|upper }}.", {"code": "A code."}), {"code": "abc"}, ["code"],
                     ["The HTML body of this mail does not show code, which it is sent for.",
                      "The plain-text body of this mail does not show code, which it is sent for."],
                     id="only-through-another-filter"),
        pytest.param(lambda: _row("template", "tests.subject_link", format="html", variables=LINKED, layout="plain",
                                  subject="Sign in: {{ link }}", source='<p><a href="{{ link|url }}">Sign in</a></p>',
                                  text_source="Sign in at the site."),
                     {"link": SIGN_IN}, ["link"],
                     ["The plain-text body does not print link, which this mail is sent for."],
                     id="the-subject-is-no-body"),
        pytest.param(lambda: _mail("{% for question in questions %}- [{{ question.title }}]({{ question.link }})\n"
                                   "{% endfor %}", QUESTION_LIST),
                     {"questions": []}, ["questions.*.link"], [], id="an-empty-list-passes"),
    ],
)
def test_must_print_holds_a_plain_path_to_what_this_mail_shows_and_a_list_path_to_its_text(
    system_channel: Any, sent: list[str], make: Callable[[], Any], values: dict[str, Any], must_print: list[str],
    refusals: list[str],
) -> None:
    del system_channel
    row = _as_shipped(make(), must_print)
    if not refusals:
        _send(row, values)
        return
    with _refused(ValidationError) as refusal:
        _send(row, values)
    assert [(item.code, item.message) for item in refusal.value.error_list] == [
        (VALUE_NOT_PRINTED, message) for message in refusals]
    assert sent == []


DECISION = "http://localhost:8000/decisions/dec_1"


def _decision(key: str = "tests.decision", **values: Any) -> Any:
    """A mail that exists for one link: a button in the HTML body, the link after its label in the plain text."""

    return _mail("[Open the decision]({{ link }})", LINKED, key=key, **values)


@pytest.mark.parametrize("must_print", [[], ["link"]], ids=["printing-nothing", "printing-the-link"])
def test_a_link_the_mail_cannot_carry_is_refused_before_anything_is_written_not_sent_empty(
    system_channel: Any, sent: list[str], settings: Any, django_capture_on_commit_callbacks: Any, must_print: list[str],
) -> None:
    """A single-label host that is not this deployment's origin: the rule cannot link to it, so the send is refused
    in band, naming the value's path and why, never the host, instead of sending an empty ``href`` and a label with
    nothing after it."""

    del system_channel
    settings.ANGEE_PUBLIC_ORIGIN = "https://app.example.test"
    row = _decision(**({"is_baseline": True, "must_print": must_print} if must_print else {}))
    with django_capture_on_commit_callbacks(execute=True) as callbacks, _refused(ValidationError) as refusal:
        _send(row, {"link": DECISION})
    assert [(item.code, item.message) for item in refusal.value.error_list] == [
        (VALUE_NOT_LINKABLE, UNLINKABLE_HOST),
    ]
    assert (callbacks, sent) == ([], [])


def test_an_optional_link_left_blank_is_sent_as_it_was(system_channel: Any, settings: Any) -> None:
    del system_channel
    settings.ANGEE_PUBLIC_ORIGIN = "https://app.example.test"
    for blank in ("", "   "):
        assert 'href=""' in _stored(_send(_decision(key=f"tests.decision_{len(blank)}"), {"link": blank}))[2]


def test_a_keyed_test_send_whose_sample_the_mail_cannot_link_is_refused_with_no_claim(
    system_channel: Any, settings: Any, sent: list[str],
) -> None:
    del system_channel
    settings.ANGEE_PUBLIC_ORIGIN = "https://app.example.test"
    tester = create_platform_admin("messaging-templates-unlinkable-tester")
    row = _decision(sample={"link": DECISION})
    with pytest.raises(ValidationError) as refusal:
        MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="unlinkable-1")
    assert [item.code for item in refusal.value.error_list] == [VALUE_NOT_LINKABLE]
    assert (_claim("unlinkable-1", tester), Message._base_manager.count(), sent) == (None, 0, [])


def test_the_preview_shows_a_sample_link_the_mail_cannot_carry_as_its_render_error(plain: Any, settings: Any) -> None:
    """As for any sample value the render refuses: no rendering, and one warning with the refusal's words."""

    del plain
    settings.ANGEE_PUBLIC_ORIGIN = "https://app.example.test"
    row = _decision(sample={"link": DECISION})
    with system_context(reason="tests.messaging_templates.send.preview"):
        preview = row.preview()
    assert preview.rendered is None
    assert [(warning.code, warning.detail) for warning in preview.warnings] == [(
        TemplateWarningCode.RENDER_ERROR,
        UNLINKABLE_HOST,
    )]


LINKS = [
    pytest.param("", id="blank"),
    pytest.param("  ", id="white-space"),
    pytest.param("https://app.example.test/decisions/1?tab=a&b=c#top", id="two-labels"),
    pytest.param("https://app.example.test:8443/decisions/1", id="two-labels-port"),
    pytest.param("mailto:someone@example.test", id="mailto"),
    pytest.param(DECISION, id="foreign-single-label"),
    pytest.param("http://10.0.0.1/decisions/1", id="an-address"),
    pytest.param("/decisions/1", id="path-relative"),
    pytest.param("javascript:alert(1)", id="javascript"),
    pytest.param("https://user:secret@app.example.test/", id="user-info"),
    pytest.param("https:///decisions/1", id="no-host"),
    pytest.param("https://app.example.test/" + "a" * 2_048, id="too-long"),
]


@pytest.mark.parametrize("value", LINKS)
def test_the_public_link_check_answers_as_the_render_does(plain: Any, settings: Any, value: str) -> None:
    """The check a caller asks before a run gives the link the render prints, or exactly the render's refusal."""

    del plain
    settings.ANGEE_PUBLIC_ORIGIN = "https://app.example.test"
    row = _decision(key="tests.decision_check")
    try:
        link, expected = MessageTemplate.objects.clean_link(value), None
    except ValidationError as refusal:
        link, expected = None, [(item.code, item.message) for item in refusal.error_list]
    with system_context(reason="tests.messaging_templates.send.check"):
        if expected is not None:
            with pytest.raises(ValidationError) as rendered_refusal:
                row.render({"link": value})
            assert [(item.code, item.message) for item in rendered_refusal.value.error_list] == expected
            assert [code for code, _ in expected] == [VALUE_NOT_LINKABLE]
            return
        rendered = row.render({"link": value})
    assert link is not None
    assert f'href="{escape(link)}"' in rendered.html and f"Open the decision ({link})" in rendered.plain_text


@pytest.mark.parametrize(
    ("origin", "debug", "value", "linked"),
    [
        pytest.param("https://localhost:8000", False, "https://localhost:8000/decisions/1", True, id="own-https-port"),
        pytest.param("http://localhost:8000", True, DECISION, True, id="own-http-in-debug"),
        pytest.param("http://LocalHost:8000/", True, DECISION, True, id="own-spelled-otherwise"),
        pytest.param("http://127.0.0.1:8000", True, "http://127.0.0.1:8000/decisions/1", True, id="own-address"),
        pytest.param("http://[::1]:8000", True, "http://[::1]:8000/decisions/1", True, id="own-ipv6-address"),
        pytest.param("https://app.example.test", False, "https://app.example.test/d", True, id="two-labels"),
        pytest.param("http://localhost:8000", False, DECISION, False, id="http-origin-outside-debug"),
        pytest.param("http://localhost:8000", True, "http://localhost:8001/decisions/1", False, id="another-port"),
        pytest.param("http://localhost:8000", True, "https://localhost:8000/decisions/1", False, id="another-scheme"),
        pytest.param("http://localhost:8000", True, "http://intranet/decisions/1", False, id="a-foreign-host"),
        pytest.param("http://127.0.0.1:8000", True, "http://10.0.0.1/decisions/1", False, id="a-foreign-address"),
        pytest.param("", False, DECISION, False, id="no-origin"),
    ],
)
def test_the_deployments_own_public_origin_is_linked_in_both_bodies_and_no_other_single_label_host(
    system_channel: Any, settings: Any, origin: str, debug: bool, value: str, linked: bool,
) -> None:
    """The link rule asks base for the deployment's origin: whatever host that is, with its port, under the owner's
    own DEBUG rule; the public check answers alike in every case."""

    del system_channel
    settings.ANGEE_PUBLIC_ORIGIN, settings.DEBUG = origin, debug
    row = _decision(key="tests.decision_origin", is_baseline=True, must_print=["link"])
    if not linked:
        with pytest.raises(ValidationError) as checked:
            MessageTemplate.objects.clean_link(value)
        with _refused(ValidationError) as refusal:
            _send(row, {"link": value})
        assert refusal.value.error_list[0].message == checked.value.error_list[0].message
        assert [item.code for item in refusal.value.error_list] == [VALUE_NOT_LINKABLE]
        return
    link = MessageTemplate.objects.clean_link(value)
    subject, text, html = _stored(_send(row, {"link": value}))
    assert link.lower() == value.lower()
    assert f'href="{escape(link)}"' in html and f"Open the decision ({link})" in text


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("http://intranet:8080%23token=SECRET-marker", id="an-encoded-hash"),
        pytest.param("http://intranet:8080%2Ftoken=SECRET-marker", id="an-encoded-slash"),
        pytest.param("http://intranet:8080%3Ftoken=SECRET-marker", id="an-encoded-question-mark"),
        pytest.param("http://intranet;token=SECRET-marker", id="a-semicolon"),
        pytest.param("http://intranet token=SECRET-marker", id="a-space"),
    ],
)
def test_a_refused_link_names_no_part_of_it(plain: Any, settings: Any, value: str) -> None:
    """A refusal's words reach an action's answer, the preview and logs: they name the value's path and why, never a
    part of the link, whatever spelling hides its separator."""

    del plain
    settings.ANGEE_PUBLIC_ORIGIN = "https://app.example.test"
    with pytest.raises(ValidationError) as checked:
        MessageTemplate.objects.clean_link(value)
    with system_context(reason="tests.messaging_templates.send.echo"), pytest.raises(ValidationError) as rendered:
        _decision(key="tests.decision_echo").render({"link": value})
    for refusal in (checked.value, rendered.value):
        assert [item.code for item in refusal.error_list] == [VALUE_NOT_LINKABLE]
        assert all("SECRET-marker" not in item.message for item in refusal.error_list), refusal.messages


CALLERS_OF_THE_RENDER = ["saved preview", "preview of unsaved edits", "test send", "send_as_system"]


def _rendered_or_refused(caller: str, value: str, tester: Any) -> tuple[str, str]:
    """What one caller of the render answers for a sample whose link is ``value``: the link the plain text shows, or
    the refusal's words (a send's refusal, a preview's one warning)."""

    sampled = {"link": value}
    if caller == "preview of unsaved edits":
        row = _decision(key="tests.decision_patched", sample={"link": "https://app.example.test/saved"})
        with actor_context(tester):
            preview = row.preview(patch={"sample": sampled})
    elif caller == "saved preview":
        row = _decision(key="tests.decision_saved", sample=sampled)
        with actor_context(tester):
            preview = row.preview()
    else:
        row = _decision(key=f"tests.decision_{caller.replace(' ', '_')}", sample=sampled)
        try:
            message = (MessageTemplate.objects.send_test(row, actor=tester) if caller == "test send"
                       else _send(row, sampled))
        except ValidationError as refusal:
            return "refused", " ".join(refusal.messages)
        return "rendered", _stored(message)[1]
    if preview.rendered is None:
        assert [warning.code for warning in preview.warnings] == [TemplateWarningCode.RENDER_ERROR] * len(
            preview.warnings)
        return "refused", " ".join(warning.detail for warning in preview.warnings)
    return "rendered", preview.rendered.plain_text


@pytest.mark.parametrize(
    ("value", "outcome", "words"),
    [
        pytest.param("http://intranet:8080/decisions/1", "refused",
                     UNLINKABLE_HOST,
                     id="a-host-the-rule-refuses"),
        pytest.param("https://localhost:8000/decisions/1", "rendered", "https://localhost:8000/decisions/1",
                     id="the-deployments-own-origin"),
        pytest.param("", "rendered", "Open the decision ()", id="a-blank-optional-link"),
    ],
)
def test_every_caller_of_the_render_answers_one_sample_alike(
    system_channel: Any, settings: Any, value: str, outcome: str, words: str,
) -> None:
    """The saved preview, the preview of unsaved edits, the test send and ``send_as_system`` run one render: a link
    the rule would empty is the preview's one ``render_error`` warning and a send's refusal, in the same words; the
    deployment's own origin and a blank optional link render alike."""

    del system_channel
    settings.ANGEE_PUBLIC_ORIGIN = "https://localhost:8000"
    tester = create_platform_admin("messaging-templates-render-callers")
    answers = {caller: _rendered_or_refused(caller, value, tester) for caller in CALLERS_OF_THE_RENDER}
    assert {caller: answer[0] for caller, answer in answers.items()} == dict.fromkeys(CALLERS_OF_THE_RENDER, outcome)
    assert all(words in answer[1] for answer in answers.values()), answers
    if outcome == "refused":
        assert len({answer[1] for answer in answers.values()}) == 1, answers


SECRET = "https://app.example.test/sign-in/SECRET-marker"


def _chained(error: BaseException) -> list[BaseException]:
    """Every exception ``error`` holds as its cause or its context, and theirs in turn: what a report of it prints."""

    chain: list[BaseException] = []
    pending = [error.__cause__, error.__context__]
    while pending:
        linked = pending.pop()
        if linked is not None and all(linked is not seen for seen in chain):
            chain.append(linked)
            pending += [linked.__cause__, linked.__context__]
    return chain


def _leaks(error: BaseException) -> list[tuple[str, str, str]]:
    """Each variable a Django exception report would show holding the marker in any case (an address is stored in
    lower case), outside the test's own frames: the send's, the render's and messaging's system write alike."""

    reporter = ExceptionReporter(None, type(error), error, error.__traceback__)
    return [
        (frame["filename"], frame["function"], name)
        for frame in reporter.get_traceback_frames()
        if "/tests/" not in frame["filename"]
        for name, value in frame["vars"] if "secret-marker" in repr(value).lower()
    ]


@pytest.mark.parametrize("refused", ["not JSON", "a string over the limit"])
@pytest.mark.parametrize("entry", ["send_as_system", "render"])
def test_an_exception_inside_the_render_reports_no_value_of_the_mail(
    system_channel: Any, entry: str, refused: str,
) -> None:
    """A value the render refuses half-way, raised with the credential beside it: before the values are JSON (no
    JSON holds an ``object()``), and after, when the walk's own frames hold the JSON text and its data, which the
    caller's mark of ``values`` alone would not hide."""

    del system_channel
    row = _mail("[Sign in]({{ link }})", LINKED)
    values: dict[str, Any] = {"link": SECRET, "unwritable": object()}
    if refused != "not JSON":
        values = {"link": SECRET, "long": "x" * 10_001}
    with pytest.raises(ValidationError) as raised:
        if entry == "render":
            with system_context(reason="tests.messaging_templates.send.render"):
                row.render(values)
        else:
            _send(row, values)
    assert _leaks(raised.value) == []


def test_an_exception_inside_compose_reports_no_value_or_rendered_text_in_the_sends_frames(
    mailing: None, plain: Any, settings: Any,
) -> None:
    """Rendered, then refused by compose (system mail not configured): the send's own frames hold the values and the
    rendered text, the credential in both."""

    del mailing, plain
    _install()
    settings.MAILERS = {}
    with pytest.raises(ValidationError) as raised:
        _send(_mail("[Sign in]({{ link }})", LINKED), {"link": SECRET})
    assert _leaks(raised.value) == []


def test_a_report_of_the_link_checks_refusal_shows_no_part_of_the_link(settings: Any) -> None:
    """A caller that lets the check's refusal propagate: neither the check's frame nor the rule's below it shows the
    link, and the refusal's own words name no part of it."""

    settings.ANGEE_PUBLIC_ORIGIN = "https://app.example.test"
    with pytest.raises(ValidationError) as raised:
        MessageTemplate.objects.clean_link("http://intranet/decisions?token=SECRET-marker")
    assert _leaks(raised.value) == []
    assert "SECRET-marker" not in str(raised.value)


@pytest.mark.parametrize("entry", ["send_as_system", "send_test"])
def test_an_exception_inside_compose_reports_no_recipient_address(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    """The address a send goes to is a local of the send's frames: a report shows it in none of them. The write
    itself refuses (its sender lookup), so every frame of the send, the shared step's among them, is on the
    traceback."""

    del system_channel

    def refuse(self: Any) -> Any:
        raise ValidationError("The sender lookup refused.")

    monkeypatch.setattr(Channel, "outbound_sender", refuse)
    address = "SECRET-marker@example.test"
    with pytest.raises(ValidationError) as raised:
        if entry == "send_as_system":
            _send(_mail("Hello.", {}, key="tests.addressed"), {}, to=address)
        tester = create_platform_admin("messaging-templates-addressed-tester")
        tester.email = address
        with system_context(reason="tests.messaging_templates.send.address"):
            tester.save(update_fields=["email"])
        MessageTemplate.objects.send_test(_sampled(), actor=tester)
    assert "_render_and_record" in [frame.name for frame in traceback.extract_tb(raised.value.__traceback__)]
    assert _leaks(raised.value) == []


@pytest.mark.parametrize("failure", ["an unknown column", "the save check raising"])
def test_a_failure_out_of_a_preview_of_unsaved_edits_reports_no_sample_or_patch(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """A failure that propagates out of the preview, a caller's column outside the edited ones or an unexpected
    exception from the save's check, with the marker in the saved sample and in the patch: no frame shows it."""

    del system_channel
    tester = create_platform_admin("messaging-templates-preview-reporter")
    row = _decision(key="tests.decision_reported", sample={"link": "https://app.example.test/x?SECRET-marker=saved"})
    patch: dict[str, Any] = {"sample": {"link": "https://app.example.test/x?token=SECRET-marker"}}
    if failure == "an unknown column":
        patch["key"] = "elsewhere"
    else:
        def raising(self: Any, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("The save check failed.")

        monkeypatch.setattr(MessageTemplate, "full_clean", raising)
    with actor_context(tester), pytest.raises((ValueError, RuntimeError)) as raised:
        row.preview(patch=patch)
    assert "preview" in [frame.name for frame in traceback.extract_tb(raised.value.__traceback__)]
    assert _leaks(raised.value) == []


def test_a_failure_after_a_keyed_test_send_wrote_its_message_reports_no_part_of_the_mail(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keyed path holds the written message, whose string form is its preview: a failure after the write, with
    the marker in the sample and so in the body, shows it in no frame from ``send_test`` down."""

    del system_channel
    tester = create_platform_admin("messaging-templates-keyed-reporter")
    row = _greeting(key="tests.keyed_reported", sample={**SAMPLE, "name": "SECRET-marker"})

    def refusing(self: Any, created: Any) -> None:
        raise RuntimeError("The changeset refused the record.")

    monkeypatch.setattr(changeset_model(), "record_created", refusing)
    with pytest.raises(RuntimeError) as raised:
        MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="reported-1")
    frames = [frame.name for frame in traceback.extract_tb(raised.value.__traceback__)]
    assert "send_test" in frames and frames[-1] == "refusing"
    assert _leaks(raised.value) == []


@pytest.mark.parametrize("caller", ["send_as_system", "test send", "preview"])
def test_an_engine_failure_quoting_a_value_logs_the_templates_identity_and_type_and_never_the_value(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, caller: str,
) -> None:
    """An engine exception whose text quotes a value the render was given (a sign-in link): the one error record
    names the template and the exception's type; no record holds the value, in its message, its arguments, its
    exception or its traceback; the refusal the caller gets is as before."""

    del system_channel
    link = "https://app.example.test/sign-in#token=SECRET-marker"
    row = _decision(key="tests.decision_failing", sample={"link": link})
    tester = create_platform_admin("messaging-templates-failing-render")

    with failing_render(RuntimeError(f"engine failed near {link}")), caplog.at_level(logging.DEBUG):
        if caller == "preview":
            with actor_context(tester):
                preview = row.preview()
            refusals = [(warning.code, warning.detail) for warning in preview.warnings]
            assert refusals == [
                (TemplateWarningCode.RENDER_ERROR, "The message template did not render: it raised RuntimeError."),
            ]
        else:
            with pytest.raises(ValidationError) as refusal:
                if caller == "test send":
                    MessageTemplate.objects.send_test(row, actor=tester)
                else:
                    _send(row, {"link": link})
            assert [(item.code, item.message % (item.params or {})) for item in refusal.value.error_list] == [
                (RENDER_FAILED, "The message template did not render: it raised RuntimeError.")]
            assert "SECRET-marker" not in str(refusal.value)
    for record in caplog.records:
        held = (record.getMessage(), repr(record.args), repr(record.exc_info), str(record.exc_text))
        assert all("SECRET-marker" not in text for text in held), record
    named = [record for record in caplog.records if record.name == "angee.messaging_templates.walker"]
    assert [(record.levelno, record.getMessage()) for record in named] == [(
        logging.ERROR,
        "A message template failed to render: the template tests.decision_failing in en raised RuntimeError.",
    )]


@pytest.mark.parametrize("raised", [
    "listed", "keyed", "mixed listed", "mixed keyed", "a source that is no RefusalSource", "an unhashable source",
])
def test_a_validation_error_a_filter_raises_is_refused_as_render_failed_and_leaves_no_trace_of_its_words(
    system_channel: Any, caplog: pytest.LogCaptureFixture, raised: str,
) -> None:
    """A ``ValidationError`` raised inside the render whose items do not all carry a source, its words and
    ``params`` holding a value (as Django's validators do): with none, listed or keyed; mixed with one item of this
    addon's, listed or keyed; and with a ``source`` param that is no ``RefusalSource`` or cannot be hashed. Through
    ``send_as_system``, the test send and both previews it is ``render_failed``, source ``unknown``, with no chain to
    it, its words in no refusal, warning or log record."""

    del system_channel
    tester = create_platform_admin("messaging-templates-validating")
    row = _mail("Hi {{ name|upper }}.", {"name": "A name."}, key="tests.validating")
    row.sample = {"name": MARK}
    inner = ValidationError("upper refused %(value)s.", code="invalid", params={"value": MARK})
    ours = refusal_item("The values are not JSON (TypeError).", INVALID_VALUES, RefusalSource.VALUES)
    error = {
        "listed": inner,
        "keyed": ValidationError({"name": [inner]}),
        "mixed listed": ValidationError([ours, inner]),
        "mixed keyed": ValidationError({"values": [ours], "name": [inner]}),
        "a source that is no RefusalSource": ValidationError(
            "upper refused %(value)s.", code="invalid", params={"value": MARK, REFUSAL_SOURCE: "nobody's"}),
        "an unhashable source": ValidationError(
            "upper refused %(value)s.", code="invalid", params={"value": MARK, REFUSAL_SOURCE: [MARK]}),
    }[raised]
    said = "The message template did not render: it raised ValidationError."
    with failing_filter("upper", error), caplog.at_level(logging.DEBUG):
        for caller in ("send_as_system", "test send", "preview", "preview of unsaved edits"):
            if caller.startswith("preview"):
                with actor_context(tester):
                    preview = row.preview(patch=None if caller == "preview" else {"sample": {"name": MARK}})
                assert preview.rendered is None, caller
                assert [(warning.code, warning.detail) for warning in preview.warnings] == [
                    (TemplateWarningCode.RENDER_ERROR, said)], caller
                continue
            with pytest.raises(ValidationError) as refusal:
                if caller == "test send":
                    MessageTemplate.objects.send_test(row, actor=tester)
                else:
                    _send(row, {"name": MARK})
            assert [(item.code, item.params[REFUSAL_SOURCE], item.messages[0])
                    for item in refusal.value.error_list] == [(RENDER_FAILED, RefusalSource.UNKNOWN, said)], caller
            assert refusal_sources(refusal.value) == {RefusalSource.UNKNOWN}, caller
            assert _chained(refusal.value) == [], caller
            held = [str(refusal.value), repr(refusal.value), repr(refusal.value.args),
                    "".join(traceback.format_exception(refusal.value))]
            assert all(MARK not in text for text in held), caller
    for record in caplog.records:
        held = (record.getMessage(), repr(record.args), repr(record.exc_info), str(record.exc_text))
        assert all(MARK not in text for text in held), record
    named = [record.getMessage() for record in caplog.records if record.name == "angee.messaging_templates.walker"]
    assert named == ["A message template failed to render: the template tests.validating in en raised "
                     "ValidationError."] * 4


SEND_SITES = sorted([
    # (module, function, code, source): the per-site table; a site whose fault changes fails here.
    ("engine.py", "check", "RENDER_BUDGET_EXCEEDED", "VALUES"),  # loops and includes over these values
    ("engine.py", "clean_link", "VALUE_NOT_LINKABLE", "VALUES"),
    ("walker.py", "refused", "RENDER_FAILED", "UNKNOWN"),  # refusals_only's, after the block: nothing names whose fault
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # not an object
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # not JSON
    ("walker.py", "prepare", "VALUES_TOO_LARGE", "VALUES"),
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # a lone surrogate
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # a long string or a reserved name
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # aggregate list size
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # a value of the wrong shape, and with it
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # a path the row's text requires, null for this item
    ("walker.py", "prepare", "INVALID_VALUES", "TEMPLATE"),  # a path the row's text requires, the values never set
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # a number a float does not hold
    ("walker.py", "prepare", "VALUE_NOT_LINKABLE", "VALUES"),
    ("walker.py", "prepare", "INVALID_VALUES", "VALUES"),  # not a date; a moment the zone cannot hold
    ("walker.py", "prepare", "INVALID_VALUES", "TEMPLATE"),  # a date format that cannot print it
    ("walker.py", "print_refusal", "VALUE_NOT_PRINTED", "TEMPLATE"),  # the text does not print the path
    ("walker.py", "render", "VALUE_NOT_PRINTED", "VALUES"),  # blank, or not text
    ("walker.py", "render", "VALUE_NOT_PRINTED", "TEMPLATE"),  # this mail's body does not show it
    ("walker.py", "_one_line", "SUBJECT_TOO_LONG", "VALUES"),  # the subject these values render
    ("walker.py", "walk", "MESSAGE_TEMPLATE_REFUSED", "TEMPLATE"),
    ("models.py", "send_refusal", "NOT_A_TEMPLATE", "TEMPLATE"),
    ("models.py", "send_refusal", "NOT_EFFECTIVE", "TEMPLATE"),
    ("models.py", "_brand_kit", "NO_BRAND_KIT", "DEPLOYMENT"),
])


def _send_sites(module: str, tree: ast.AST) -> tuple[list[tuple[str, str, str, str]], list[str]]:
    """The (module, function, code, source) of each refusal ``tree`` makes through ``refusal_item`` or ``_refused``,
    and every other call that names a send code, by its constant (or a module's, ``engine.INVALID_VALUES``) or its
    string, as ``code=`` or as a positional argument (``ValidationError(message, code)``): a refusal made around the
    one way. It does not follow a code through a second name, ``**{"code": ...}`` or ``.code`` set after the fact."""

    sites: list[tuple[str, str, str, str]] = []
    stray: list[str] = []
    send_codes = {name for _, _, name, _ in SEND_SITES}

    def is_send_code(node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in send_codes
        if isinstance(node, ast.Attribute):
            return node.attr in send_codes
        return isinstance(node, ast.Constant) and node.value in SEND_CODES

    def source_of(node: ast.expr) -> str:
        assert isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name), ast.unparse(node)
        assert node.value.id == "RefusalSource", ast.unparse(node)
        return node.attr

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef):
            if node.name in {"refusal_item", "_refused"}:
                return
            function = node.name
        callee = node.func.id if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) else None
        if isinstance(node, ast.Call) and callee == "refusal_item":
            code = node.args[1]
            assert isinstance(code, ast.Name), ast.unparse(node)
            sites.append((module, function, code.id, source_of(node.args[2])))
        elif isinstance(node, ast.Call) and callee == "_refused":
            code = node.args[0]
            assert isinstance(code, ast.Name), ast.unparse(node)
            for group in node.args[1:]:
                assert isinstance(group, ast.Tuple), ast.unparse(node)
                sites.append((module, function, code.id, source_of(group.elts[1])))
        elif isinstance(node, ast.Call):  # any other call, through a name or an attribute
            named = [*node.args, *(keyword.value for keyword in node.keywords if keyword.arg == "code")]
            stray.extend(f"{module}:{node.lineno} {ast.unparse(node)}" for value in named if is_send_code(value))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "<module>")
    return sites, stray


def test_every_refusal_a_send_makes_names_its_code_and_its_source_as_the_table_says() -> None:
    """Every send refusal is made through ``refusal_item`` (or ``_refused``) with an engine constant for its code and
    a ``RefusalSource`` member for its source, set at the site: the per-site table is exact, ``SEND_CODES`` and the
    sources are exactly what the sites use, and no call in a production module names a send code any other way."""

    from angee.messaging_templates import engine as engine_module

    addon = Path(engine_module.__file__).parent
    found: list[tuple[str, str, str, str]] = []
    stray: list[str] = []
    for path in sorted(addon.rglob("*.py")):
        if path.is_relative_to(addon / "tests"):
            continue
        sites, strays = _send_sites(path.name, ast.parse(path.read_text()))
        found += sites
        stray += strays
    assert sorted(found) == SEND_SITES
    assert stray == []
    assert {getattr(engine_module, code) for _, _, code, _ in found} == SEND_CODES
    assert {source for _, _, _, source in found} == {member.name for member in RefusalSource}


def test_the_reader_of_a_refusals_sources_reads_listed_and_keyed_items_and_none_from_messagings() -> None:
    """``refusal_sources`` reads a refusal as a sender holds it: listed, as the send raises it; keyed, as a caller's
    own form may file it under its field; one bare item; and messaging's keyed refusals, whose items carry no source,
    and a plain one with no ``params``, read as nothing rather than failing."""

    values = refusal_item("The values are not JSON (TypeError).", INVALID_VALUES, RefusalSource.VALUES)
    template = refusal_item("A row is refused.", MESSAGE_TEMPLATE_REFUSED, RefusalSource.TEMPLATE)
    assert refusal_sources(ValidationError([values, template])) == {RefusalSource.VALUES, RefusalSource.TEMPLATE}
    assert refusal_sources(ValidationError({"values": [values], "row": [template]})) == {"values", "template"}
    assert refusal_sources(values) == {RefusalSource.VALUES}
    assert refusal_sources(ValidationError({"to": ValidationError("Not one address.", code="invalid")})) == set()
    assert refusal_sources(ValidationError("A refusal of someone else's.")) == frozenset()
    foreign = ValidationError("Not ours.", code="invalid")
    nobodys = ValidationError("Not ours.", code="invalid", params={REFUSAL_SOURCE: "nobody's"})
    unhashable = ValidationError("Not ours.", code="invalid", params={REFUSAL_SOURCE: ["values"]})
    assert refusal_sources(ValidationError([values, foreign])) == {RefusalSource.VALUES}  # the sourced items alone
    assert refusal_sources(ValidationError([nobodys, unhashable])) == frozenset()  # skipped, never raised
    assert item_sources(ValidationError({"a": [values], "b": [foreign, nobodys, unhashable]})) == [
        RefusalSource.VALUES, None, None, None]


MARK = "SECRET-marker"
VALUE_CASES = [
    # (id, source, variables, values, must_print, the (code, source) each caller is refused with)
    ("not-an-object", "Hi {{ name }}.", {"name": "A name."}, [MARK], [], {(INVALID_VALUES, "values")}),
    ("not-json", "Hi {{ name }}.", {"name": "A name."}, {"name": MARK, "other": type(MARK, (), {})()}, [],
     {(INVALID_VALUES, "values")}),  # the encoder's TypeError names the object's class: the marker
    ("too-large", "Hi {{ name }}.", {"name": "A name."}, {"name": MARK + "x" * 60_000}, [],
     {(VALUES_TOO_LARGE, "values")}),
    ("a-lone-surrogate", "Hi {{ name }}.", {"name": "A name."}, {"name": MARK + "\ud800"}, [],
     {(INVALID_VALUES, "values")}),
    ("a-string-too-long", "Hi {{ name }}.", {"name": "A name."}, {"name": MARK + "x" * 10_001}, [],
     {(INVALID_VALUES, "values")}),
    ("a-key-name-at-the-root", "Hi {{ name }}.", {"name": "A name."}, {"name": "Ana", MARK: "x" * 10_001}, [],
     {(INVALID_VALUES, "values")}),
    ("a-key-name-nested", "Hi {{ person.first_name }}.", {"person.first_name": "A name."},
     {"person": {"first_name": "Ana", MARK: "x" * 10_001}}, [], {(INVALID_VALUES, "values")}),
    ("a-key-name-in-a-list", "{% for item in items %}{{ item.name }}{% endfor %}", {"items.*.name": "A name."},
     {"items": [{"name": "Ana", MARK: "x" * 10_001}]}, [], {(INVALID_VALUES, "values")}),
    ("the-wrong-shape", "Hi {{ person.first_name }}.", {"person.first_name": "A name."}, {"person": MARK}, [],
     {(INVALID_VALUES, "values")}),
    ("a-required-path", "Hi {{ name }}.{% if other %} {{ other }}{% endif %}", {"name": "A name.", "other": "More."},
     {"other": MARK}, [], {(INVALID_VALUES, "template")}),
    ("a-required-path-null", "Hi {{ name }}.{% if other %} {{ other }}{% endif %}",
     {"name": "A name.", "other": "More."}, {"name": None, "other": MARK}, [], {(INVALID_VALUES, "values")}),
    ("not-a-link", "[Go]({{ link }})", {"link": "A link."}, {"link": f"http://{MARK}/x"}, [],
     {(VALUE_NOT_LINKABLE, "values")}),
    ("not-a-date", "On {{ when|date }}.", {"when": "A date."}, {"when": MARK}, [], {(INVALID_VALUES, "values")}),
    ("a-date-format", 'On {{ when|date:"DATETIME_FORMAT" }}. {{ note }}', {"when": "A date.", "note": "A note."},
     {"when": "2026-11-24", "note": MARK}, [], {(INVALID_VALUES, "template")}),
    ("a-blank-value-its-key-must-print", "[Go]({{ link }}) {{ note }}", {"link": "A link.", "note": "A note."},
     {"link": "", "note": MARK}, ["link"], {(VALUE_NOT_PRINTED, "values")}),
    ("a-hidden-value-its-key-must-print", "{% if flag %}[Go]({{ link }}){% endif %} {{ note }}",
     {"link": "A link.", "flag": "A flag.", "note": "A note."},
     {"link": f"https://app.example.test/{MARK}", "flag": "", "note": MARK}, ["link"],
     {(VALUE_NOT_PRINTED, "template")}),
    ("a-subject-too-long", "Hi.", {"name": "A name."}, {"name": MARK * 100}, [], {(SUBJECT_TOO_LONG, "values")}),
    ("the-budget", "{% for i in items %}{% for j in items %}{{ name }}{% endfor %}{% endfor %}",
     {"items.*": "Items.", "name": "A name."}, {"items": ["a"] * 20, "name": MARK + "x" * 2_000}, [],
     {(RENDER_BUDGET_EXCEEDED, "values")}),
    ("a-failing-filter", "Hi {{ name|upper }}.", {"name": "A name."}, {"name": MARK}, [],
     {(RENDER_FAILED, "unknown")}),
]


@pytest.mark.parametrize(("source", "variables", "values", "must_print", "expected"),
                         [pytest.param(*case[1:], id=case[0]) for case in VALUE_CASES])
def test_no_refusal_quotes_a_value_and_each_names_its_source_through_every_caller(
    system_channel: Any, source: str, variables: dict[str, str], values: Any, must_print: list[str],
    expected: set[tuple[str, str]],
) -> None:
    """For each refusal a value can cause, a marker in the values, or in a key of them the row does not declare, is
    in no refusal's message, ``params``, ``args``, string form or printed traceback, through ``send_as_system``, the
    test send and the preview (an administrator's sample, in its warnings); the refusal holds no exception as its cause
    or its context, so a caller that logs it with its traceback prints none (the filter's error and the encoder's
    quote the marker; a lone surrogate's ``UnicodeEncodeError`` holds the whole text); each item names the source the
    per-site table gives, and ``refusal_sources`` reads exactly those."""

    del system_channel
    tester = create_platform_admin("messaging-templates-quoting")
    subject = "{{ name }}" if source == "Hi." else "A subject"
    row = _mail(source, variables, key="tests.quoting", subject=subject,
                **({"is_baseline": True, "must_print": must_print} if must_print else {}))
    row.sample = values
    callers = ["send_as_system", "test send", "preview"]
    with failing_filter("upper", RuntimeError(f"failed near {MARK}")):
        for caller in callers:
            if caller == "preview":
                with actor_context(tester):
                    preview = row.preview()
                assert preview.rendered is None, caller
                assert all(MARK not in warning.detail for warning in preview.warnings), (caller, preview.warnings)
                continue
            with pytest.raises(ValidationError) as refusal:
                if caller == "test send":
                    MessageTemplate.objects.send_test(row, actor=tester)
                else:
                    _send(row, values)
            items = refusal.value.error_list
            assert {(item.code, (item.params or {})[REFUSAL_SOURCE]) for item in items} == expected, caller
            assert refusal_sources(refusal.value) == {source for _, source in expected}, caller
            assert _chained(refusal.value) == [], (caller, _chained(refusal.value))
            held = [str(refusal.value), repr(refusal.value), repr(refusal.value.args), *refusal.value.messages,
                    *(repr(item.params) for item in items), "".join(traceback.format_exception(refusal.value))]
            assert all(MARK not in text for text in held), (caller, held)


def test_a_blank_reason_is_refused_before_anything_is_read(system_channel: Any) -> None:
    del system_channel
    row = _greeting()
    for reason in ("", "   "):
        with CaptureQueriesContext(connection) as queries, pytest.raises(ValueError, match="named reason"):
            _send(row, {"name": "Ana", "title": "Welcome"}, reason=reason)
        assert queries.captured_queries == []


# ---------- under which context it renders and records ----------


@pytest.mark.parametrize("caller", ["no actor", "anonymous"])
def test_without_a_signed_in_caller_the_documented_recipe_renders_and_records_under_one_reason(
    system_channel: Any, caller: str,
) -> None:
    """No actor, or the anonymous subject an unauthenticated request carries: the render still reads every row.

    The recipe the verb documents, run as written: the lookup inside the caller's own named work, then the send,
    so the template rows are elevated under the caller's reason alone, never the library's own.
    """

    del system_channel
    key, audits = _greeting().key, _audits()
    with nullcontext() if caller == "no actor" else actor_context(anonymous_actor()):
        with system_context(reason=REASON):
            row = MessageTemplate.objects.effective("template", key, person=None)
        assert (current_actor() is None) is (caller == "no actor")
        message = _send(row, {"name": "Ana", "title": "Welcome"})
    assert _stored(message)[0] == "Welcome from Acme"
    with system_context(reason="tests.messaging_templates.send.read"):
        assert Message._base_manager.get(pk=message.pk).created_by_id is None
    written = _audits()[len(audits):]
    assert written[:2] == [(PermissionAuditEvent.KIND_SUDO_BYPASS, REASON)] * 2
    assert not any(reason.startswith("messaging_templates.") for _, reason in written), written


def test_a_signed_in_caller_is_the_creator_of_what_it_causes_and_reads_none_of_it(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bypass is the render's alone: the message is recorded in the caller's context, which reads nothing."""

    del system_channel
    member = create_user("messaging-templates-send-cause")
    row = _loaded(member)
    elevated: list[bool] = []
    _recording(monkeypatch, MessageManager, "compose_as_system", lambda manager, **values: elevated.append(is_sudo()))
    with actor_context(member):
        message = _send(row, {"name": "Ana", "title": "Welcome"}, to="new-reader@example.test")
    assert elevated == [False]
    with system_context(reason="tests.messaging_templates.send.read"):
        stored: Any = Message._base_manager.select_related("thread").get(pk=message.pk)
        parts = list(Part._base_manager.filter(message=stored))
        recipients = list(Recipient._base_manager.filter(message=stored))
        handle = Handle._base_manager.get(value="new-reader@example.test")
    assert (stored.created_by_id, stored.thread.created_by_id, handle.created_by_id) == (member.pk, member.pk, None)
    targets: list[Any] = [stored, stored.thread, *parts, *recipients, handle]
    for target in targets:
        assert not target.with_actor(member).has_access("read"), target


def _loaded(reader: Any) -> Any:
    """The greeting template as ``reader`` loads it: through its own scope, which redacts the sample."""

    key = _greeting().key
    return MessageTemplate.objects.with_actor(reader).get(kind="template", key=key)


def test_a_row_any_reader_loaded_sends_what_the_system_loaded_row_sends(system_channel: Any) -> None:
    del system_channel
    member = create_user("messaging-templates-send-loader")
    by_member = _loaded(member)
    assert by_member.sample is None
    with system_context(reason="tests.messaging_templates.send.load"):
        by_system = MessageTemplate.system_queryset().get(pk=by_member.pk)
    values = {"name": "Ana", "title": "Welcome"}
    assert _stored(_send(by_member, values)) == _stored(_send(by_system, values))


def test_a_named_kit_is_the_mails_brand(system_channel: Any) -> None:
    del system_channel
    with system_context(reason="tests.messaging_templates.send.kit"):
        other = BrandKit.objects.create(**{**ANGEE, "name": "Other", "is_default": False})
    assert _stored(_send(_greeting(), {"name": "Ana", "title": "Welcome"}, kit=other))[0] == "Welcome from Other"


def test_it_renders_in_the_rows_language_and_the_projects_time_zone(system_channel: Any) -> None:
    del system_channel
    _row("part", "close", language="es", source="Hasta pronto.")
    row = _mail(
        'Hola, {{ name }}.\n\nA las {{ when|date:"H:i" }}.\n\n{% include "parts/close" only %}',
        {"name": "El nombre.", "when": "Cuándo."}, language="es",
    )
    with override_settings(TIME_ZONE="Pacific/Auckland"):
        subject, text, html = _stored(_send(row, {"name": "Ana", "when": "2026-11-24T23:30:00+00:00"}))
    assert '<html lang="es" dir="ltr">' in html
    assert text == "Hola, Ana.\n\nA las 12:30.\n\nHasta pronto."


def test_a_send_costs_its_render_compose_as_system_and_one_row_fact_read(system_channel: Any) -> None:
    """The verb repeats nothing: a send to a known address executes the statements of its render, of
    ``compose_as_system`` for the same payload, and the one structural read of the row's side."""

    del system_channel
    row, values, address = _greeting(), {"name": "Ana", "title": "Welcome"}, "known@example.test"
    _send(row, values, to=address)
    with CaptureQueriesContext(connection) as render, system_context(reason=REASON):
        rendered = row.render(values)
    with CaptureQueriesContext(connection) as compose:
        Message.objects.compose_as_system(
            reason=REASON, to=[address], subject=rendered.subject, text=rendered.plain_text, html=rendered.html,
        )
    with CaptureQueriesContext(connection) as send:
        _send(row, values, to=address)
    assert len(send) == len(render) + len(compose) + 1, (len(send), len(render), len(compose))


# ---------- the test send ----------


SAMPLE = {"name": "Ana", "title": "Welcome"}


def _sampled(**values: Any) -> Any:
    """The greeting template whose sample renders."""

    return _greeting(sample=SAMPLE, **values)


def test_an_administrators_test_send_reaches_their_own_handle_marked_as_a_test(system_channel: Any, kit: Any) -> None:
    """Rendered from the sample as named system work, recorded on the system channel with the administrator as who
    caused it, read by administrators."""

    tester = create_platform_admin("messaging-templates-tester", email="Test.Admin@example.test")
    other = create_platform_admin("messaging-templates-other-admin")
    member = create_user("messaging-templates-test-onlooker")
    with system_context(reason="tests.messaging_templates.send.handle"):
        handle = Handle.objects.upsert(platform=Handle.Platform.EMAIL, value="test.admin@example.test")
    row = _sampled()
    rendered = _render(row, SAMPLE, kit)
    audits = _audits()
    message = MessageTemplate.objects.send_test(row, actor=tester)
    assert message.actor() is None
    assert _audits()[len(audits)] == (PermissionAuditEvent.KIND_SUDO_BYPASS, TEST_SEND_REASON)
    with system_context(reason="tests.messaging_templates.send.read"):
        stored: Any = Message._base_manager.select_related("thread").get(pk=message.pk)
        recipients = list(Recipient._base_manager.filter(message=stored).values_list("role", "handle_id"))
    assert (stored.channel_id, stored.status, stored.created_by_id, stored.thread.created_by_id) == (
        system_channel.pk, "queued", tester.pk, tester.pk,
    )
    assert recipients == [("to", handle.pk)]
    assert _stored(message) == ("[Test] Welcome from Acme", rendered.plain_text.strip(), rendered.html)
    assert stored.with_actor(other).has_access("read")
    assert not stored.with_actor(member).has_access("read")


@pytest.mark.parametrize("host", ["installed", "missing", "unconfigured"])
def test_a_non_administrator_learns_nothing_and_causes_no_render_read_or_audit_row(
    mailing: None, plain: Any, settings: Any, monkeypatch: pytest.MonkeyPatch, host: str,
) -> None:
    """A member and the system channel's own replier, on a host with the channel, without it, or without mail.

    ``preview`` is asked before the row's side, so a block or an overridden default is refused the same way.
    """

    del mailing, plain
    member = create_user("messaging-templates-test-member")
    replier = create_user("messaging-templates-test-replier")
    if host != "missing":
        grant(_install(), "replier", replier)
    if host == "unconfigured":
        settings.MAILERS = {}
    shipped = _greeting(key="tests.shipped", is_baseline=True, sample=SAMPLE)
    _greeting(key="tests.shipped", sample=SAMPLE)
    with system_context(reason="tests.messaging_templates.send.load"):
        rows = [_sampled(), _row("block", "card"), MessageTemplate._base_manager.get(pk=shipped.pk)]
    looked_up: list[Any] = []
    _recording(monkeypatch, ChannelManager, "system_channel", lambda manager: looked_up.append(manager))
    walked = _walks(monkeypatch)
    for actor in (member, replier):
        for row in rows:
            for key in (None, f"refused-{row.pk}"):
                audits = _audits()
                with _refused(PermissionDenied):
                    MessageTemplate.objects.send_test(row, actor=actor, idempotency_key=key)
                assert _audits() == audits, (row.kind, key)
                assert key is None or _claim(key, actor) is None, (row.kind, key)
    assert (walked, looked_up) == ([], [])


def test_an_account_with_no_address_writes_nothing_and_a_refused_render_leaves_the_system_works_audit_row(
    system_channel: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The address is refused before the system's work starts; the render is that work, audited at once."""

    del system_channel
    addressless = create_platform_admin("messaging-templates-addressless", email="")
    tester = create_platform_admin("messaging-templates-sample-tester")
    row, unrenderable = _sampled(), _greeting(key="tests.unrenderable", sample={"title": "Welcome"})
    walked, audits = _walks(monkeypatch), _audits()
    with _refused(ValidationError) as refusal:
        MessageTemplate.objects.send_test(row, actor=addressless)
    assert (refusal.value.code, walked, _audits()) == ("no_test_address", [], audits)
    with _refused(ValidationError) as refusal:
        MessageTemplate.objects.send_test(unrenderable, actor=tester)
    assert [item.code for item in refusal.value.error_list] == [INVALID_VALUES]
    assert _audits() == [*audits, (PermissionAuditEvent.KIND_SUDO_BYPASS, TEST_SEND_REASON)]


def _union_terms(expression: Any) -> list[Any]:
    """The terms a permission expression unions: a fragment only ever widens a permission into such a union."""

    if isinstance(expression, PermBinOp) and expression.op == "+":
        return [*_union_terms(expression.left), *_union_terms(expression.right)]
    return [expression]


def test_every_signed_in_reader_reads_every_template_and_kit_in_the_composed_schema(db: None) -> None:
    """The condition the test send's elevated render rests on: it reads nothing its administrator's preview does not.

    In the schema the session synchronised, ``read`` on both definitions holds the owner's ``authenticated`` (widened
    only), the template's one ``read__`` gate is ``read__sample`` (which no render of an included row reads) and the
    kit has none.
    """

    del db
    definitions = {
        definition.resource_type: {permission.name: permission for permission in definition.permissions}
        for definition in backend().schema().definitions
        if definition.resource_type in ("messaging_templates/message_template", "brandkit/brand_kit")
    }
    expected = {"messaging_templates/message_template": ["read__sample"], "brandkit/brand_kit": []}
    for resource_type, gates in expected.items():
        permissions = definitions[resource_type]
        assert PermRef(name="authenticated") in _union_terms(permissions["read"].expression), resource_type
        assert sorted(name for name in permissions if name.startswith("read__")) == gates, resource_type


def test_a_signed_in_user_with_no_grant_reads_every_template_row_and_every_kit(kit: Any) -> None:
    """The same condition, at the rows: shipped defaults, overrides, own rows of every kind, a kit that is not the
    default."""

    del kit
    outsider = create_user("messaging-templates-send-outsider")
    _row("layout", "plain", is_baseline=True)
    _row("layout", "plain")
    _sampled()
    _row("block", "card")
    _row("part", "end", language="es")
    with system_context(reason="tests.messaging_templates.send.kit"):
        BrandKit.objects.create(**{**ANGEE, "name": "Other", "is_default": False})
    for model in (MessageTemplate, BrandKit):
        assert model.objects.with_actor(outsider).count() == model._base_manager.count() > 1, model


def _claim(key: str, actor: Any) -> Any:
    """The changeset that claims ``key`` for ``actor``'s test sends, or ``None``."""

    scope = f"messaging_templates.message_template.send_test:{to_subject_ref(actor)}"
    return changeset_model()._base_manager.filter(scope=scope, key=key).first()


def test_a_keyed_test_send_replays_its_one_message_and_another_request_under_the_key_conflicts(
    system_channel: Any, sent: list[str], django_capture_on_commit_callbacks: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry after a lost answer is one mail; the key names one request (the row and the kit) for one actor."""

    del system_channel
    tester = create_platform_admin("messaging-templates-retrier")
    colleague = create_platform_admin("messaging-templates-retrier-colleague")
    row, other = _sampled(), _sampled(key="tests.other")
    with system_context(reason="tests.messaging_templates.send.kit"):
        named = BrandKit.objects.create(**{**ANGEE, "name": "Other", "is_default": False})
    with django_capture_on_commit_callbacks(execute=True):
        first = MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="retry-1")
    claim = _claim("retry-1", tester)
    assert (claim.created_row, claim.actor_ref, sent) == (first, str(to_subject_ref(tester)), [DELIVER_MESSAGE_TASK])
    walked, messages = _walks(monkeypatch), Message._base_manager.count()
    with django_capture_on_commit_callbacks(execute=True):
        again = MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="retry-1")
    assert (again.pk, walked, Message._base_manager.count(), sent) == (first.pk, [], messages, [DELIVER_MESSAGE_TASK])
    with pytest.raises(CreationKeyConflict):
        MessageTemplate.objects.send_test(other, actor=tester, idempotency_key="retry-1")
    with pytest.raises(CreationKeyConflict):
        MessageTemplate.objects.send_test(row, actor=tester, kit=named, idempotency_key="retry-1")
    assert Message._base_manager.count() == messages
    theirs = MessageTemplate.objects.send_test(row, actor=colleague, idempotency_key="retry-1")
    assert theirs.pk != first.pk
    # The gate comes before the claim: a former administrator's retry of the very same press is refused.
    with system_context(reason="tests.messaging_templates.send.demote"):
        revoke_role(actor=tester, role="angee/role:admin")
    with _refused(PermissionDenied):
        MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="retry-1")


def test_a_key_names_one_press_so_an_edit_of_the_rows_text_or_sample_is_another_request(system_channel: Any) -> None:
    """A reused key after an edit conflicts instead of replaying the first, now stale, mail."""

    del system_channel
    tester = create_platform_admin("messaging-templates-edited-retrier")
    for column, value in (("source", "Hello again, {{ name }}."), ("sample", {**SAMPLE, "name": "Bea"})):
        row, key = _sampled(key=f"tests.edited_{column}"), f"edited-{column}"
        first = MessageTemplate.objects.send_test(row, actor=tester, idempotency_key=key)
        assert MessageTemplate.objects.send_test(row, actor=tester, idempotency_key=key).pk == first.pk
        edited = MessageTemplate._base_manager.get(pk=row.pk)
        setattr(edited, column, value)
        with system_context(reason="tests.messaging_templates.send.edit"):
            edited.save()
        with pytest.raises(CreationKeyConflict):
            MessageTemplate.objects.send_test(edited, actor=tester, idempotency_key=key)


def test_a_keyed_retry_of_a_test_whose_message_was_trashed_is_refused_as_discarded(system_channel: Any) -> None:
    """Messaging's replay rule, not a success naming the trashed row."""

    del system_channel
    tester = create_platform_admin("messaging-templates-trashed-retrier")
    row = _sampled()
    first = MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="trashed-1")
    with system_context(reason="tests.messaging_templates.send.trash"):
        Message._base_manager.filter(pk=first.pk).update(is_trashed=True)
    messages = Message._base_manager.count()
    with pytest.raises(ValidationError) as refused:
        MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="trashed-1")
    assert refused.value.error_dict["idempotency_key"][0].code == "discarded"
    assert Message._base_manager.count() == messages


def test_a_test_send_to_an_address_the_transport_cannot_carry_is_refused_and_its_claim_rolled_back(
    system_channel: Any,
) -> None:
    """Refused by compose under ``to`` before any message row is written; a keyed refusal leaves its key free."""

    del system_channel
    tester = create_platform_admin("messaging-templates-uncarried", email="tëster@example.test")
    row = _sampled()
    with _refused(ValidationError, key="to", code="cannot_carry"):
        MessageTemplate.objects.send_test(row, actor=tester)
    audits = _audits()
    with pytest.raises(ValidationError) as refused:
        MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="uncarried-1")
    assert refused.value.error_dict["to"][0].code == "cannot_carry"
    # The claim's own transaction rolls back the claim and the render's audit row with it.
    assert (_claim("uncarried-1", tester), _audits()) == (None, audits)
    tester.email = "tester@example.test"
    with system_context(reason="tests.messaging_templates.send.address"):
        tester.save(update_fields=["email"])
    message = MessageTemplate.objects.send_test(row, actor=tester, idempotency_key="uncarried-1")
    assert _claim("uncarried-1", tester).created_row == message


def test_keyed_production_send_replays_before_render_and_refuses_a_changed_request(system_channel, monkeypatch):
    row = _greeting()
    values = {"name": "Reader", "title": "Report"}
    first = _send(row, values, idempotency_key="report-r1:reader")
    walks = _walks(monkeypatch)
    second = _send(row, values, idempotency_key="report-r1:reader")
    assert first.pk == second.pk
    assert walks == []
    with pytest.raises(CreationKeyConflict):
        _send(row, {**values, "title": "Different"}, idempotency_key="report-r1:reader")
    assert walks == []
