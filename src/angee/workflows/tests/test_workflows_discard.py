"""Exact recent-work discard retains native admission, cancellation and Collector protections."""

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from rebac import system_context

from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows.runner import runner
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import load_workflow, replay_decision_wakes, run_until, start_run
from angee.workflows.testing.review import answer, questions, start_review
from angee.workflows.testing.review import review as review
from angee.workflows.testing.steps import document
from angee.workflows.tests.test_workflows_retention import protected_execution as protected_execution

WorkflowRun = apps.get_model("workflows", "WorkflowRun")
StepRun = apps.get_model("workflows", "StepRun")
StepRecord = apps.get_model("workflows", "StepRecord")
StepAttempt = apps.get_model("workflows", "StepAttempt")
TriggerEvent = apps.get_model("workflows", "TriggerEvent")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


def test_exact_discard_authorizes_cancels_and_deletes_only_the_selected_root(execution):
    actor, _ = execution
    workflow = load_workflow(document("entry"), actor=actor)
    subject = vault_for(actor)
    run = start_run(workflow, actor=actor, subject=subject)
    other = start_run(workflow, actor=actor)
    outsider = create_user("discard-outsider")
    with system_context(reason="tests.operator"), pytest.raises(PermissionDenied):
        WorkflowRun.objects.discard_exact([run.pk], actor=outsider)
    with pytest.raises(PermissionDenied):
        WorkflowRun.objects.discard_exact([run.pk], actor=None)
    with pytest.raises(ValidationError):
        WorkflowRun.objects.discard_exact([run.pk, other.pk + 1000], actor=actor)
    assert WorkflowRun.objects.discard_exact([run.pk], actor=actor) == 1
    assert not StepRecord.system_queryset().filter(run_id=run.pk).exists()
    assert not StepRun.system_queryset().filter(run_id=run.pk).exists()
    assert WorkflowRun.system_queryset().filter(pk=other.pk).exists()
    assert type(subject)._base_manager.filter(pk=subject.pk).exists()


@pytest.mark.parametrize("relation", ["owned", "continuation"])
def test_discard_requires_the_complete_descendant_set(child_graph, relation):
    actor, _, children, build = child_graph
    parent, _ = build(relation=relation)
    run_until(parent)
    child = children[0]
    with pytest.raises(ValidationError, match="changed|outside"):
        WorkflowRun.objects.discard_exact([parent.pk], actor=actor)
    assert WorkflowRun.objects.discard_exact([parent.pk, child.pk], actor=actor) == 2


def test_discard_requires_replacements_and_deletes_them_before_their_cause(execution):
    actor, _ = execution
    workflow = load_workflow(document("entry"), actor=actor)
    original = start_run(workflow, actor=actor)
    run_until(original)
    replacement = WorkflowRun.objects.reprocess(original, actor=actor)
    with pytest.raises(ValidationError, match="outside"):
        WorkflowRun.objects.discard_exact([original.pk], actor=actor)
    assert WorkflowRun.objects.discard_exact([replacement.pk, original.pk], actor=actor) == 2


def test_discard_refuses_a_live_claim_without_canceling_it(execution):
    actor, _ = execution
    workflow = load_workflow(document("entry"), actor=actor)
    run = start_run(workflow, actor=actor)
    with WorkflowRun.objects.lock_run(run.pk), system_context(reason="workflows.claim"):
        step = StepRun.objects.get(run=run)
        attempt = StepRun.objects.claim(step)
    with pytest.raises(ValidationError, match="claim|lease"):
        WorkflowRun.objects.discard_exact([run.pk], actor=actor)
    step.refresh_from_db()
    assert step.status == "running"
    assert StepAttempt.system_queryset().filter(pk=attempt.pk, finished_at__isnull=True).exists()


@pytest.mark.django_db(transaction=True)
def test_discard_rolls_back_cancellation_internal_waits_and_child_deletion(child_graph, protected_execution):
    actor, _, children, build = child_graph
    parent, _ = build()
    run_until(parent)
    child = children[0]
    run_until(child)
    runner.wake_runs(child.pk)
    run_until(parent)
    waiter = StepRun.system_queryset().get(run=parent, node_key="await")
    attempt = StepAttempt.system_queryset().get(step_run__run=parent, step_run__node_key="start")
    protected_execution.objects.create(attempt=attempt)
    with pytest.raises(ProtectedError):
        WorkflowRun.objects.discard_exact([parent.pk, child.pk], actor=actor)
    waiter.refresh_from_db()
    assert waiter.awaited_run_id == child.pk
    assert WorkflowRun.system_queryset().filter(pk__in=[parent.pk, child.pk]).count() == 2


def test_discard_owns_questions_and_their_complete_concern_links(review):
    actor, _, _, _ = review
    run, step = start_review(review)
    question, = questions(step)
    assert question.with_actor(actor).records.exists()
    assert WorkflowRun.objects.discard_exact([run.pk], actor=actor) == 1
    assert not type(question)._base_manager.filter(pk=question.pk).exists()
    assert not question.records.model._base_manager.filter(decision_id=question.pk).exists()


@pytest.fixture
def repeated_review(review, register_step):
    actor, people, sent, question_step = review

    class RepeatedQuestion(question_step):
        key = "repeated_question"

        def continue_with(self, ctx, decision, outcome):
            return self.ask(ctx)

    register_step(RepeatedQuestion)
    run, step = start_review(review, graph={"nodes": {"review": {"step": RepeatedQuestion.key}}})
    previous, = questions(step)
    answer(previous, people[0], "reject")
    assert replay_decision_wakes(sent, previous.pk) == [1]
    run_until(run)
    current, = questions(step)
    assert current.pk != previous.pk
    assert StepRecord.system_queryset().filter(run=run, operation="created", object_id=previous.pk).exists()
    return actor, run, step, previous, current


@pytest.mark.django_db(transaction=True)
def test_discard_owns_retained_created_questions_and_their_concerns(repeated_review):
    actor, run, _, previous, current = repeated_review
    ids = [previous.pk, current.pk]
    assert WorkflowRun.objects.discard_exact([run.pk], actor=actor) == 1
    assert not type(previous)._base_manager.filter(pk__in=ids).exists()
    assert not previous.records.model._base_manager.filter(decision_id__in=ids).exists()


@pytest.mark.parametrize("retained", [False, True], ids=["current-owner", "retained-owner"])
@pytest.mark.django_db(transaction=True)
def test_discard_refuses_outside_ownership_of_retained_questions(repeated_review, retained, register_step):
    actor, run, _, previous, current = repeated_review

    class RetainQuestion(Step[None, None, None]):
        key = "retain_question"

        def run(self, ctx):
            ctx.record(previous, operation="created")
            return ctx.done(None)

    register_step(RetainQuestion)
    workflow = load_workflow(document("retain", step=RetainQuestion.key), key="outside-retained-question", actor=actor)
    outside = start_run(workflow, actor=actor)
    step = StepRun.system_queryset().get(run=outside)
    if retained:
        run_until(outside)
        assert outside.status == "succeeded", outside.error
        assert StepRecord.system_queryset().filter(run=outside, operation="created", object_id=previous.pk).exists()
    else:
        with system_context(reason="workflows.record_await"):
            StepRun.objects.filter(pk=step.pk).update(decision=previous)
    with pytest.raises(ValidationError, match="outside|shared"):
        WorkflowRun.objects.discard_exact([run.pk], actor=actor)
    assert WorkflowRun.system_queryset().filter(pk=run.pk, status="waiting").exists()
    assert type(previous)._base_manager.filter(pk__in=[previous.pk, current.pk]).count() == 2


@pytest.mark.parametrize("reference", ["awaited_run", "decision"])
def test_discard_refuses_work_shared_with_an_outside_step(review, reference):
    actor, _, _, _ = review
    run, step = start_review(review)
    question, = questions(step)
    workflow = load_workflow(document("entry"), key="outside-waiter", actor=actor)
    outside = start_run(workflow, actor=actor)
    with system_context(reason="workflows.record_await"):
        StepRun.objects.filter(run=outside).update(**{reference: run if reference == "awaited_run" else question})
    with pytest.raises(ValidationError, match="outside|shared"):
        WorkflowRun.objects.discard_exact([run.pk], actor=actor)
    run.refresh_from_db()
    assert run.status == "waiting"
    assert StepRun.system_queryset().filter(run=outside).exists()
    assert type(question)._base_manager.get(pk=question.pk).is_open


@pytest.mark.parametrize("path", ["save", "save_base", "update", "bulk_update"])
def test_discard_reason_cannot_delete_protected_children(execution, path):
    actor, _ = execution
    workflow = load_workflow(document("entry"), actor=actor)
    run = start_run(workflow, actor=actor, subject=vault_for(actor))
    with system_context(reason="workflows.discard"):
        with pytest.raises(PermissionDenied):
            StepRecord.objects.filter(run=run).owner_delete()
        with pytest.raises(PermissionDenied):
            StepRun.objects.filter(run=run).delete()
        row = StepRun.objects.get(run=run)
        row.input = {"forged": True}
        with pytest.raises(PermissionDenied):
            if path == "save":
                row.save(update_fields=["input"])
            elif path == "save_base":
                row.save_base(update_fields=["input"])
            elif path == "bulk_update":
                StepRun.objects.bulk_update([row], ["input"])
            else:
                StepRun.objects.filter(pk=row.pk).update(input=row.input)
    row.refresh_from_db()
    assert row.input != {"forged": True}


def test_exact_trigger_event_discard_requires_manage_and_an_unreferenced_event(trigger_setup):
    actor, _, _, trigger = trigger_setup
    event = TriggerEvent.system_queryset().filter(trigger=trigger).first()
    if event is None:
        with system_context(reason="workflows.capture"):
            event = TriggerEvent.objects.create(trigger=trigger, occurs_at=timezone.now())
    with pytest.raises(PermissionDenied):
        TriggerEvent.objects.discard_exact([event.pk], actor=create_user("event-outsider"))
    assert TriggerEvent.objects.discard_exact([event.pk], actor=actor) == 1
    assert type(trigger)._base_manager.filter(pk=trigger.pk).exists()


def test_event_discard_refuses_a_retained_run_and_work_discard_owns_its_event(trigger_setup):
    actor, workflow, record, trigger = trigger_setup
    with system_context(reason="workflows.capture"):
        event = TriggerEvent.objects.create(trigger=trigger, occurs_at=timezone.now())
    run = start_run(workflow, actor=actor, subject=record, trigger_event=event)
    with pytest.raises(ProtectedError):
        TriggerEvent.objects.discard_exact([event.pk], actor=actor)
    assert WorkflowRun.objects.discard_exact([run.pk], actor=actor) == 1
    assert not TriggerEvent._base_manager.filter(pk=event.pk).exists()
