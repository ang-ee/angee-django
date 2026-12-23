"""Open decisions mailed to the people they can be put to: who, what each reads, when, and what reaches the outbox."""

from __future__ import annotations

import email.policy
import logging
import quopri
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes
from types import SimpleNamespace
from typing import Any

import html5lib
import pytest
from celery.exceptions import Retry, SoftTimeLimitExceeded
from celery.signals import task_prerun
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.checks import Tags, run_checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models.signals import pre_save
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import (
    RelationshipTuple,
    current_evaluator,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.backends import backend
from rebac.relationships import delete_relationships
from rebac.types import RelationshipFilter

from angee.decisions.contracts import (
    DecisionContext,
    DecisionFact,
    DecisionProposal,
    DecisionRecordReference,
    DecisionRequest,
)
from angee.decisions_celery.tasks import remind_due
from angee.decisions_messaging import models as decision_mail
from angee.decisions_messaging.checks import check_audiences
from angee.decisions_messaging.constants import MAIL_DECISION_TASK, MAIL_DIGESTS_TASK
from angee.decisions_messaging.models import (
    DIGEST_CHOICE_LIMIT,
    DIGEST_FACT_TEXT_LIMIT,
    DIGEST_QUESTION_LIMIT,
    DIGEST_REASON_TEXT_LIMIT,
    FACT_TEXT_LIMIT,
    QUESTION_CELL_LIMIT,
    QUESTION_CHOICE_LIMIT,
    QUESTION_FACT_LIMIT,
    QUESTION_RECORD_LIMIT,
    REASON_TEXT_LIMIT,
    RETRIED_REFUSALS,
    TABLE_ROW_LIMIT,
    DecisionMailUnsendable,
    DecisionNoticeOccasion,
    MailAudience,
    TemplateRowChanged,
    refusal_codes,
    retry_may_cure,
)
from angee.decisions_messaging.tasks import ROW_CHANGE_RETRY_COUNTDOWN, mail_decision, mail_digests
from angee.decisions_messaging.testing.drivers import addressed_user, install_decision_mail
from angee.iam.testing import create_platform_admin
from angee.jobs.enqueue import celery_app
from angee.knowledge.testing import vault_for
from angee.messaging.backends import OutboundEmailChannelMissing, SystemChannelMissing
from angee.messaging.tasks import deliver_message
from angee.messaging.testing.fixtures import MAILERS, NO_TRANSPORT
from angee.messaging_templates.engine import (
    INVALID_VALUES,
    NO_BRAND_KIT,
    NOT_EFFECTIVE,
    RENDER_BUDGET_EXCEEDED,
    RENDER_FAILED,
    RENDER_ITERATION_LIMIT,
    SEND_CODES,
    SUBJECT_TOO_LONG,
    VALUE_ITEMS_LIMIT,
    VALUE_NOT_LINKABLE,
    VALUE_NOT_PRINTED,
    VALUE_STRING_LIMIT,
    VALUES_JSON_LIMIT,
    RefusalSource,
    RenderBudget,
)
from angee.messaging_templates.testing.faults import failing_filter, failing_render
from angee.messaging_templates.walker import SIZE_WARNING_BYTES, html_size

Decision = apps.get_model("decisions", "Decision")
DecisionNotice = apps.get_model("decisions_messaging", "DecisionNotice")
DigestNotice = apps.get_model("decisions_messaging", "DigestNotice")
Message = apps.get_model("messaging", "Message")
MessageTemplate = apps.get_model("messaging_templates", "MessageTemplate")
Task = apps.get_model("projects", "Task")

ORIGIN = "https://app.example.test"
READ = "tests.decisions_messaging.read"
CHOICES = ("Confirm the order", "Decline the order")
SENDER = "Angee <noreply@example.test>"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Every task send, recorded when its transaction commits and never made."""

    tasks: list[tuple[str, Any]] = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: tasks.append((name, options["kwargs"])))
    return tasks


@pytest.fixture
def world(db: None, settings: Any, sent: list[Any]) -> SimpleNamespace:
    """System mail on an in-memory transport, the shipped rows, and the people around one order."""

    del db, sent
    settings.MAILERS = MAILERS
    settings.DEFAULT_FROM_EMAIL = SENDER
    settings.ANGEE_PUBLIC_ORIGIN = ORIGIN
    install_decision_mail()
    requester, reviewer, reader = (addressed_user(name) for name in ("dm-requester", "dm-reviewer", "dm-reader"))
    admin = create_platform_admin("dm-admin")
    subject = vault_for(requester, name="Catering order")
    write_relationships([
        RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(user)) for user in (reviewer, reader)
    ])
    return SimpleNamespace(requester=requester, reviewer=reviewer, reader=reader, admin=admin, subject=subject)


def ask(world: Any, *assignees: Any, records: tuple[Any, ...] | None = None, **changes: Any) -> Any:
    """Ask one question about the world's order, as its requester."""

    return Decision.objects.ask(
        DecisionRequest(
            kind=changes.pop("kind", "order_review"),
            records=records or (world.subject,),
            assignees=assignees,
            requester=changes.pop("requester", world.requester),
            proposal=DecisionProposal(alternatives=[
                {"key": "confirm", "label": CHOICES[0], "outcome": "confirmed"},
                {"key": "decline", "label": CHOICES[1], "outcome": "declined"},
            ]),
            **changes,
        ),
        actor=world.requester,
    )


def mailed(decision: Any = None) -> list[tuple[Any, str]]:
    """Whom the question ledger says was mailed, and why, in the order they were mailed."""

    with system_context(reason=READ):
        rows = DecisionNotice.objects.order_by("pk")
        if decision is not None:
            rows = rows.filter(decision=decision)
        return [(row.user_id, str(row.occasion)) for row in rows]


def written(ledger: Any, user: Any, **identity: Any) -> list[Any]:
    """Each mail ``ledger`` recorded for ``user``, as its channel writes it to send."""

    with system_context(reason=READ):
        notices = ledger.objects.filter(user=user, **identity).values("message_id")
        rows = Message._base_manager.select_related("channel").filter(pk__in=notices).order_by("pk")
        return [row.channel.backend.email_message(row) for row in rows]


def mails(ledger: Any, user: Any, **identity: Any) -> list[tuple[str, str]]:
    """The subject and plain text of each mail ``ledger`` recorded for ``user``."""

    return [(mail.subject, mail.body) for mail in written(ledger, user, **identity)]


def html_of(ledger: Any, user: Any, **identity: Any) -> list[str]:
    """The HTML of each mail ``ledger`` recorded for ``user``."""

    return [part.content for mail in written(ledger, user, **identity) for part in mail.alternatives
            if part.mimetype == "text/html"]


def revoke(record: Any, user: Any) -> None:
    """Take ``user``'s ``viewer`` relation on ``record`` away."""

    subject, reference = to_subject_ref(user), to_object_ref(record)
    delete_relationships(RelationshipFilter(
        resource_type=reference.resource_type, resource_id=reference.resource_id, relation="viewer",
        subject_type=subject.object.resource_type, subject_id=subject.object.resource_id,
    ))


def full_facts(count: int, *evidence: Any, value: str = "passed") -> DecisionContext:
    """A context of ``count`` checks, as an order's checklist carries them."""

    return DecisionContext(reason="The order's checks", facts=tuple(
        DecisionFact(pointer=f"/checks/{index}", label=f"Check {index}", value=value, authority="source",
                     evidence=tuple(DecisionRecordReference.of(record) for record in evidence))
        for index in range(1, count + 1)
    ))


def link(question: Any) -> str:
    return f"{ORIGIN}{question.get_absolute_url()}"


def speak(user: Any, language: str) -> None:
    """Give ``user`` a Person who reads ``language``."""

    person = apps.get_model("parties", "Person")
    with system_context(reason="tests.decisions_messaging.language"):
        row = person.objects.for_user(user)
        person.system_queryset().filter(pk=row.pk).update(languages=[language])


def break_in(language: str, key: str) -> None:
    """Write a deployment's own row of ``key`` in ``language`` that refuses at render, as one past ``clean`` does."""

    with system_context(reason="tests.decisions_messaging.broken_row"):
        MessageTemplate(
            kind="template", key=key, language=language, name="Broken", format="markdown", layout="base",
            subject="Broken", preheader="Broken", source="{{ missing }}", variables={"missing": "Never given."},
        ).save()


@contextmanager
def runs_of(task: Any) -> Iterator[list[Any]]:
    """Each run of ``task`` Celery starts inside the block, eager or not, retries included."""

    started: list[Any] = []

    def record(sender: Any = None, task_id: Any = None, **kwargs: Any) -> None:
        if sender is not None and sender.name == task.name:
            started.append(task_id)

    task_prerun.connect(record, weak=False)
    try:
        yield started
    finally:
        task_prerun.disconnect(record)


def test_the_ledgers_pass_their_model_checks_and_both_tasks_are_registered() -> None:
    assert DecisionNotice.check() == [] and DigestNotice.check() == []
    assert {MAIL_DECISION_TASK, MAIL_DIGESTS_TASK} <= set(celery_app.tasks)


# ---------- who is mailed ----------


def test_a_question_is_mailed_to_its_deciders(world: Any) -> None:
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    assert mailed(question) == [(world.reviewer.pk, "asked"), (world.admin.pk, "asked")]


def test_addressed_mail_and_digest_use_named_people_even_for_administrator_kinds(
    world: Any, settings: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "administrators"}
    addressed = ask(world, world.reviewer, assigned_only=True)
    empty = ask(world, assigned_only=True)
    legacy = ask(world, world.reviewer, world.reader)
    store = backend()
    lookup_subjects = store.lookup_subjects
    decision_resources = {to_object_ref(question) for question in (addressed, empty, legacy)}
    enumerated = set()

    def track_enumeration(*, resource: Any, **kwargs: Any) -> Any:
        if resource in decision_resources:
            enumerated.add(resource)
        return lookup_subjects(resource=resource, **kwargs)

    monkeypatch.setattr(store, "lookup_subjects", track_enumeration)
    assert mail_decision(addressed.pk, "asked") == 1
    assert mail_decision(addressed.pk, "reminder") == 1
    assert mail_decision(empty.pk, "asked") == 0
    assert mail_decision(empty.pk, "reminder") == 0
    assert mail_decision(legacy.pk, "asked") == 1
    assert mailed(addressed) == [(world.reviewer.pk, "asked"), (world.reviewer.pk, "reminder")]
    assert mailed(legacy) == [(world.admin.pk, "asked")]

    now = timezone.now() + timedelta(days=2)
    assert DigestNotice.objects.mail_digests(now=now) == 2
    ((_subject, addressed_digest),) = mails(DigestNotice, world.reviewer)
    ((_subject, admin_digest),) = mails(DigestNotice, world.admin)
    assert link(addressed) in addressed_digest and link(legacy) not in addressed_digest
    assert link(legacy) in admin_digest and link(addressed) not in admin_digest
    assert admin_digest.count(link(legacy)) == 1
    assert link(empty) not in addressed_digest and link(empty) not in admin_digest
    assert enumerated == {to_object_ref(legacy)}


def test_addressed_notice_rechecks_audience_after_the_recipient_list_is_read(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    question = ask(world, world.reviewer, assigned_only=True)
    start = decision_mail._Run.start

    def after_selection(people: list[Any], keys: list[str]) -> Any:
        assert people == [world.reviewer]
        with system_context(reason="decisions.ask"):
            fresh = Decision.system_queryset().get(pk=question.pk).sudo(reason="decisions.ask")
            fresh.assigned_people.clear()
            fresh.system_grant_record_access("viewer", world.reviewer)
        assert question.with_actor(world.reviewer).has_access("read")
        assert not question.with_actor(world.reviewer).has_access("write")
        return start(people, keys)

    monkeypatch.setattr(decision_mail._Run, "start", after_selection)
    assert mail_decision(question.pk, "asked") == 0
    assert mailed(question) == []


def test_each_persons_mail_reads_inside_an_evaluator_scope_of_its_own(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The task that mails has no scope, so each person's reads would compile the whole policy."""

    seen: list[Any] = []
    values = decision_mail.mail_values

    def read(user: Any, content: dict[str, Any]) -> dict[str, Any]:
        seen.append(current_evaluator())
        return values(user, content)

    monkeypatch.setattr(decision_mail, "mail_values", read)
    question = ask(world, world.reviewer)
    assert current_evaluator() is None
    assert mail_decision(question.pk, "asked") == 2
    first, second = seen
    assert first is not None and second is not None and first is not second


def test_a_read_revoked_before_the_asked_mail_drops_the_label_from_that_persons_mail(world: Any) -> None:
    question = ask(world, world.reviewer)
    revoke(world.subject, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    ((_subject, reviewer_text),) = mails(DecisionNotice, world.reviewer, decision=question)
    ((_subject, admin_text),) = mails(DecisionNotice, world.admin, decision=question)
    assert "Catering order" not in reviewer_text and link(question) in reviewer_text
    assert "Catering order" in admin_text


def test_a_read_revoked_later_drops_the_label_from_the_reminder_and_the_digest(world: Any) -> None:
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    ((_subject, asked_text),) = mails(DecisionNotice, world.reviewer, decision=question)
    assert "Catering order" in asked_text
    revoke(world.subject, world.reviewer)
    assert question.remind()
    assert mail_decision(question.pk, "reminder") == 2
    ((_subject, reminder_text),) = mails(DecisionNotice, world.reviewer, decision=question, occasion="reminder")
    assert "Catering order" not in reminder_text
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    ((_subject, digest_text),) = mails(DigestNotice, world.reviewer)
    assert link(question) in digest_text and "Catering order" not in digest_text


def test_a_question_names_its_first_records_and_counts_the_rest(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decision_mail, "QUESTION_RECORD_LIMIT", 1)
    second = vault_for(world.requester, name="Delivery note")
    write_relationships([RelationshipTuple(to_object_ref(second), "viewer", to_subject_ref(world.reviewer))])
    question = ask(world, world.reviewer, records=(world.subject, second))
    assert mail_decision(question.pk, "asked") == 2
    ((_subject, text),) = mails(DecisionNotice, world.reviewer, decision=question)
    assert "Concerns: Catering order and 1 more" in text and "Delivery note" not in text


# ---------- asked ----------


def test_asking_mails_each_decider_once_after_commit(
    world: Any, sent: list[Any], django_capture_on_commit_callbacks: Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        question = ask(world, world.reviewer)
    assert [(name, kwargs) for name, kwargs in sent if name == MAIL_DECISION_TASK] == [
        (MAIL_DECISION_TASK, {"decision_id": question.pk, "occasion": DecisionNoticeOccasion.ASKED}),
    ]
    assert mail_decision(question.pk, "asked") == 2
    with system_context(reason=READ):
        messages = Message._base_manager.count()
    assert mail_decision(question.pk, "asked") == 0
    with system_context(reason=READ):
        assert Message._base_manager.count() == messages
    assert mailed(question) == [(world.reviewer.pk, "asked"), (world.admin.pk, "asked")]


def test_a_rolled_back_ask_mails_nothing(world: Any, sent: list[Any], django_capture_on_commit_callbacks: Any) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError), transaction.atomic():
            ask(world, world.reviewer)
            raise RuntimeError("roll the ask back")
    assert [name for name, _kwargs in sent if name == MAIL_DECISION_TASK] == []
    assert mailed() == []


def test_a_question_closed_before_its_mail_is_not_mailed(world: Any) -> None:
    question = ask(world, world.reviewer)
    question.decide(actor=world.reviewer, chosen=["confirm"])
    assert mail_decision(question.pk, "asked") == 0 and mailed() == []


def test_a_supersede_mails_the_replacement_from_each_persons_own_reads(
    world: Any, sent: list[Any], django_capture_on_commit_callbacks: Any,
) -> None:
    question = ask(world, world.reviewer)
    with django_capture_on_commit_callbacks(execute=True), system_context(reason="tests.decisions_messaging.rephrase"):
        replacement = Decision.objects.supersede(
            question, question.replacement_request(due_at=None, remind_after=None), actor=world.requester,
            reason="Rephrased",
        )
    assert [kwargs["decision_id"] for name, kwargs in sent if name == MAIL_DECISION_TASK] == [replacement.pk]
    revoke(world.subject, world.reviewer)
    assert mail_decision(replacement.pk, "asked") == 2
    ((_subject, text),) = mails(DecisionNotice, world.reviewer, decision=replacement)
    assert link(replacement) in text and "Catering order" not in text


# ---------- reminder ----------


def test_a_reminder_mails_each_decider_once(
    world: Any, sent: list[Any], django_capture_on_commit_callbacks: Any,
) -> None:
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    with django_capture_on_commit_callbacks(execute=True):
        assert question.remind()
    assert (MAIL_DECISION_TASK, {"decision_id": question.pk, "occasion": DecisionNoticeOccasion.REMINDER}) in sent
    assert mail_decision(question.pk, "reminder") == 2
    assert mail_decision(question.pk, "reminder") == 0
    assert mailed(question) == [
        (world.reviewer.pk, "asked"), (world.admin.pk, "asked"),
        (world.reviewer.pk, "reminder"), (world.admin.pk, "reminder"),
    ]


# ---------- what a failure stops, and what it does not ----------


def test_a_refused_address_is_skipped_and_the_others_still_go(world: Any) -> None:
    question = ask(world, world.reviewer)
    with system_context(reason="tests.decisions_messaging.address"):
        get_user_model().objects.filter(pk=world.reviewer.pk).update(email="")
    assert mail_decision(question.pk, "asked") == 1
    assert mailed(question) == [(world.admin.pk, "asked")]


def test_one_persons_failure_stops_nobody_else_and_still_fails_the_run(world: Any) -> None:
    question = ask(world, world.reviewer, world.reader)
    speak(world.reader, "fr")
    break_in("fr", DecisionNoticeOccasion.ASKED.template_key)
    with pytest.raises(DecisionMailUnsendable):
        mail_decision(question.pk, "asked")
    assert world.reviewer.pk < world.reader.pk < world.admin.pk, "the failing person sits between two others"
    assert mailed(question) == [(world.reviewer.pk, "asked"), (world.admin.pk, "asked")]
    with system_context(reason="tests.decisions_messaging.repair"):
        MessageTemplate.objects.filter(language="fr").delete()
    assert mail_decision(question.pk, "asked") == 1
    assert mailed(question)[-1] == (world.reader.pk, "asked")


def test_one_persons_failed_digest_stops_nobody_elses(world: Any) -> None:
    ask(world, world.reviewer)
    ask(world, world.reader)
    speak(world.reviewer, "fr")
    break_in("fr", decision_mail.DIGEST_TEMPLATE_KEY)
    with pytest.raises(DecisionMailUnsendable):
        DigestNotice.objects.mail_digests(now=timezone.now())
    assert mails(DigestNotice, world.reviewer) == [] and len(mails(DigestNotice, world.reader)) == 1


def _no_system_channel(settings: Any) -> None:
    channels = apps.get_model("messaging", "Channel")
    channels._base_manager.filter(pk=channels.objects.system_channel().pk).delete()


def _system_channel_disconnected(settings: Any) -> None:
    channels = apps.get_model("messaging", "Channel")
    channels._base_manager.filter(pk=channels.objects.system_channel().pk).update(
        lifecycle=channels.Lifecycle.DISCONNECTED,
    )


def deliver_as(message_id: Any, status: Any) -> None:
    """Set the delivery state messaging recorded for one message, as its delivery would."""

    with system_context(reason="tests.decisions_messaging.delivery"):
        Message._base_manager.filter(pk=message_id).update(status=status)


def notice_of(ledger: Any, user: Any, **identity: Any) -> Any:
    with system_context(reason=READ):
        return ledger.objects.get(user=user, **identity)


def test_a_mail_whose_delivery_failed_is_sent_again_on_its_one_notice(world: Any) -> None:
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    first = notice_of(DecisionNotice, world.reviewer, decision=question)
    deliver_as(first.message_id, Message.MessageStatus.FAILED)
    assert mail_decision(question.pk, "asked") == 1
    again = notice_of(DecisionNotice, world.reviewer, decision=question)
    assert again.pk == first.pk and again.message_id != first.message_id
    assert len(mailed(question)) == 2, "one notice per person, the failed one pointed at the new mail"
    assert mail_decision(question.pk, "asked") == 0, "the new mail is queued, so it stands"


@pytest.mark.parametrize("status", ["queued", "sent", "uncertain", "purged"])
def test_a_mail_that_was_or_may_have_been_delivered_is_never_sent_again(world: Any, status: str) -> None:
    """An uncertain mail may have been delivered, and a purged one was: neither is sent again, nor surfaced here."""

    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    notice = notice_of(DecisionNotice, world.reviewer, decision=question)
    if status == "purged":
        with system_context(reason="tests.decisions_messaging.purge"):
            DecisionNotice._base_manager.filter(pk=notice.pk).owner_update(message=None)
    else:
        deliver_as(notice.message_id, status)
    assert mail_decision(question.pk, "asked") == 0


def test_the_digest_counts_a_failed_asked_mail_as_never_sent(world: Any) -> None:
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    now = timezone.now()
    assert DigestNotice.objects.mail_digests(now=now) == 0, "both were mailed about it today"
    deliver_as(notice_of(DecisionNotice, world.reviewer, decision=question).message_id, "failed")
    assert DigestNotice.objects.mail_digests(now=now) == 1
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    assert link(question) in text and mails(DigestNotice, world.admin) == []


def test_a_digest_whose_delivery_failed_is_sent_again_that_day_on_its_one_notice(world: Any) -> None:
    ask(world, world.reviewer)
    now = timezone.now() + timedelta(days=2)
    day = now.astimezone(UTC).date()
    assert DigestNotice.objects.mail_digests(now=now) == 2
    first = notice_of(DigestNotice, world.reviewer, day=day)
    deliver_as(first.message_id, "failed")
    assert DigestNotice.objects.mail_digests(now=now) == 1
    again = notice_of(DigestNotice, world.reviewer, day=day)
    assert again.pk == first.pk and again.message_id != first.message_id
    assert DigestNotice.objects.mail_digests(now=now) == 0


def test_a_row_that_prints_a_non_link_as_a_link_is_the_templates_and_stops_the_run(world: Any) -> None:
    """``value_not_linkable``: the bridge's one link is always carried, so a row giving the title as one is at fault."""

    with system_context(reason="tests.decisions_messaging.titled_link_row"):
        MessageTemplate(
            kind="template", key=DecisionNoticeOccasion.ASKED.template_key, language="en", name="Titled link",
            format="markdown", layout="base", subject="A question", preheader="A question",
            source="Open [the question]({{ question.url }}).\n\n"
                   "It is about [{{ question.title }}]({{ question.title }}).\n\n" + FACTS,
            variables={"question.url": "Where it opens.", "question.title": "What it asks.", **FACTS_DECLARED},
        ).save()
    question = ask(world, world.reviewer)
    with pytest.raises(DecisionMailUnsendable) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert VALUE_NOT_LINKABLE in refused.value.codes and RefusalSource.TEMPLATE in refused.value.sources
    assert refused.value.skipped == {} and "edit the template row" in str(refused.value)
    words = str(refused.value)
    assert ORIGIN not in words and "@" not in words
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    with system_context(reason=READ):
        assert mailed() == [] and not Message._base_manager.exists()


def ask_choosing(world: Any, label: str) -> Any:
    """Ask one question about the world's order whose first choice reads ``label``."""

    return Decision.objects.ask(DecisionRequest(
        kind="order_review", records=(world.subject,), assignees=(world.reviewer,), requester=world.requester,
        proposal=DecisionProposal(alternatives=[
            {"key": "confirm", "label": label, "outcome": "confirmed"},
            {"key": "decline", "label": CHOICES[1], "outcome": "declined"},
        ]),
    ), actor=world.requester)


def test_of_the_send_codes_only_a_changed_row_is_cured_by_a_retry() -> None:
    """The sources classify every other refusal; ``NOT_EFFECTIVE`` alone is read by its constant, and retried."""

    assert NOT_EFFECTIVE in SEND_CODES
    assert not any(retry_may_cure(ValidationError("refused", code=code)) for code in SEND_CODES - {NOT_EFFECTIVE})
    assert retry_may_cure(TemplateRowChanged("changed", code=NOT_EFFECTIVE))


def test_no_default_brand_kit_fails_the_run_once_and_a_default_one_sends(world: Any) -> None:
    kits = apps.get_model("brandkit", "BrandKit")
    with system_context(reason="tests.decisions_messaging.kit"):
        kit = kits.objects.default()
        kits.objects.filter(pk=kit.pk).update(is_default=False)
    question = ask(world, world.reviewer)
    with pytest.raises(DecisionMailUnsendable) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert refused.value.codes == {NO_BRAND_KIT} and refused.value.sources == {RefusalSource.DEPLOYMENT}
    assert refused.value.__context__ is None, "refused before any render"
    with system_context(reason=READ):
        assert mailed() == [] and not Message._base_manager.exists()
    with system_context(reason="tests.decisions_messaging.kit"):
        kits.objects.filter(pk=kit.pk).update(is_default=True)
    assert DecisionNotice.objects.mail_decision(question.pk, occasion="asked") == 2


def skips_in(caplog: Any) -> list[str]:
    return [
        record.getMessage() for record in caplog.records
        if record.name == decision_mail.__name__ and " skipped" in record.getMessage()
    ]


def test_a_question_whose_values_cannot_be_sent_is_skipped_per_reader_and_fails_the_run_once(
    world: Any, caplog: Any,
) -> None:
    """A choice past ``VALUE_STRING_LIMIT``: the owner names the refusal ``values``, so the question is skipped."""

    question = ask_choosing(world, "w" * (VALUE_STRING_LIMIT + 1))
    with caplog.at_level(logging.WARNING, logger=decision_mail.__name__), pytest.raises(
        DecisionMailUnsendable,
    ) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert refused.value.skipped == {question.public_id: {INVALID_VALUES}} and mailed() == []
    assert skips_in(caplog) == [
        f"Decision {question.public_id} asked mail to user {user.pk} skipped: its values cannot be sent "
        f"({INVALID_VALUES})."
        for user in (world.reviewer, world.admin)
    ]


def test_a_digest_leaves_out_a_question_it_cannot_send_sends_the_others_and_fails_the_run_once(
    world: Any, caplog: Any,
) -> None:
    good, bad = ask(world, world.reviewer), ask_choosing(world, "w" * (VALUE_STRING_LIMIT + 1))
    now = timezone.now() + timedelta(days=2)
    with caplog.at_level(logging.WARNING, logger=decision_mail.__name__), pytest.raises(
        DecisionMailUnsendable,
    ) as refused:
        DigestNotice.objects.mail_digests(now=now)
    assert refused.value.skipped == {bad.public_id: {INVALID_VALUES}}
    for user in (world.reviewer, world.admin):
        ((_subject, text),) = mails(DigestNotice, user)
        assert link(good) in text and link(bad) not in text
        assert "2 questions are waiting for your decision." in text, "the count names every waiting question"
    assert skips_in(caplog) == [
        f"Decision {bad.public_id} skipped in the digest of {now.astimezone(UTC).date()} to user {user.pk}: "
        f"its values cannot be sent ({INVALID_VALUES})."
        for user in (world.reviewer, world.admin)
    ]


def shipped_sample(key: str) -> Any:
    with system_context(reason=READ):
        return MessageTemplate.objects.effective("template", key).sample


FACTS = ("{% for table in question.tables %}{% for row in table.rows %}{% for cell in row %}{{ cell }} "
         "{% endfor %}{% endfor %}{% endfor %}")
"""An asked or reminder row's facts, printed as every mail of those keys must (their shipped ``must_print``)."""
FACTS_DECLARED = {"question.tables.*.rows.*.*": "Its cells as text."}
DIGEST_FACTS = "{% for fact in question.facts %}{{ fact.value }} {% endfor %}"
"""A digest's facts, printed inside its loop of questions as every digest must."""
DIGEST_FACTS_DECLARED = {"questions.*.facts.*.value": "Its value as text."}


def override(key: str, *, variables: dict[str, str], **fields: Any) -> None:
    """Write a deployment's own ``en`` row of ``key``, with the shipped row's subject, declarations and sample."""

    with system_context(reason="tests.decisions_messaging.override"):
        shipped = MessageTemplate.objects.effective("template", key)
        MessageTemplate(
            kind="template", key=key, language="en", name="Override", format="markdown", layout="base",
            variables={**shipped.variables, **variables},
            **{"subject": shipped.subject, "preheader": shipped.preheader, "sample": shipped.sample, **fields},
        ).save()


def test_a_row_that_requires_a_key_the_bridge_never_sets_is_the_templates_and_stops_the_run(world: Any) -> None:
    override(
        DecisionNoticeOccasion.ASKED.template_key,
        source="Open [the question]({{ question.url }}): {{ question.code }}\n\n" + FACTS,
        variables={"question.url": "Where it opens.", "question.code": "A code the bridge never sets.",
                   **FACTS_DECLARED},
    )
    question = ask(world, world.reviewer)
    with pytest.raises(DecisionMailUnsendable) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert RefusalSource.TEMPLATE in refused.value.sources and refused.value.skipped == {}
    with system_context(reason=READ):
        assert mailed() == [] and not Message._base_manager.exists()


def test_a_digest_row_that_requires_a_key_the_bridge_never_sets_stops_the_run(world: Any) -> None:
    override(
        decision_mail.DIGEST_TEMPLATE_KEY,
        source="{% for question in questions %}\n\n[{{ question.title }}]({{ question.url }}) {{ question.code }} "
               + DIGEST_FACTS + "\n\n{% endfor %}",
        variables={
            "questions.*.title": "What it asks.", "questions.*.url": "Where it opens.",
            "questions.*.code": "A code the bridge never sets.", **DIGEST_FACTS_DECLARED,
        },
    )
    ask(world, world.reviewer)
    ask(world, world.reviewer)
    with pytest.raises(DecisionMailUnsendable) as refused:
        DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2))
    assert RefusalSource.TEMPLATE in refused.value.sources and refused.value.skipped == {}
    with system_context(reason=READ):
        assert not DigestNotice.objects.exists() and not Message._base_manager.exists()


def test_a_digest_of_ten_bad_questions_and_five_good_sends_the_good_and_names_the_bad(world: Any) -> None:
    """Every question listed first fails on its own values: they are left out, and the rest are sent."""

    bad = [ask_choosing(world, "w" * (VALUE_STRING_LIMIT + 1)) for _ in range(DIGEST_QUESTION_LIMIT)]
    good = [ask(world, world.reviewer) for _ in range(5)]
    with pytest.raises(DecisionMailUnsendable) as refused:
        DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2))
    assert refused.value.skipped == {question.public_id: {INVALID_VALUES} for question in bad}
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    assert all(link(question) in text for question in good) and not any(link(question) in text for question in bad)
    assert "15 questions are waiting for your decision." in text


def test_a_row_whose_subject_grows_too_long_fails_the_run_visibly_and_mails_nothing(world: Any) -> None:
    """The subject prints the reason twice: a long reason makes it too long, which is the values', a skip."""

    override(
        DecisionNoticeOccasion.ASKED.template_key,
        subject="{{ question.reason }} {{ question.reason }}",
        source="Open [the question]({{ question.url }}).\n\n" + FACTS,
        variables={"question.url": "Where it opens.", "question.reason": "Why it is asked.", **FACTS_DECLARED},
    )
    question = ask(world, world.reviewer, context=DecisionContext(reason="r" * 600))
    with pytest.raises(DecisionMailUnsendable) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert refused.value.skipped == {question.public_id: {SUBJECT_TOO_LONG}} and mailed() == []


def test_a_null_required_value_skips_that_question_only(world: Any) -> None:
    """The row requires each question's due time: an undated question's is null, so it alone is left out."""

    override(
        decision_mail.DIGEST_TEMPLATE_KEY,
        source="{% for question in questions %}\n\n[{{ question.title }}]({{ question.url }}) "
               "{{ question.due_at|date:\"DATETIME_FORMAT\" }} " + DIGEST_FACTS + "\n\n{% endfor %}",
        variables={
            "questions.*.title": "What it asks.", "questions.*.url": "Where it opens.",
            "questions.*.due_at": "When an answer is due.", **DIGEST_FACTS_DECLARED,
        },
    )
    dated = ask(world, world.reviewer, due_at=timezone.now() + timedelta(days=5))
    undated = ask(world, world.reviewer)
    with pytest.raises(DecisionMailUnsendable) as refused:
        DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2))
    assert refused.value.skipped == {undated.public_id: {INVALID_VALUES}}
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    assert link(dated) in text and link(undated) not in text


def test_a_reader_whose_own_values_fail_is_skipped_and_the_next_reader_is_still_mailed(
    world: Any, caplog: Any,
) -> None:
    """The row prints each cell a reader is shown twenty times: the facts a reader reads pass the render's budget."""

    override(
        DecisionNoticeOccasion.ASKED.template_key,
        source="Open [the question]({{ question.url }}).\n\n{% for table in question.tables %}"
               "{% for row in table.rows %}{% for cell in row %}" + "{{ cell }}" * 20 + "{% endfor %}{% endfor %}"
               "{% endfor %}",
        variables={"question.url": "Where it opens.", "question.tables.*.rows.*.*": "Its cells as text."},
    )
    blind = addressed_user("dm-blind")
    write_relationships([RelationshipTuple(to_object_ref(world.subject), "viewer", to_subject_ref(blind))])
    facts = full_facts(QUESTION_FACT_LIMIT, world.subject, value="v" * FACT_TEXT_LIMIT)
    question = ask(world, world.reviewer, blind, context=facts)
    revoke(world.subject, blind)
    with caplog.at_level(logging.WARNING, logger=decision_mail.__name__), pytest.raises(
        DecisionMailUnsendable,
    ) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert refused.value.skipped == {question.public_id: {RENDER_BUDGET_EXCEEDED}}
    mailed_users = {user for user, _occasion in mailed(question)}
    assert blind.pk in mailed_users and world.reviewer.pk not in mailed_users
    assert any(f"to user {world.reviewer.pk} skipped" in line for line in skips_in(caplog))


def test_a_digest_whose_questions_fail_only_together_lists_half_until_it_sends(world: Any, caplog: Any) -> None:
    """Each question alone fits the render's budget, ten together do not: five are listed, all ten counted."""

    sample = shipped_sample(decision_mail.DIGEST_TEMPLATE_KEY)
    override(
        decision_mail.DIGEST_TEMPLATE_KEY,
        source="{% for question in questions %}\n\n[{{ question.title }}]({{ question.url }})\n\n"
               + "{{ question.reason }}" * 20 + " " + DIGEST_FACTS + "\n\n{% endfor %}",
        variables={
            "questions.*.title": "What it asks.", "questions.*.url": "Where it opens.",
            "questions.*.reason": "Why it is asked.", **DIGEST_FACTS_DECLARED,
        },
        sample=sample,
    )
    for _ in range(DIGEST_QUESTION_LIMIT):
        ask(world, world.reviewer, context=DecisionContext(reason="r" * DIGEST_REASON_TEXT_LIMIT))
    with caplog.at_level(logging.WARNING, logger=decision_mail.__name__):
        assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    assert text.count("/decisions/") == DIGEST_QUESTION_LIMIT // 2
    assert any("lists 5 questions: more do not fit together" in record.getMessage() for record in caplog.records)


def test_a_row_saved_while_the_run_sends_is_read_again_by_the_tasks_retry(world: Any) -> None:
    """The first person's notice saves an override: the second's send finds its row no longer effective."""

    question = ask(world, world.reviewer)

    def change(sender: Any, instance: Any, **kwargs: Any) -> None:
        pre_save.disconnect(change, sender=DecisionNotice)
        override(
            DecisionNoticeOccasion.ASKED.template_key,
            source="Changed: [the question]({{ question.url }}).\n\n" + FACTS,
            variables={"question.url": "Where it opens.", **FACTS_DECLARED},
        )

    pre_save.connect(change, sender=DecisionNotice, weak=False)
    try:
        with runs_of(mail_decision) as started:
            mail_decision.apply(kwargs={"decision_id": question.pk, "occasion": "asked"})
    finally:
        pre_save.disconnect(change, sender=DecisionNotice)
    assert len(started) == 2 and len(mailed(question)) == 2
    ((_subject, text),) = mails(DecisionNotice, world.admin, decision=question)
    assert text.startswith("Changed") or "Changed: " in text


def test_a_row_saved_mid_run_is_retried_soon(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The retry only reads the rows again, so it waits ``ROW_CHANGE_RETRY_COUNTDOWN``, not a channel's minutes."""

    question = ask(world, world.reviewer)
    asked: list[Any] = []

    def retry(*, exc: Exception, countdown: int) -> Retry:
        asked.append((type(exc), countdown))
        return Retry(exc=exc, when=countdown)

    def change(sender: Any, instance: Any, **kwargs: Any) -> None:
        pre_save.disconnect(change, sender=DecisionNotice)
        override(
            DecisionNoticeOccasion.ASKED.template_key,
            source="Changed: [the question]({{ question.url }}).\n\n" + FACTS,
            variables={"question.url": "Where it opens.", **FACTS_DECLARED},
        )

    monkeypatch.setattr(mail_decision, "retry", retry)
    pre_save.connect(change, sender=DecisionNotice, weak=False)
    mail_decision.push_request(id="row-change", retries=0)
    try:
        with pytest.raises(Retry):
            mail_decision.run(question.pk, "asked")
    finally:
        mail_decision.pop_request()
        pre_save.disconnect(change, sender=DecisionNotice)
    assert asked == [(TemplateRowChanged, ROW_CHANGE_RETRY_COUNTDOWN)]


def test_a_failure_that_is_no_refusal_keeps_its_class_and_none_of_its_words(world: Any, caplog: Any) -> None:
    """A database error's own text may name what was written, an address among it; the run's error does not."""

    question = ask(world, world.reviewer)

    def collide(sender: Any, instance: Any, **kwargs: Any) -> None:
        raise IntegrityError(f"duplicate key value: Key (value)=({world.reviewer.email}) already exists.")

    pre_save.connect(collide, sender=Message, weak=False)
    try:
        with caplog.at_level(logging.DEBUG), pytest.raises(IntegrityError) as failed:
            DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    finally:
        pre_save.disconnect(collide, sender=Message)
    assert "@" not in str(failed.value) and failed.value.__cause__ is None and failed.value.__suppress_context__
    assert "collide" in [frame.name for frame in traceback.extract_tb(failed.value.__traceback__)], "frames kept"
    formatter = logging.Formatter()
    bridge = [record for record in caplog.records if record.name == decision_mail.__name__]
    assert bridge and all("@" not in formatter.format(record) for record in bridge)


def test_a_failure_whose_class_takes_no_one_message_becomes_its_permanent_kind(world: Any) -> None:
    """A ``UnicodeDecodeError`` cannot be made from one message: it is raised as the ``ValueError`` it is."""

    question = ask(world, world.reviewer)

    def undecodable(sender: Any, instance: Any, **kwargs: Any) -> None:
        raise UnicodeDecodeError("utf-8", world.reviewer.email.encode(), 0, 1, "invalid start byte")

    pre_save.connect(undecodable, sender=Message, weak=False)
    try:
        with pytest.raises(ValueError) as failed:
            DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    finally:
        pre_save.disconnect(undecodable, sender=Message)
    assert type(failed.value) is ValueError and not retry_may_cure(failed.value)
    assert "@" not in str(failed.value)
    assert "undecodable" in [frame.name for frame in traceback.extract_tb(failed.value.__traceback__)]


def test_a_default_kit_unset_while_the_run_sends_is_the_deployments_and_stops_the_run(
    world: Any, caplog: Any,
) -> None:
    """The run's own check found a kit; the send's refusal is the deployment's: the run stops there, raised once."""

    question = ask(world, world.reviewer, world.reader)
    kits = apps.get_model("brandkit", "BrandKit")

    def unset(sender: Any, instance: Any, **kwargs: Any) -> None:
        pre_save.disconnect(unset, sender=DecisionNotice)
        with system_context(reason="tests.decisions_messaging.kit"):
            kits.objects.filter(is_default=True).update(is_default=False)

    pre_save.connect(unset, sender=DecisionNotice, weak=False)
    try:
        with caplog.at_level(logging.INFO, logger=decision_mail.__name__), pytest.raises(
            DecisionMailUnsendable,
        ) as refused:
            DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    finally:
        pre_save.disconnect(unset, sender=DecisionNotice)
    assert refused.value.codes == {NO_BRAND_KIT} and refused.value.sources == {RefusalSource.DEPLOYMENT}
    assert len(mailed(question)) == 1, "the person mailed before the kit was unset keeps their mail"
    messages = [record.getMessage() for record in caplog.records if record.name == decision_mail.__name__]
    assert f"Decision {question.pk} asked mail: 1 failed, 1 mailed." in messages, "the third person is never tried"


def test_an_unknown_render_failure_fails_the_run_once(world: Any) -> None:
    question = ask(world, world.reviewer)
    with failing_render(RuntimeError("the engine stopped")), pytest.raises(DecisionMailUnsendable) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert refused.value.codes == {RENDER_FAILED} and refused.value.sources == {RefusalSource.UNKNOWN}
    assert mailed() == []


def test_a_render_that_fails_quoting_the_link_never_lets_its_words_out(world: Any, caplog: Any) -> None:
    """``render_failed`` quotes the exception, here the link: the run's error, logs and store hold none of it."""

    with system_context(reason="tests.decisions_messaging.failing_row"):
        MessageTemplate(
            kind="template", key=DecisionNoticeOccasion.ASKED.template_key, language="en", name="Failing",
            format="markdown", layout="base", subject="A question", preheader="A question",
            source="Open [the question]({{ question.url }}).\n\n{{ question.url|upper }}\n\n" + FACTS,
            variables={"question.url": "Where it opens.", **FACTS_DECLARED},
        ).save()
    question = ask(world, world.reviewer)
    with failing_filter("upper", RuntimeError(f"cannot upper {link(question)}")), caplog.at_level(logging.DEBUG), \
            pytest.raises(DecisionMailUnsendable) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert refused.value.codes == {RENDER_FAILED} and refused.value.sources == {RefusalSource.UNKNOWN}
    assert link(question) not in str(refused.value) and ORIGIN not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__context__ is None, "it holds no reference to the refusal"
    error = refused.value
    logging.getLogger(decision_mail.__name__).error(
        "Decision mail failed.", exc_info=(type(error), error, error.__traceback__),
    )
    formatter = logging.Formatter()
    assert any(record.name == decision_mail.__name__ for record in caplog.records)
    formatted = [formatter.format(record) for record in caplog.records]
    assert not any(ORIGIN in text or "@" in text for text in formatted), "every logger, traceback included"
    with system_context(reason=READ):
        assert mailed() == [] and not Message._base_manager.exists()


def ask_with_choices(world: Any, count: int, **changes: Any) -> Any:
    """Ask one question about the world's order offering ``count`` choices, ``Choice 1`` first."""

    return Decision.objects.ask(DecisionRequest(
        kind="order_review", records=(world.subject,), assignees=(world.reviewer,), requester=world.requester,
        proposal=DecisionProposal(alternatives=[
            {"key": f"c{index}", "label": f"Choice {index}", "outcome": "done"} for index in range(1, count + 1)
        ]),
        **changes,
    ), actor=world.requester)


def choices_line(text: str) -> str:
    (line,) = [line for line in text.splitlines() if line.startswith("Choices: ")]
    return line


@pytest.mark.parametrize("over", [0, 1])
def test_an_asked_mail_names_its_first_choices_and_counts_the_rest(world: Any, over: int) -> None:
    question = ask_with_choices(world, QUESTION_CHOICE_LIMIT + over)
    assert mail_decision(question.pk, "asked") == 2
    ((_subject, text),) = mails(DecisionNotice, world.reviewer, decision=question)
    named = "; ".join(f"Choice {index}" for index in range(1, QUESTION_CHOICE_LIMIT + 1))
    assert choices_line(text) == f"Choices: {named}" + (" and 1 more" if over else "")


def test_the_fullest_digest_of_many_choices_renders_naming_the_first_and_counting_the_rest(world: Any) -> None:
    """Every listed question at its most facts and one choice past the digest's cut: the render's budget holds."""

    facts = full_facts(QUESTION_FACT_LIMIT + 1, value="passed " + "x" * 400)
    for _ in range(DIGEST_QUESTION_LIMIT):
        ask_with_choices(world, DIGEST_CHOICE_LIMIT + 1, context=facts)
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    named = "; ".join(f"Choice {index}" for index in range(1, DIGEST_CHOICE_LIMIT + 1))
    lines = [line for line in text.splitlines() if line.startswith("Choices: ")]
    assert lines == [f"Choices: {named} and 1 more"] * DIGEST_QUESTION_LIMIT


def test_a_template_that_does_not_show_the_link_refuses_the_run_once(world: Any) -> None:
    """What the key must print (its shipped rows' ``must_print``) refuses a body without the question's link: the
    deployment's row is at fault, not a person."""

    with system_context(reason="tests.decisions_messaging.linkless_row"):
        MessageTemplate(
            kind="template", key=DecisionNoticeOccasion.ASKED.template_key, language="en", name="Linkless",
            format="markdown", layout="base", subject="A question", preheader="A question",
            source="A question is waiting for you.", variables={},
        ).save()
    question = ask(world, world.reviewer)
    with pytest.raises(DecisionMailUnsendable) as refused:
        DecisionNotice.objects.mail_decision(question.pk, occasion="asked")
    assert refused.value.codes == {VALUE_NOT_PRINTED} and refused.value.sources == {RefusalSource.TEMPLATE}
    assert ORIGIN not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    assert mailed() == []


@pytest.mark.parametrize(
    ("break_it", "refusal", "runs"),
    [
        pytest.param(
            lambda settings: setattr(settings, "ANGEE_PUBLIC_ORIGIN", ""), ImproperlyConfigured, 1, id="no-origin",
        ),
        pytest.param(
            lambda settings: MessageTemplate.objects.filter(key=DecisionNoticeOccasion.ASKED.template_key).delete(),
            MessageTemplate.DoesNotExist, 1, id="no-template-row",
        ),
        pytest.param(
            lambda settings: setattr(settings, "MAILERS", NO_TRANSPORT), DecisionMailUnsendable, 1,
            id="mail-not-configured",
        ),
        pytest.param(_no_system_channel, SystemChannelMissing, 4, id="system-channel-missing"),
        pytest.param(_system_channel_disconnected, OutboundEmailChannelMissing, 4, id="system-channel-disconnected"),
    ],
)
def test_a_deployment_defect_is_retried_only_when_a_retry_may_cure_it(
    world: Any, settings: Any, break_it: Any, refusal: type[Exception], runs: int,
) -> None:
    """Permanent defects fail one run; a missing system channel, which an operator can restore, is retried."""

    question = ask(world, world.reviewer)
    with system_context(reason="fixtures.load"):
        break_it(settings)
    with runs_of(mail_decision) as started:
        result = mail_decision.apply(kwargs={"decision_id": question.pk, "occasion": "asked"})
    assert len(started) == runs and mailed() == []
    if issubclass(refusal, RETRIED_REFUSALS):
        # Celery keeps a retried refusal as the plain ValidationError it pickles to; its code survives.
        assert refusal_codes(result.result) == {refusal.code}
    else:
        assert isinstance(result.result, refusal)


@pytest.mark.parametrize(("retries", "minutes"), [(0, 5), (1, 15), (2, 40)])
def test_a_channel_refusal_is_retried_minutes_later(
    world: Any, settings: Any, monkeypatch: pytest.MonkeyPatch, retries: int, minutes: int,
) -> None:
    """Each retry Celery is asked for waits long enough for an operator to restore the channel."""

    question = ask(world, world.reviewer)
    with system_context(reason="tests.decisions_messaging.no_channel"):
        _no_system_channel(settings)
    asked: list[Any] = []

    def retry(*, exc: Exception, countdown: int) -> Retry:
        asked.append((type(exc), countdown))
        return Retry(exc=exc, when=countdown)

    monkeypatch.setattr(mail_decision, "retry", retry)
    mail_decision.push_request(id=f"retry-{retries}", retries=retries)
    try:
        with pytest.raises(Retry):
            mail_decision.run(question.pk, "asked")
    finally:
        mail_decision.pop_request()
    assert asked == [(SystemChannelMissing, minutes * 60)]


def test_a_soft_time_limit_stops_the_run_at_once(world: Any) -> None:
    question = ask(world, world.reviewer)
    stopped: list[Any] = []

    def stop(sender: Any, instance: Any, **kwargs: Any) -> None:
        stopped.append(instance.user_id)
        raise SoftTimeLimitExceeded()

    pre_save.connect(stop, sender=DecisionNotice, weak=False)
    try:
        with pytest.raises(SoftTimeLimitExceeded):
            mail_decision(question.pk, "asked")
    finally:
        pre_save.disconnect(stop, sender=DecisionNotice)
    assert stopped == [world.reviewer.pk], "the next person is never tried"
    assert mailed() == []
    with system_context(reason=READ):
        assert not Message._base_manager.exists()


# ---------- the audience of a kind ----------


def test_the_default_audience_is_the_deciders_and_the_only_one_used(settings: Any) -> None:
    assert settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES == {"*": "deciders"}
    assert MailAudience.of("order_review") is MailAudience.DECIDERS
    assert MailAudience.used() == [MailAudience.DECIDERS], "under the default, nobody is checked for admin"
    assert check_audiences() == []


def test_every_kind_falls_under_the_audience_its_lookup_names(world: Any, settings: Any) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {
        "*": "administrators", "Approve order": "deciders", "Approve order above threshold": "administrators",
    }
    kinds = ("Approve order", "Approve order above threshold", "order_review")
    questions = {kind: ask(world, world.reviewer, kind=kind) for kind in kinds}
    assert MailAudience.used() == [MailAudience.DECIDERS, MailAudience.ADMINISTRATORS]
    for audience in MailAudience:
        selected = set(Decision.system_queryset().filter(audience.kinds()).values_list("kind", flat=True))
        assert selected == {kind for kind in kinds if MailAudience.of(kind) is audience}, audience
    assert {kind: MailAudience.of(kind) for kind in questions} == {
        "Approve order": MailAudience.DECIDERS,
        "Approve order above threshold": MailAudience.ADMINISTRATORS,
        "order_review": MailAudience.ADMINISTRATORS,
    }


def test_an_administrator_who_may_not_answer_a_question_is_mailed_about_it_on_no_occasion(
    world: Any, settings: Any,
) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "administrators", "Approve order": "deciders"}
    managed = ask(world, world.reviewer, assigned_only=True, kind="Administrator review")
    assert not Decision.objects.put_to(world.admin).filter(pk=managed.pk).exists()
    assert mail_decision(managed.pk, "asked") == 1
    assert managed.remind() and mail_decision(managed.pk, "reminder") == 1
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 1
    assert all(user_id == world.reviewer.pk for user_id, _occasion in mailed(managed))
    assert mails(DigestNotice, world.admin) == []


def test_under_a_sentence_kind_mapping_an_administrator_who_may_answer_is_mailed(world: Any, settings: Any) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "administrators", "Approve order": "deciders"}
    setup = ask(world, world.reviewer, kind="Approve order above threshold")
    assert setup.with_actor(world.admin).has_access("write")
    assert mail_decision(setup.pk, "asked") == 1 and mailed(setup) == [(world.admin.pk, "asked")]
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 1
    ((_subject, text),) = mails(DigestNotice, world.admin)
    assert link(setup) in text


def test_the_administrators_audience_mails_only_administrators_and_lists_assigned_questions(
    world: Any, settings: Any,
) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "administrators"}
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 1
    assert mailed(question) == [(world.admin.pk, "asked")]
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 1
    ((_subject, text),) = mails(DigestNotice, world.admin)
    assert link(question) in text and mails(DigestNotice, world.reviewer) == []


def test_a_kind_mapped_to_its_deciders_under_an_administrators_default_goes_to_its_deciders(
    world: Any, settings: Any,
) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "administrators", "Approve order": "deciders"}
    approval = ask(world, world.reviewer, kind="Approve order")
    setup = ask(world, world.reviewer)
    assert mail_decision(approval.pk, "asked") == 2 and mail_decision(setup.pk, "asked") == 1
    assert mailed(approval) == [(world.reviewer.pk, "asked"), (world.admin.pk, "asked")]
    assert mailed(setup) == [(world.admin.pk, "asked")]
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    ((_subject, reviewer_text),) = mails(DigestNotice, world.reviewer)
    ((_subject, admin_text),) = mails(DigestNotice, world.admin)
    assert link(approval) in reviewer_text and link(setup) not in reviewer_text
    assert link(approval) in admin_text and link(setup) in admin_text


@pytest.mark.parametrize(
    ("audiences", "named"),
    [
        pytest.param({"*": "deciders", "Approve order": "everyone"}, "'Approve order' to 'everyone'",
                     id="unknown-audience"),
        pytest.param(["deciders"], "is a list", id="not-a-mapping"),
        pytest.param({"": "deciders"}, "'' to 'deciders'", id="empty-kind"),
        pytest.param({"*": None}, "'*' to None", id="no-audience"),
    ],
)
def test_an_invalid_audience_setting_is_refused_at_start_up_naming_the_entry(
    settings: Any, audiences: Any, named: str,
) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = audiences
    (error,) = check_audiences()
    assert error.id == "decisions_messaging.E001" and named in error.msg


def test_the_audience_check_runs_with_the_systems_checks(settings: Any) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "everyone"}
    assert "decisions_messaging.E001" in {message.id for message in run_checks(tags=[Tags.compatibility])}


def test_the_audience_check_accepts_none_and_names_it_among_the_audiences(settings: Any) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "none", "Approve order": "deciders"}
    assert check_audiences() == []
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "nobody"}
    (error,) = check_audiences()
    assert "one of deciders, administrators, none" in error.msg


def mail_scheduled(sent: list[Any], since: int = 0) -> dict[tuple[Any, str], int]:
    """Run each decision mail task scheduled since ``since`` as a worker would; how many people each mailed.

    Every message the runs record is one of those mails.
    """

    with system_context(reason=READ):
        before = Message._base_manager.count()
    outcomes = {
        (kwargs["decision_id"], str(kwargs["occasion"])): mail_decision(**kwargs)
        for name, kwargs in sent[since:] if name == MAIL_DECISION_TASK
    }
    with system_context(reason=READ):
        assert Message._base_manager.count() - before == sum(outcomes.values())
    return outcomes


def test_a_kind_mapped_to_none_is_mailed_on_no_occasion_while_other_kinds_still_are(
    world: Any, settings: Any, sent: list[Any], django_capture_on_commit_callbacks: Any,
) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = {"*": "deciders", "private_review": "none"}
    due = timezone.now() + timedelta(hours=1)
    with django_capture_on_commit_callbacks(execute=True):
        private = ask(world, world.reviewer, kind="private_review", remind_after=due)
        addressed = ask(world, world.reviewer, kind="private_review", assigned_only=True, remind_after=due)
        other = ask(world, world.reviewer, remind_after=due)
    assert mail_scheduled(sent) == {(private.pk, "asked"): 0, (addressed.pk, "asked"): 0, (other.pk, "asked"): 2}

    since = len(sent)
    with django_capture_on_commit_callbacks(execute=True), system_context(reason="tests.decisions_messaging.rephrase"):
        replacement = Decision.objects.supersede(
            private, private.replacement_request(due_at=None, remind_after=due), actor=world.requester,
            reason="Rephrased",
        )
    assert mail_scheduled(sent, since) == {(replacement.pk, "asked"): 0}

    since = len(sent)
    with django_capture_on_commit_callbacks(execute=True):
        assert remind_due(timestamp=int((due + timedelta(minutes=1)).timestamp())) == 3
    assert mail_scheduled(sent, since) == {
        (replacement.pk, "reminder"): 0, (addressed.pk, "reminder"): 0, (other.pk, "reminder"): 2,
    }
    assert mailed(private) == mailed(addressed) == mailed(replacement) == []
    assert mailed(other) == [
        (world.reviewer.pk, "asked"), (world.admin.pk, "asked"),
        (world.reviewer.pk, "reminder"), (world.admin.pk, "reminder"),
    ]

    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    for person in (world.reviewer, world.admin):
        ((_subject, text),) = mails(DigestNotice, person)
        assert link(other) in text
        assert link(addressed) not in text and link(replacement) not in text


@pytest.mark.parametrize(
    "audiences",
    [
        pytest.param({"*": "deciders", "private_review": "none"}, id="one-kind"),
        pytest.param({"*": "none", "Approve order": "deciders", "Approve order above threshold": "administrators"},
                     id="every-other-kind"),
    ],
)
def test_none_wins_over_addressing_from_both_sides(world: Any, settings: Any, audiences: dict[str, str]) -> None:
    settings.ANGEE_DECISIONS_MESSAGING_AUDIENCES = audiences
    kinds = ("private_review", "Approve order", "Approve order above threshold", "order_review")
    questions = [
        ask(world, world.reviewer, kind=kind, assigned_only=addressed) for kind in kinds for addressed in (False, True)
    ]
    unmailed = {question.pk for question in questions if audiences.get(question.kind, audiences["*"]) == "none"}
    assert unmailed and {
        question.pk for question in questions
        if MailAudience.of(question.kind, assigned_only=question.assigned_only) is MailAudience.NONE
    } == unmailed
    for audience in MailAudience:
        selected = set(Decision.system_queryset().filter(audience.kinds()).values_list("pk", flat=True))
        assert selected == {
            question.pk for question in questions
            if MailAudience.of(question.kind, assigned_only=question.assigned_only) is audience
        }, audience

    assert {question.pk for question in questions if mail_decision(question.pk, "asked") == 0} == unmailed
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    digests = "".join(text for person in (world.reviewer, world.admin) for _title, text in mails(DigestNotice, person))
    assert {question.pk for question in questions if link(question) not in digests} == unmailed


# ---------- the facts a person is shown ----------


def test_a_mail_shows_the_facts_its_reader_may_see(world: Any) -> None:
    statement = vault_for(world.requester, name="Bank statement")
    write_relationships([RelationshipTuple(to_object_ref(statement), "viewer", to_subject_ref(world.reviewer))])
    context = DecisionContext(reason="Check the order", facts=(
        DecisionFact(pointer="/supplier", label="Supplier", value="Acme Ltd", authority="source"),
        DecisionFact(pointer="/amount", label="Amount", value=1234.5, authority="correction",
                     widget="money", row={"currency": "EUR"}),
        DecisionFact(pointer="/paid", label="Paid", value=False, authority="unverified",
                     evidence=(DecisionRecordReference.of(statement),)),
    ))
    question = ask(world, world.reviewer, context=context)
    revoke(statement, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    ((_subject, admin_text),) = mails(DecisionNotice, world.admin, decision=question)
    ((_subject, reviewer_text),) = mails(DecisionNotice, world.reviewer, decision=question)
    assert "Supplier | Acme Ltd\nAmount | 1234.5\nPaid | no" in admin_text
    assert "Set by a person: Amount" in admin_text and "Not confirmed: Paid" in admin_text
    assert "Supplier | Acme Ltd\nAmount | 1234.5" in reviewer_text and "Set by a person: Amount" in reviewer_text
    assert "Paid" not in reviewer_text, "its evidence is unreadable now"
    assert "(" not in admin_text.split("Supplier | Acme Ltd")[1].split("Set by a person")[0], "a value is a value"


def test_one_overlong_fact_is_cut_and_its_question_still_mailed(world: Any) -> None:
    question = ask(world, world.reviewer, context=full_facts(1, value="x" * (VALUE_STRING_LIMIT + 1)))
    assert mail_decision(question.pk, "asked") == 2
    ((_subject, text),) = mails(DecisionNotice, world.reviewer, decision=question)
    (line,) = [line for line in text.splitlines() if line.startswith("Check 1 | ")]
    assert line == f"Check 1 | {'x' * (FACT_TEXT_LIMIT - 1)}…"


def test_an_asked_mail_keeps_far_more_of_each_fact_than_a_digest_does(world: Any) -> None:
    """An order's checklist of eleven facts with long detail: one question has the digest's whole budget to itself."""

    detail = "detail " + "x" * VALUE_STRING_LIMIT
    question = ask(world, world.reviewer, context=full_facts(11, value=detail))
    assert mail_decision(question.pk, "asked") == 2
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2

    ((_subject, asked_text),) = mails(DecisionNotice, world.reviewer, decision=question)
    ((_subject, digest_text),) = mails(DigestNotice, world.reviewer)
    asked = [line.partition(" | ")[2] for line in asked_text.splitlines() if line.startswith("Check ")]
    digested = [line.partition(": ")[2] for line in digest_text.splitlines() if line.startswith("- Check ")]
    assert len(asked) == len(digested) == 11
    assert all(line == f"{detail[:FACT_TEXT_LIMIT - 1]}…" for line in asked)
    assert all(line == f"{detail[:DIGEST_FACT_TEXT_LIMIT - 1]}…" for line in digested)
    assert FACT_TEXT_LIMIT >= DIGEST_QUESTION_LIMIT * DIGEST_FACT_TEXT_LIMIT


def test_long_reasons_are_cut_per_occasion_and_the_digest_still_renders(world: Any) -> None:
    """Ten 6,000-character reasons are past a digest's whole budget; each mail cuts them to its occasion's length."""

    reason = "because " + "z" * 6_000
    questions = [
        ask(world, world.reviewer, context=DecisionContext(reason=reason)) for _ in range(DIGEST_QUESTION_LIMIT)
    ]
    longest = ask(world, world.reviewer, context=DecisionContext(reason="w" * (VALUE_STRING_LIMIT + 1)))
    assert mail_decision(longest.pk, "asked") == 2
    ((_subject, asked_text),) = mails(DecisionNotice, world.reviewer, decision=longest)
    assert f"{'w' * (REASON_TEXT_LIMIT - 1)}…" in asked_text and "w" * REASON_TEXT_LIMIT not in asked_text

    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    assert text.count(f"{reason[:DIGEST_REASON_TEXT_LIMIT - 1]}…") == DIGEST_QUESTION_LIMIT
    assert all(link(question) in text for question in questions), "the one mailed today is listed last, past the cap"
    assert DIGEST_QUESTION_LIMIT * DIGEST_REASON_TEXT_LIMIT * 4 <= VALUES_JSON_LIMIT


def test_the_fullest_asked_mail_renders(world: Any) -> None:
    """The most facts one question shows, each label and value as long as a value may be, cut and mailed."""

    long = "y" * VALUE_STRING_LIMIT
    context = DecisionContext(reason="The order's checks", facts=tuple(
        DecisionFact(pointer=f"/checks/{index}", label=f"{index} {long}", value=long, authority="source")
        for index in range(1, QUESTION_FACT_LIMIT + 2)
    ))
    question = ask(world, world.reviewer, context=context)
    assert mail_decision(question.pk, "asked") == 2
    ((_subject, text),) = mails(DecisionNotice, world.reviewer, decision=question)
    lines = [line for line in text.splitlines() if " | " in line and long[:50] in line]
    assert len(lines) == QUESTION_FACT_LIMIT and "And 1 more fact in the app." in text
    assert lines[0] == f"{f'1 {long}'[:FACT_TEXT_LIMIT - 1]}… | {long[:FACT_TEXT_LIMIT - 1]}…"


def test_a_question_with_an_orders_checklist_renders_whole_in_the_asked_mail_and_the_digest(world: Any) -> None:
    question = ask(world, world.reviewer, context=full_facts(11))
    assert mail_decision(question.pk, "asked") == 2
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    ((_subject, asked_text),) = mails(DecisionNotice, world.reviewer, decision=question)
    ((_subject, digest_text),) = mails(DigestNotice, world.reviewer)
    assert all(f"Check {index} | passed" in asked_text for index in range(1, 12)) and "more fact" not in asked_text
    assert all(f"- Check {index}: passed" in digest_text for index in range(1, 12)) and "more fact" not in digest_text


# ---------- facts as tables ----------


def data_tables(html: str) -> list[dict[str, Any]]:
    """The data tables a mail's HTML holds, in order, as html5lib reads them: each one's name, headings and rows."""

    root = html5lib.parse(html, namespaceHTMLElements=False)
    return [
        {"caption": table.get("aria-label"), "columns": ["".join(head.itertext()) for head in table.iter("th")],
         "rows": [["".join(cell.itertext()) for cell in row.iter("td")]
                  for row in table.iter("tr") if row.find("td") is not None]}
        for table in root.iter("table") if table.get("role") != "presentation"
    ]


def plain(label: str, value: Any, authority: str = "source") -> DecisionFact:
    return DecisionFact(pointer=f"/{label.lower()}", label=label, value=value, authority=authority)


def table(label: str, columns: tuple[str, ...], rows: list[list[Any]], authority: str = "source") -> DecisionFact:
    return DecisionFact(pointer=f"/{label.lower()}", label=label, value=rows, columns=columns, authority=authority)


def asked_mail(world: Any, *facts: DecisionFact, reason: str = "") -> tuple[str, str]:
    """The plain text and HTML of the asked mail the reviewer gets about a question of ``facts``."""

    question = ask(world, world.reviewer, context=DecisionContext(reason=reason, facts=facts))
    assert mail_decision(question.pk, "asked") == 2
    ((_subject, text),) = mails(DecisionNotice, world.reviewer, decision=question)
    (html,) = html_of(DecisionNotice, world.reviewer, decision=question)
    return text, html


def test_an_asked_mail_shows_its_facts_in_order_as_two_column_tables_and_captioned_tables(world: Any) -> None:
    text, html = asked_mail(
        world,
        plain("Supplier", "Acme Ltd"),
        plain("Number", "INV-7"),
        table("Lines", ("Description", "Quantity"), [["Tuning", 1], ["Strings", None]], authority="unverified"),
        plain("Total", "135.00", authority="correction"),
    )
    assert data_tables(html) == [
        {"caption": "", "columns": [], "rows": [["Supplier", "Acme Ltd"], ["Number", "INV-7"]]},
        {"caption": "Lines", "columns": ["Description", "Quantity"],
         "rows": [["Tuning", "1"], ["Strings", "—"]]},
        {"caption": "", "columns": [], "rows": [["Total", "135.00"]]},
    ]
    lines = [line for line in text.splitlines() if line]
    start = lines.index("Supplier | Acme Ltd")
    assert lines[start:start + 9] == [
        "Supplier | Acme Ltd", "Number | INV-7",
        "Lines", "Description | Quantity", "Tuning | 1", "Strings | —",
        "Total | 135.00",
        "Not confirmed: Lines", "Set by a person: Total",
    ]
    assert "more row" not in text and "more fact" not in text


def test_a_table_fact_with_no_rows_reads_a_dash_under_its_headings(world: Any) -> None:
    text, html = asked_mail(world, table("Deliveries", ("Delivery", "Status"), []), plain("Total", "135.00"))
    assert data_tables(html) == [
        {"caption": "Deliveries", "columns": ["Delivery", "Status"], "rows": [["—", ""]]},
        {"caption": "", "columns": [], "rows": [["Total", "135.00"]]},
    ]
    lines = [line for line in text.splitlines() if line]
    start = lines.index("Deliveries")
    assert lines[start:start + 4] == ["Deliveries", "Delivery | Status", "—", "Total | 135.00"]
    assert "more row" not in text and "more fact" not in text


def test_a_table_fact_whose_first_row_no_longer_fits_is_left_out_and_counted() -> None:
    """Never its headings over "And N more rows": a table the mail draws shows a row, its first or the empty one."""

    nine = tuple("ABCDEFGHI")
    filler = table("Filler", nine, [list(nine)] * (QUESTION_CELL_LIMIT // 10 - 1))
    left = QUESTION_CELL_LIMIT - 9 - 10 * (QUESTION_CELL_LIMIT // 10 - 1)
    assert 0 < left < 3, "room for a one-column table's heading, not for its row"
    for late in (table("Late", ("Note",), [["n"]]), table("Late", ("Note",), [])):
        tables, dropped = decision_mail.fact_tables([filler, late], text_limit=FACT_TEXT_LIMIT)
        assert [found["caption"] for found in tables] == ["Filler"] and dropped == 1


def test_a_table_fact_shows_its_first_rows_and_counts_the_rest(world: Any) -> None:
    lines = [[f"Line {index}"] for index in range(1, TABLE_ROW_LIMIT + 2)]
    text, html = asked_mail(world, table("Lines", ("Line",), lines))
    (drawn,) = data_tables(html)
    assert drawn["rows"] == lines[:TABLE_ROW_LIMIT]
    assert "And 1 more row in the app." in text and "And 1 more row in the app." in html
    assert f"Line {TABLE_ROW_LIMIT + 1}" not in text + html


def test_a_questions_tables_share_one_cell_budget_and_say_what_they_leave_out(world: Any) -> None:
    """146 for the first table, 48 for six rows of the second, and the third's ten headings no longer fit."""

    wide = ("A", "B", "C", "D", "E", "F")

    def rows(name: str, count: int, width: int = 6) -> list[list[Any]]:
        return [[f"{name}{row}.{column}" for column in range(width)] for row in range(count)]

    text, html = asked_mail(
        world,
        table("First", wide, rows("f", TABLE_ROW_LIMIT)),
        table("Second", wide, rows("s", TABLE_ROW_LIMIT)),
        table("Third", tuple("GHIJKLMNOP"), rows("t", 1, width=10)),
        plain("After", "kept"),
    )
    first, second, after = data_tables(html)
    assert len(first["rows"]) == TABLE_ROW_LIMIT and len(second["rows"]) == 6
    assert 6 + TABLE_ROW_LIMIT * 7 + 6 + 6 * 7 <= QUESTION_CELL_LIMIT < 6 + TABLE_ROW_LIMIT * 7 + 6 + 7 * 7 + 10
    assert after == {"caption": "", "columns": [], "rows": [["After", "kept"]]}
    assert "Third" not in text and "t0.0" not in text
    for form in (text, html):
        assert "And 14 more rows in the app." in form and "And 1 more fact in the app." in form


def test_twelve_plain_facts_a_six_column_table_and_a_three_column_table_show_within_the_cell_limit(
    world: Any,
) -> None:
    """The example ``QUESTION_CELL_LIMIT`` states: a six-column table of 25 rows shows its first twenty, and a
    three-column table of twelve shows whole after it."""

    fields = [plain(f"Field {index}", f"Value {index}") for index in range(1, 13)]
    lines = table(
        "Order lines", ("Description", "Quantity", "Unit price", "Discount", "Taxes", "Subtotal"),
        [[f"Concert grand tuning and voicing, visit {index}", index, "120.00", None, "VAT 21%", "145.20"]
         for index in range(1, 26)],
    )
    deliveries = table(
        "Deliveries", ("Delivery", "Status", "Note"),
        [[f"Delivery {index}", "Received", f"Parcel {index} arrived complete and matches the packing list."]
         for index in range(1, 13)],
    )
    text, html = asked_mail(world, *fields, lines, deliveries)
    drawn = data_tables(html)
    assert [found["caption"] for found in drawn] == ["", "Order lines", "Deliveries"]
    assert drawn[0]["rows"] == [[f"Field {index}", f"Value {index}"] for index in range(1, 13)]
    assert drawn[1]["rows"] == [
        [f"Concert grand tuning and voicing, visit {index}", str(index), "120.00", "—", "VAT 21%", "145.20"]
        for index in range(1, TABLE_ROW_LIMIT + 1)
    ]
    assert drawn[2]["rows"] == [[f"Delivery {index}", "Received", f"Parcel {index} arrived complete and matches the "
                                 f"packing list."] for index in range(1, 13)]
    assert "…" not in text and "And 5 more rows in the app." in text and "more fact" not in text


def test_the_headings_and_cells_share_what_the_plain_facts_leave_the_longest_cut_first() -> None:
    note = plain("Note", "n" * 2_000)
    big = table("Big", tuple("ABCDEF"), [["ok", *["x" * 1_000] * 5] for _ in range(TABLE_ROW_LIMIT)])
    (run, drawn), dropped = decision_mail.fact_tables([note, big], text_limit=FACT_TEXT_LIMIT)
    assert dropped == 0 and run["rows"] == [["Note", f"{'n' * (FACT_TEXT_LIMIT - 1)}…"]], "plain values keep their cut"
    share = 2 * QUESTION_FACT_LIMIT * FACT_TEXT_LIMIT - len("Note") - FACT_TEXT_LIMIT - len("Big")
    longest = (share - 6 - 2 * TABLE_ROW_LIMIT) // (5 * TABLE_ROW_LIMIT)
    assert drawn["columns"] == list("ABCDEF")
    assert drawn["rows"] == [["ok", *[f"{'x' * (longest - 1)}…"] * 5]] * TABLE_ROW_LIMIT
    assert sum(len(text) for row in (drawn["columns"], *drawn["rows"]) for text in row) <= share


def fullest_facts(shape: str, letter: str) -> list[DecisionFact]:
    """The facts of one fullest shape, every text as long as a value may be and written in ``letter``."""

    long = letter * VALUE_STRING_LIMIT
    plains = [plain(f"{index} {long}", long) for index in range(14)]
    if shape == "plain":
        return [*plains, plain(f"14 {long}", long)]
    if shape == "table":
        return [*plains, table(long, tuple(long for _ in range(6)), [[long] * 6] * 30, authority="unverified")]
    if shape == "headings":
        return [*plains, table(long, tuple(long for _ in range(QUESTION_CELL_LIMIT)), [[long] * QUESTION_CELL_LIMIT])]
    if shape == "cells":  # the most cells a question shows: 9 headings and 19 rows of 9, 9 + 19 x 10 = 199
        return [*plains, table(long, tuple(long for _ in range(9)), [[long] * 9] * 19)]
    return [plain(f"{index} {long}", long) if index % 2 == 0 else table(long, tuple(long for _ in range(28)),
                                                                          [[long] * 28] * 3)
            for index in range(QUESTION_FACT_LIMIT)]


FULLEST_SHAPES = ["plain", "table", "headings", "cells", "alternating"]
LETTERS = {"ascii": "y", "ampersand": "&", "apostrophe": "'", "equals": "=", "cjk": "語"}
"""Text written as one letter: plain ASCII, the two characters HTML escapes longest, the one printable ASCII character
quoted-printable writes in three bytes (``=3D``), and CJK, three bytes of UTF-8 and nine quoted-printable."""


@pytest.mark.parametrize("letter", LETTERS.values(), ids=LETTERS.keys())
@pytest.mark.parametrize("shape", FULLEST_SHAPES)
def test_the_fullest_asked_mail_sends_whatever_its_text(world: Any, shape: str, letter: str) -> None:
    """Every text as long as a value may be, in any alphabet: the JSON, value item, render and output caps hold.

    Measured as the walker measures a mail (``html_size``), text that quoted-printable writes as itself (printable
    ASCII but ``=``) stays under Gmail's clipping size at every limit, and so does text the HTML escapes, since the
    cuts count what it prints. Text it writes longer does not: ``=`` takes three bytes and a CJK character nine, so
    such a mail at the limits clips, as the README says.
    """

    text, html = asked_mail(world, *fullest_facts(shape, letter), reason=letter * (VALUE_STRING_LIMIT + 1))
    assert "Open the decision" in text
    as_itself = quopri.encodestring(letter.encode()) == letter.encode()
    assert (html_size(html) < SIZE_WARNING_BYTES) is as_itself, html_size(html)


def test_a_text_is_cut_by_what_it_prints_combining_marks_and_escapes_counted() -> None:
    """A hostile label of 10,040 code points, 40 letters under 500 combining marks each, prints no more than the cut."""

    hostile = ("ab" + "\u0301" * 500) * 20
    for limit in (FACT_TEXT_LIMIT, DIGEST_FACT_TEXT_LIMIT, 1):
        assert decision_mail.printed_length(decision_mail.cut(hostile, limit)) <= limit
    assert decision_mail.cut("&" * 10, 11) == "&&…" and decision_mail.printed_length("&&…") == 11
    assert decision_mail.cut("plain words", FACT_TEXT_LIMIT) == "plain words"
    # The cut falls where wbr's breaks may: never before a combining mark, never beside a zero-width joiner.
    assert decision_mail.cut("abe\u0301cd", 4) == "ab…"
    assert decision_mail.cut("a\U0001f469\u200d\U0001f467bc", 4) == "a…"


def test_a_question_of_hostile_labels_and_cells_still_mails(world: Any) -> None:
    """Each text 10,040 code points that Django's Truncator would keep whole: cut by what they print, the mail sends."""

    hostile = ("ab" + "\u0301" * 500) * 20
    facts = [plain(f"{index}{hostile}", hostile) for index in range(14)]
    text, _html = asked_mail(world, *facts, table(hostile, ("A", "B"), [[hostile, hostile]] * TABLE_ROW_LIMIT))
    assert "Open the decision" in text


def test_an_override_that_leaves_the_facts_out_is_refused_never_mailed_without_them(world: Any) -> None:
    """The reviewer's probe: a part written before tables loops question.facts, which an asked mail leaves empty.

    The asked and reminder keys must print their table cells, so the walk refuses the mail rather than sending it
    without its facts; an override of the template itself is refused at save.
    """

    with system_context(reason="tests.decisions_messaging.old_template"):
        asked = MessageTemplate.objects.override(
            MessageTemplate.objects.effective("template", DecisionNoticeOccasion.ASKED.template_key))
        asked.source = "Open [the question]({{ question.url }}).\n\n{% for fact in question.facts %}{{ fact.value }} " \
                       "{% endfor %}"
        with pytest.raises(ValidationError) as saved:
            asked.full_clean()
        asked.delete()
    assert "does not print question.tables.*.rows.*.*" in " ".join(saved.value.messages)
    with system_context(reason="tests.decisions_messaging.old_part"):
        shipped = MessageTemplate.objects.effective("part", "decisions_messaging.question")
        part = MessageTemplate.objects.override(shipped)
        part.source = (
            "**{{ question.title }}**\n\n{% for fact in question.facts %}\n\n- {{ fact.label }}: {{ fact.value }}"
            '\n\n{% endfor %}\n\n{% include "blocks/button" with label="Open the decision" url=question.url only %}'
        )
        part.save()
    question = ask(world, world.reviewer, context=DecisionContext(facts=(plain("Supplier", "Acme Ltd"),)))
    with pytest.raises(DecisionMailUnsendable) as refused:
        mail_decision(question.pk, "asked")
    assert VALUE_NOT_PRINTED in refused.value.codes and RefusalSource.TEMPLATE in refused.value.sources
    with system_context(reason=READ):
        assert mailed() == [] and not Message._base_manager.exists()


def test_the_stated_worst_case_renders_within_the_renders_and_value_items(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Choices and records at their limits, eight plain facts alternating with seven one-column tables of 20 rows.

    The tables spend the whole cell budget, so the mail's renders and value items reach what ``QUESTION_CELL_LIMIT``
    states, under the engine's 500 each.
    """

    records = tuple(vault_for(world.requester, name=f"Order {index}") for index in range(QUESTION_RECORD_LIMIT + 1))
    write_relationships([
        RelationshipTuple(to_object_ref(record), "viewer", to_subject_ref(world.reviewer)) for record in records
    ])
    facts = [plain(f"Field {index}", "x") if index % 2 == 0 else table(f"Table {index}", ("Line",), [["x"]] * 20)
             for index in range(QUESTION_FACT_LIMIT)]
    question = Decision.objects.ask(DecisionRequest(
        kind="order_review", records=records, assignees=(world.reviewer,), requester=world.requester,
        proposal=DecisionProposal(alternatives=[
            {"key": f"c{index}", "label": f"Choice {index}", "outcome": "done"}
            for index in range(QUESTION_CHOICE_LIMIT + 5)
        ]),
        context=DecisionContext(facts=tuple(facts)),
    ), actor=world.requester)
    passes: list[Any] = []
    spend = RenderBudget.spend
    monkeypatch.setattr(RenderBudget, "spend", lambda budget: passes.append(budget) or spend(budget))
    assert mail_decision(question.pk, "asked") == 2
    renders = max(budget.limits["iterations"] - budget.left["iterations"] for budget in passes)
    with system_context(reason=READ):
        row = Decision.objects.with_actor(world.reviewer).get(pk=question.pk)
    shared = decision_mail.shared_values(row, origin=ORIGIN, choice_limit=QUESTION_CHOICE_LIMIT)
    values = decision_mail.mail_values(world.reviewer, {"question": decision_mail.question_values(
        row, world.reviewer, shared, text_limit=FACT_TEXT_LIMIT, reason_limit=REASON_TEXT_LIMIT, tables=True)})

    def items(value: Any) -> int:
        if isinstance(value, dict):
            return sum(items(item) for item in value.values())
        return len(value) + sum(items(item) for item in value) if isinstance(value, list) else 0

    assert len(values["question"]["choices"]) == QUESTION_CHOICE_LIMIT
    assert len(values["question"]["records"]) == QUESTION_RECORD_LIMIT
    assert 380 <= renders <= 390 < RENDER_ITERATION_LIMIT
    assert 360 <= items(values) <= 376 < VALUE_ITEMS_LIMIT


def test_a_digest_lists_a_table_fact_as_one_line_of_its_text_form(world: Any) -> None:
    rows = [["Tuning", 1], ["Strings", 2]]
    question = ask(world, world.reviewer, context=DecisionContext(facts=(
        plain("Supplier", "Acme Ltd"),
        table("Lines", ("Description", "Quantity"), rows, authority="correction"),
        table("Notes", ("Note",), [["z" * 100]] * 50),
        table("Deliveries", ("Delivery",), []),
    )))
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    (html,) = html_of(DigestNotice, world.reviewer)
    assert "- Supplier: Acme Ltd" in text and "- Lines: Tuning · 1; Strings · 2\n" in text
    assert "Set by a person: Lines" in text
    (notes,) = [line for line in text.splitlines() if line.startswith("- Notes: ")]
    assert notes == f"- Notes: {('; '.join(['z' * 100] * 50))[:DIGEST_FACT_TEXT_LIMIT - 1]}…"
    assert "- Deliveries: —" in text, "a table with no rows reads a dash"
    assert data_tables(html) == [] and "Description" not in text and link(question) in text


# ---------- the daily digest ----------


def test_each_person_gets_one_digest_listing_the_open_questions_put_to_them(world: Any) -> None:
    first = ask(world, world.reviewer)
    unassigned = ask(world)
    due = ask(world, world.reviewer, due_at=timezone.now() + timedelta(days=2))
    answered = ask(world, world.reviewer)
    answered.decide(actor=world.reviewer, chosen=["confirm"])
    now = timezone.now()
    assert DigestNotice.objects.mail_digests(now=now) == 2
    ((subject, text),) = mails(DigestNotice, world.reviewer)
    assert subject == "2 decisions waiting for you" and "2 questions are waiting for your decision." in text
    assert link(due) in text and link(first) in text and text.index(link(due)) < text.index(link(first))
    assert link(unassigned) not in text and link(answered) not in text
    ((_subject, admin_text),) = mails(DigestNotice, world.admin)
    assert all(link(question) in admin_text for question in (first, unassigned, due)), "the admin arm decides them all"
    assert link(answered) not in admin_text
    assert mails(DigestNotice, world.requester) == mails(DigestNotice, world.reader) == []
    with system_context(reason=READ):
        assert set(DigestNotice.objects.values_list("user_id", "day")) == {
            (world.reviewer.pk, now.astimezone(UTC).date()), (world.admin.pk, now.astimezone(UTC).date()),
        }


def test_a_second_run_the_same_day_mails_nobody_and_the_next_day_mails_again(world: Any) -> None:
    ask(world, world.reviewer)
    now = datetime.combine(timezone.now().astimezone(UTC).date(), datetime.min.time(), UTC) + timedelta(hours=1)
    assert DigestNotice.objects.mail_digests(now=now) == 2
    assert DigestNotice.objects.mail_digests(now=now + timedelta(hours=20)) == 0
    assert DigestNotice.objects.mail_digests(now=now + timedelta(days=1)) == 2
    assert len(mails(DigestNotice, world.reviewer)) == 2


def test_a_person_with_no_open_question_gets_nothing(world: Any) -> None:
    question = ask(world, world.reviewer)
    question.decide(actor=world.reviewer, chosen=["decline"])
    assert DigestNotice.objects.mail_digests(now=timezone.now()) == 0
    with system_context(reason=READ):
        assert not DigestNotice.objects.exists()


def test_a_person_mailed_every_waiting_question_within_a_day_gets_no_digest_until_one_is_new(world: Any) -> None:
    first, second = ask(world, world.reviewer), ask(world, world.reviewer)
    assert mail_decision(first.pk, "asked") == 2
    assert second.remind() and mail_decision(second.pk, "reminder") == 2
    now = timezone.now()
    assert DigestNotice.objects.mail_digests(now=now) == 0
    third = ask(world, world.reviewer)
    assert DigestNotice.objects.mail_digests(now=now) == 2
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    assert all(link(question) in text for question in (first, second, third))
    assert text.index(link(third)) < text.index(link(first)), "the question not yet mailed comes first"


def test_a_question_not_yet_mailed_is_listed_even_when_the_limit_leaves_others_out(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(decision_mail, "DIGEST_QUESTION_LIMIT", 1)
    told = ask(world, world.reviewer, due_at=timezone.now() + timedelta(days=1))
    assert mail_decision(told.pk, "asked") == 2
    new = ask(world, world.reviewer)
    assert DigestNotice.objects.mail_digests(now=timezone.now()) == 2
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    assert link(new) in text and link(told) not in text and "1 more is waiting in the app." in text


def test_an_asked_mail_older_than_a_day_leaves_its_question_in_the_digest(world: Any) -> None:
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    assert DigestNotice.objects.mail_digests(now=timezone.now()) == 0
    assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2)) == 2
    ((_subject, text),) = mails(DigestNotice, world.reviewer)
    assert link(question) in text


def test_a_refused_address_gets_no_digest_and_the_others_still_go(world: Any) -> None:
    ask(world, world.reviewer)
    ask(world)
    with system_context(reason="tests.decisions_messaging.address"):
        get_user_model().objects.filter(pk=world.reviewer.pk).update(email="")
    assert DigestNotice.objects.mail_digests(now=timezone.now()) == 1
    assert mails(DigestNotice, world.reviewer) == [] and len(mails(DigestNotice, world.admin)) == 1


def test_a_digest_lists_at_most_its_limit_due_first_and_counts_the_rest(world: Any) -> None:
    """The worst digest the bounds admit renders: every listed question with the most facts, each one long."""

    facts = full_facts(QUESTION_FACT_LIMIT + 1, value="passed " + "x" * 400)
    undated = [ask(world, world.reviewer, context=facts) for _ in range(DIGEST_QUESTION_LIMIT)]
    due = ask(world, world.reviewer, due_at=timezone.now() + timedelta(days=3), context=facts)
    assert DigestNotice.objects.mail_digests(now=timezone.now()) == 2
    ((subject, text),) = mails(DigestNotice, world.reviewer)
    total = DIGEST_QUESTION_LIMIT + 1
    assert subject == f"{total} decisions waiting for you"
    assert f"{total} questions are waiting for your decision." in text and "1 more is waiting in the app." in text
    assert text.index(link(due)) < text.index(link(undated[0]))
    assert all(link(question) in text for question in undated[:-1]) and link(undated[-1]) not in text
    assert text.count("Check 1: passed") == DIGEST_QUESTION_LIMIT and "And 1 more fact in the app." in text
    assert f"Check 15: passed {'x' * (DIGEST_FACT_TEXT_LIMIT - len('passed ') - 1)}…" in text


def test_a_digest_reads_its_questions_labels_contexts_and_askers_in_one_batch_each(world: Any) -> None:
    """A digest costs the same statements for three listed questions, six or ten: no read per question.

    The first run also reads what every later one keeps, and the message a longer body
    makes writes a few more of messaging's stored fragments, so the pin starts at three.
    """

    facts = full_facts(3, world.subject)
    costs = []
    for day, count in enumerate((1, 3, 6, DIGEST_QUESTION_LIMIT), start=1):
        while Decision.system_queryset().open().count() < count:
            ask(world, world.reviewer, context=facts)
        with CaptureQueriesContext(connection) as captured:
            assert DigestNotice.objects.mail_digests(now=timezone.now() + timedelta(days=2 * day)) == 2
        costs.append(len(captured))
    assert costs[1] == costs[2] == costs[3], costs


def test_decision_mail_enables_scheduled_reminders(settings: Any) -> None:
    assert apps.is_installed("angee.decisions_celery")
    assert settings.CELERY_BEAT_SCHEDULE["decisions.remind_due"]["task"] == "decisions.remind_due"


def test_the_beat_runs_the_digest_task_and_its_timestamp_names_the_day(world: Any, settings: Any) -> None:
    assert settings.CELERY_BEAT_SCHEDULE[MAIL_DIGESTS_TASK]["task"] == mail_digests.name
    ask(world, world.reviewer)
    assert mail_digests(timestamp=int(datetime(2027, 1, 2, 7, tzinfo=UTC).timestamp())) == 2
    with system_context(reason=READ):
        assert DigestNotice.objects.get(user=world.reviewer).day == date(2027, 1, 2)


# ---------- what reaches the outbox ----------


def test_the_mail_reaches_the_outbox_with_the_question_link_and_its_choices(world: Any) -> None:
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    with system_context(reason=READ):
        notice = DecisionNotice.objects.get(decision=question, user=world.reviewer)
        message = Message._base_manager.get(pk=notice.message_id)
    assert message.created_by_id is None, "unattended system work names no causing actor"
    assert deliver_message(message._meta.label_lower, message.pk, message.external_id)["delivered"]
    wire = message_from_bytes(mail.outbox[-1].message().as_bytes(), policy=email.policy.default)
    assert (str(wire["From"]), str(wire["To"])) == (SENDER, world.reviewer.email)
    assert str(wire["Subject"]) == "A decision is waiting for you: Order review"
    for form in (part.get_content() for part in wire.iter_parts()):
        assert link(question) in form and "Catering order" in form
        assert all(choice in form for choice in CHOICES)


def test_a_purged_message_keeps_its_notice_so_nobody_is_mailed_again(world: Any) -> None:
    question = ask(world, world.reviewer)
    assert mail_decision(question.pk, "asked") == 2
    with system_context(reason="tests.decisions_messaging.purge"):
        Message._base_manager.filter(pk__in=DecisionNotice.objects.values("message_id")).delete()
        assert set(DecisionNotice.objects.values_list("message_id", flat=True)) == {None}
    assert mail_decision(question.pk, "asked") == 0
