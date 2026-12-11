"""The asking owner replaces an open question atomically; escalation is a replacement with new assignees."""

from contextlib import nullcontext
from datetime import timedelta

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.base.models.locks import StaleRevisionError
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.decisions.signals import decision_answered
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.testing.drivers import load_workflow, run_until, start_run

Decision = apps.get_model("decisions", "Decision")
StepRun = apps.get_model("workflows", "StepRun")


@pytest.fixture
def asked(db):
    requester, reviewer, lead = (
        create_user(name, audience="member") for name in ("sp-requester", "sp-reviewer", "sp-lead")
    )
    subject = vault_for(requester, name="Venue hold")
    write_relationships(
        [RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(person)) for person in (reviewer, lead)]
    )
    question = Decision.objects.ask(request(subject, requester, reviewer), actor=requester)
    return requester, reviewer, lead, subject, question


def request(subject, requester, *assignees):
    return DecisionRequest(
        kind="hold_review",
        records=(subject,),
        assignees=assignees,
        requester=requester,
        proposal=DecisionProposal(
            alternatives=[
                {"key": "keep", "label": "Keep the hold", "outcome": "kept"},
                {"key": "release", "label": "Release it", "outcome": "released"},
            ]
        ),
    )


def supersede(question, replacement_request, *, actor, reason="Escalated", **held_by):
    with system_context(reason="tests.decisions.supersede"):
        return Decision.objects.supersede(question, replacement_request, actor=actor, reason=reason, **held_by)


def test_escalation_replaces_the_question_and_links_it_in_one_step(asked):
    requester, reviewer, lead, subject, question = asked
    announced = []

    def collect(sender, decision, **kwargs):
        announced.append((decision.pk, decision.verdict, decision.superseded_by_id))

    decision_answered.connect(collect, weak=False)
    try:
        replacement = supersede(question, request(subject, requester, lead), actor=requester)
    finally:
        decision_answered.disconnect(collect)
    replaced = Decision.system_queryset().get(pk=question.pk)
    assert replaced.verdict == [] and replaced.superseded_by_id == replacement.pk
    assert replaced.answered_by_id == requester.pk and replaced.withdrawal_reason == "Escalated"
    assert replaced.verdict_label == "Superseded"
    assert announced == [(question.pk, [], replacement.pk)]
    assert list(Decision.system_queryset().open().values_list("pk", flat=True)) == [replacement.pk]
    with system_context(reason="tests.decisions.assignees"):
        assert list(
            replacement.assignees.system_context(reason="tests.decisions.assignees").values_list("pk", flat=True)
        ) == [lead.pk]
        assert list(replaced.assignees.values_list("pk", flat=True)) == [reviewer.pk]


def test_escalation_asks_the_stored_question_again_with_new_instants(asked):
    requester, reviewer, lead, subject, question = asked
    due = timezone.now() + timedelta(days=2)
    with system_context(reason="tests.decisions.escalate"):
        same = question.replacement_request(due_at=None, remind_after=None)
        escalated = question.replacement_request(assignees=(lead,), due_at=due, remind_after=None)
        with pytest.raises(TypeError):
            question.replacement_request(assignees=(lead,))
    assert (same.kind, same.records, same.requester, same.assignees) == (
        "hold_review",
        (subject,),
        requester,
        (reviewer,),
    )
    assert same.proposal.model_dump(mode="json") == question.proposal
    assert (escalated.assignees, escalated.due_at, escalated.remind_after) == ((lead,), due, None)
    replacement = supersede(question, escalated, actor=requester)
    replacement.refresh_from_db()
    assert replacement.due_at == due and replacement.remind_after is None
    assert replacement.decide(actor=lead, chosen=["keep"]).verdict == ["keep"]


def test_only_the_asking_owner_derives_a_replacement_request(asked):
    *_rest, question = asked
    with pytest.raises(PermissionDenied, match="system context"):
        question.replacement_request(due_at=None, remind_after=None)


def test_a_stale_answer_to_the_replaced_question_is_refused(asked):
    requester, reviewer, lead, subject, question = asked
    replacement = supersede(question, request(subject, requester, lead), actor=requester)
    with pytest.raises(StaleRevisionError):
        question.decide(actor=reviewer, chosen=["keep"], revision=question.revision)
    with pytest.raises(ValidationError, match="reload"):
        question.decide(actor=reviewer, chosen=["keep"])
    assert replacement.decide(actor=lead, chosen=["keep"]).verdict == ["keep"]


def test_only_the_asking_owner_supersedes(asked):
    requester, _reviewer, lead, subject, question = asked
    with pytest.raises(PermissionDenied, match="system context"):
        Decision.objects.supersede(question, request(subject, requester, lead), actor=requester, reason="Escalated")
    assert Decision.system_queryset().count() == 1 and Decision.system_queryset().get().is_open


def test_a_replacement_needs_a_reason(asked):
    requester, _reviewer, lead, subject, question = asked
    with pytest.raises(ValidationError, match="reason"):
        supersede(question, request(subject, requester, lead), actor=requester, reason=" ")
    assert Decision.system_queryset().count() == 1


def test_an_answered_question_is_not_replaced(asked):
    requester, reviewer, lead, subject, question = asked
    question.decide(actor=reviewer, chosen=["release"])
    with pytest.raises(ValidationError, match="reload"):
        supersede(question, request(subject, requester, lead), actor=requester)
    assert Decision.system_queryset().count() == 1


def test_a_refused_replacement_leaves_the_question_open(asked):
    requester, _reviewer, _lead, _subject, question = asked
    private = vault_for(create_user("sp-stranger", audience="member"), name="Unrelated hold")
    with pytest.raises(PermissionDenied):
        supersede(question, request(private, requester), actor=requester)
    assert Decision.system_queryset().count() == 1
    question.refresh_from_db()
    assert question.is_open and question.superseded_by_id is None and question.revision == 1


@pytest.mark.parametrize("ambient_actor", [False, True])
def test_actorless_replacement_reader_does_not_attribute_the_withdrawal(asked, ambient_actor):
    requester, _reviewer, reader, subject, question = asked
    actor = requester if ambient_actor else None

    with actor_context(actor) if actor is not None else nullcontext(), system_context(
        reason="test.actorless_question.supersede",
    ):
        replacement = Decision.objects.supersede(
            question, request(subject, None), actor=None, evidence_readers=(reader,), reason="Source changed",
        )
        assert replacement.requester_id is None and not replacement.assignees.exists()

    replaced = Decision.system_queryset().get(pk=question.pk)
    assert replaced.superseded_by_id == replacement.pk
    assert replaced.answered_by_id == (actor.pk if actor is not None else None)
    assert replacement.actor() is None


def test_a_question_is_replaced_when_no_asker_retains_questions(asked, monkeypatch):
    requester, _reviewer, lead, subject, question = asked
    monkeypatch.setattr(Decision, "requester_querysets", classmethod(lambda cls: ()))
    replacement = supersede(question, request(subject, requester, lead), actor=requester)
    assert Decision.system_queryset().get(pk=question.pk).superseded_by_id == replacement.pk


def test_a_question_a_workflow_step_holds_is_replaced_only_by_that_step(execution, register_step):
    actor, _sent = execution
    subject = vault_for(actor, name="Workflow hold")

    class HoldReview(DecisionStep[None, None, None]):
        key = "hold_review"
        outcomes = {"kept": "Kept", "released": "Released"}

        def ask(self, ctx):
            return ctx.ask(request(subject, None))

    register_step(HoldReview)
    workflow = load_workflow(
        {
            "nodes": {"review": {"step": HoldReview.key}},
            "results": [{"from": "review", "when": [outcome], "as": outcome} for outcome in ("kept", "released")],
        },
        actor=actor,
    )
    run = start_run(workflow, actor=actor, subject=subject)
    run_until(run)
    held = Decision.system_queryset().get(pk=StepRun.system_queryset().get(run=run).decision_id)
    with pytest.raises(ValidationError, match="requesting owner"):
        supersede(held, request(subject, None), actor=actor)
    assert Decision.system_queryset().count() == 1
    assert Decision.system_queryset().get(pk=held.pk).is_open

    other = run_until(start_run(workflow, actor=actor, subject=subject))
    with pytest.raises(ValidationError, match="requesting owner"):
        supersede(held, request(subject, None), actor=actor, held_by=other)
    assert Decision.system_queryset().get(pk=held.pk).is_open
    replacement = supersede(held, request(subject, None), actor=actor, held_by=run)
    assert Decision.system_queryset().get(pk=held.pk).superseded_by_id == replacement.pk


def test_an_open_question_says_whether_a_request_asks_the_same(asked):
    """What an asker that starts again compares: kind, records, context and proposal, put to the same people."""
    requester, reviewer, lead, subject, question = asked
    assert question.asks_the_same(request(subject, requester, reviewer))
    assert not question.asks_the_same(request(subject, requester, lead))
    other = vault_for(requester, name="Another hold")
    assert not question.asks_the_same(request(other, requester, reviewer))
    changed = request(subject, requester, reviewer).model_copy(update={"kind": "hold_recheck"})
    assert not question.asks_the_same(changed)
    later = request(subject, requester, reviewer).model_copy(update={"due_at": timezone.now() + timedelta(days=2)})
    assert question.asks_the_same(later)
