"""Scheduler selection at workflow execution and transaction boundaries."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.test import override_settings
from rebac import system_context

from angee.base import transactions
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.workflows import transactions as workflow_transactions
from angee.workflows.execution import executor
from angee.workflows.scheduling import ExecutionLimits
from angee.workflows.states import RunStatus, StepRunStatus, WaitingKind
from angee.workflows.steps import StepMode
from angee.workflows.testing.drivers import load_workflow, replay_decision_wakes, run_until, start_run
from angee.workflows.testing.review import answer, questions, start_review
from angee.workflows.testing.review import review as review
from angee.workflows.testing.scheduling import FakeScheduler
from angee.workflows.testing.steps import Echo, document

Decision = apps.get_model("decisions", "Decision")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("workflow_step_classes")]


def test_workflows_reexport_the_base_transaction_helpers():
    assert workflow_transactions.database_timeout is transactions.database_timeout
    assert workflow_transactions.atomic_with_lock_timeout is transactions.atomic_with_lock_timeout
    assert workflow_transactions.is_lock_timeout is transactions.is_lock_timeout
    assert workflow_transactions.sqlstate is transactions.sqlstate
    assert workflow_transactions.LOCK_NOT_AVAILABLE is transactions.LOCK_NOT_AVAILABLE
    assert workflow_transactions.RECOVERY_LOCK_TIMEOUT is transactions.RECOVERY_LOCK_TIMEOUT


def test_fake_delivery_executes_with_the_invocations_budget(execution, register_step, monkeypatch):
    actor, sent = execution
    limits = ExecutionLimits(timedelta(seconds=15), timedelta(seconds=10, microseconds=1))

    class BoundaryStep(Echo):
        mode = StepMode.IO
        timeout = timedelta(seconds=10)

        def run(self, ctx):
            ctx.begin_effect()
            ctx.heartbeat()
            assert ctx.step_run.deadline_at == ctx.attempt.started_at + limits.io_budget
            return ctx.done(ctx.input)

    register_step(BoundaryStep)
    workflow = load_workflow(document("entry"), actor=actor)
    run = start_run(workflow, actor=actor, input={"value": 42})
    step = StepRun.system_queryset().get(run=run)
    assert sent == [("execute", (step.pk,))]

    # Resolving the selected scheduler again would now refuse this IO step.
    monkeypatch.setattr(FakeScheduler, "limits", ExecutionLimits(timedelta(seconds=2), timedelta()))
    assert executor.execute(step.pk, limits=limits)
    assert not executor.execute(step.pk, limits=limits)

    run = WorkflowRun.system_queryset().get(pk=run.pk)
    attempt = StepAttempt.system_queryset().get(step_run=step)
    assert run.status == RunStatus.SUCCEEDED and run.output == {"value": 42}
    assert sent == [("execute", (step.pk,)), ("wake_run", (run.pk,))]
    assert attempt.effect_started_at is not None and attempt.result == "succeeded"


def test_only_a_real_waiter_requires_delivery_configuration(review):
    """Ordinary decisions can be answered and superseded beside an active workflow waiter."""
    actor, people, sent, question = review
    _run, step = start_review(review)
    waiting = questions(step)[0]
    assert waiting.owner_id is None
    request = independent_request(actor, people, question.review_subject)
    ordinary = Decision.objects.ask(request, actor=actor)
    to_replace = Decision.objects.ask(request, actor=actor)
    sent.clear()

    with override_settings(ANGEE_WORKFLOW_SCHEDULER=None):
        answer(ordinary, people[0])
        with system_context(reason="test asking owner replaces ordinary decision"):
            replacement = Decision.objects.supersede(to_replace, request, actor=actor, reason="Escalated")
        with pytest.raises(ImproperlyConfigured, match="ANGEE_WORKFLOW_SCHEDULER"):
            answer(waiting, people[0])

    assert not Decision.system_queryset().get(pk=ordinary.pk).is_open
    assert Decision.system_queryset().get(pk=to_replace.pk).superseded_by_id == replacement.pk
    waiting = Decision.system_queryset().get(pk=waiting.pk)
    assert waiting.is_open and waiting.revision == 1
    assert StepRun.system_queryset().get(pk=step.pk).status == StepRunStatus.WAITING
    assert sent == []


def test_invalid_scheduler_configuration_rolls_back_an_ordinary_decision(review, monkeypatch):
    """Only absent selection permits an unrelated decision to commit without delivery."""
    actor, people, sent, question = review
    ordinary = Decision.objects.ask(independent_request(actor, people, question.review_subject), actor=actor)
    sent.clear()

    def refuse_configuration(self):
        raise ImproperlyConfigured("Selected scheduler refused its configuration.")

    monkeypatch.setattr(FakeScheduler, "__init__", refuse_configuration)
    with pytest.raises(ImproperlyConfigured, match="Selected scheduler refused its configuration"):
        answer(ordinary, people[0])

    refreshed = Decision.system_queryset().get(pk=ordinary.pk)
    assert refreshed.is_open and refreshed.revision == 1
    assert sent == []


def independent_request(actor, people, subject):
    return DecisionRequest(
        kind="independent_question",
        records=(subject,),
        assignees=people,
        requester=actor,
        proposal=DecisionProposal(alternatives=[{"key": "approve", "label": "Approve", "outcome": "approved"}]),
    )


def test_committed_wake_includes_a_waiter_linked_after_the_answer_signal(review):
    """The answer's wake resolves waiters after the enclosing transaction commits."""
    actor, people, sent, question = review
    decision = Decision.objects.ask(independent_request(actor, people, question.review_subject), actor=actor)
    workflow = load_workflow(document("entry"), actor=actor)
    run = start_run(workflow, actor=actor, input={"value": 1})
    step = StepRun.system_queryset().get(run=run)
    sent.clear()

    with transaction.atomic():
        answer(decision, people[0])
        assert sent == []
        with system_context(reason="fixtures.load"), WorkflowRun.objects.lock_run(run.pk):
            rows = StepRun.objects.filter(pk=step.pk)
            assert rows.to_waiting(kind=WaitingKind.DECISION, decision_id=decision.pk) == 1

    assert replay_decision_wakes(sent, decision.pk) == [1]
    assert StepRun.system_queryset().get(pk=step.pk).status == StepRunStatus.READY


def test_unconfigured_delivery_rolls_back_a_ready_transition(execution):
    """A READY row cannot commit when the enclosing run lock cannot schedule it."""
    actor, sent = execution
    workflow = load_workflow(document("entry", step="pause"), actor=actor)
    run = start_run(workflow, actor=actor, input={"value": 1})
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    assert step.status == StepRunStatus.WAITING
    sent.clear()

    with (
        override_settings(ANGEE_WORKFLOW_SCHEDULER=None),
        pytest.raises(ImproperlyConfigured, match="ANGEE_WORKFLOW_SCHEDULER"),
        system_context(reason="fixtures.load"),
        WorkflowRun.objects.lock_run(run.pk),
    ):
        assert step.sudo(reason="fixtures.load").wake()

    assert StepRun.system_queryset().get(pk=step.pk).status == StepRunStatus.WAITING
    assert sent == []

    with system_context(reason="fixtures.load"), WorkflowRun.objects.lock_run(run.pk):
        assert step.sudo(reason="fixtures.load").wake()
    assert StepRun.system_queryset().get(pk=step.pk).status == StepRunStatus.READY
    assert sent == [("execute", (step.pk,))]
