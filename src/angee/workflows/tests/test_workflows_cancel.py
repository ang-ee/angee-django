"""Commit-bound cancellation delivery and permission preservation."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from rebac import system_context, to_subject_ref
from rebac.models import PermissionAuditEvent

from angee.iam.testing import create_user
from angee.workflows.managers import WorkflowRunManager, WorkflowRunQuerySet
from angee.workflows.runner import runner
from angee.workflows.signals import isolated_run_cleanup, run_stopping
from angee.workflows.testing.drivers import load_workflow, replay_cancel, run_until, start_run
from angee.workflows.testing.review import questions
from angee.workflows.testing.steps import Echo, document

StepRun = apps.get_model("workflows", "StepRun")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


@pytest.fixture
def target(execution):
    """Create a ready run, excluding its initial dispatch from observed delivery."""
    actor, sent = execution
    workflow = load_workflow(document("entry"), actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    sent.clear()
    return run


def cancellations(sent):
    """Select task payloads without simulating the transport or transition owner."""
    return [ids for name, ids in sent if name == "cancel"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("principal", ["person", "service"])
@pytest.mark.parametrize("deferred", [False, True], ids=["immediate", "deferred"])
def test_starter_cancellation_retains_actor_and_terminal_audit(review, principal, deferred):
    """A starter without workflow write stops its review with its own withdrawal audit."""
    admin, _people, sent, question = review
    workflow = load_workflow({"nodes": {"review": {"step": question.key}}}, actor=admin)
    starter = workflow.user if principal == "service" else create_user("cancel-starter")
    workflow.with_actor(admin).grant_record_access("commenter", starter)
    question.review_subject.with_actor(admin).grant_record_access("viewer", starter)
    run = start_run(workflow, actor=starter, subject=question.review_subject)
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    decision = questions(step)[0]
    assert run.status == "waiting" and decision.is_open
    assert workflow.with_actor(starter).has_access("comment")
    assert not workflow.with_actor(starter).has_access("write")
    assert not decision.with_actor(starter).has_access("write")
    sent.clear()
    audit_count = PermissionAuditEvent.objects.filter(reason="workflows.lock_run_tree").count()

    if deferred:
        with transaction.atomic():
            run.cancel_on_commit(starter)
            assert cancellations(sent) == []
            run.refresh_from_db()
            assert run.status == "waiting"
        assert cancellations(sent) == [(run.pk, str(to_subject_ref(starter)))]
        replay_cancel(*cancellations(sent)[0])
    else:
        assert WorkflowRun.objects.cancel(run, actor=starter).canceled

    run.refresh_from_db()
    step.refresh_from_db()
    decision = questions(step)[0]
    assert run.is_terminal and run.status == "canceled" and run.outcome == "canceled"
    assert run.finished_at is not None and run.stopped_at is not None
    assert run.run_as_id == starter.pk and step.status == "canceled"
    assert decision.verdict == [] and decision.answered_by_id == starter.pk
    assert decision.answered_at is not None and not decision.is_open
    assert PermissionAuditEvent.objects.filter(reason="workflows.lock_run_tree").count() > audit_count
    assert not run.can_cancel(starter)


def test_starter_cannot_answer_a_review_through_cancellation(review):
    """Run ownership does not make its requester an assignee of the question."""
    admin, people, _sent, question = review
    workflow = load_workflow({"nodes": {"review": {"step": question.key}}}, actor=admin)
    starter = create_user("review-starter")
    workflow.with_actor(admin).grant_record_access("commenter", starter)
    question.review_subject.with_actor(admin).grant_record_access("viewer", starter)
    run = start_run(workflow, actor=starter, subject=question.review_subject)
    run_until(run)
    decision = questions(StepRun.system_queryset().get(run=run))[0]
    assert not decision.with_actor(starter).has_access("write")
    with pytest.raises(PermissionDenied):
        decision.decide(actor=starter, chosen=["reject"])
    decision.refresh_from_db()
    run.refresh_from_db()
    assert decision.is_open and run.status == "waiting"
    decision.decide(actor=people[0], chosen=["reject"])
    decision.refresh_from_db()
    assert decision.verdict == ["reject"] and decision.answered_by_id == people[0].pk


@pytest.mark.django_db(transaction=True)
def test_deferred_cancellation_cleans_up_once_when_the_task_transitions(target, execution):
    actor, sent = execution
    observed = []

    @isolated_run_cleanup
    def stopping(sender, *, run, **kwargs):
        observed.append(run.pk)

    run_stopping.connect(stopping)
    try:
        with transaction.atomic():
            target.cancel_on_commit(actor)
            assert observed == [] and cancellations(sent) == []
            transaction.set_rollback(True)
        assert observed == [] and cancellations(sent) == []
        with transaction.atomic():
            target.cancel_on_commit(actor)
            assert observed == [] and cancellations(sent) == []
        assert observed == []
        replay_cancel(*cancellations(sent)[0])
        replay_cancel(*cancellations(sent)[0])
        assert observed == [target.pk]
        target.refresh_from_db()
        assert target.status == "canceled"
    finally:
        run_stopping.disconnect(stopping)


@pytest.mark.parametrize("failure", [ValueError, IntegrityError])
def test_cleanup_receiver_failure_rolls_back_only_its_writes_and_finishes_the_run(
    target, execution, caplog, failure,
):
    actor, _sent = execution
    observed = []

    @isolated_run_cleanup
    def failing(sender, *, run, **kwargs):
        observed.append("failing")
        WorkflowRun.system_queryset().filter(pk=run.pk).update(output={"discard": True})
        if failure is IntegrityError:
            # A real database error poisons this savepoint until the dispatcher rolls it back.
            WorkflowRun.system_queryset().filter(pk=run.pk).update(version_id=None)
        raise failure("Cleanup interrupted")

    @isolated_run_cleanup
    def later(sender, *, run, **kwargs):
        observed.append(WorkflowRun.system_queryset().get(pk=run.pk).status)

    run_stopping.connect(failing)
    run_stopping.connect(later)
    try:
        assert WorkflowRun.objects.cancel(target, actor=actor).canceled
    finally:
        run_stopping.disconnect(failing)
        run_stopping.disconnect(later)
    target.refresh_from_db()
    assert target.status == "canceled" and target.finished_at is not None and target.output == {}
    assert observed == ["failing", "canceled"]
    assert "Workflow cleanup receiver" in caplog.text
    if failure is ValueError:
        assert "Cleanup interrupted" in caplog.text


def test_undecorated_receiver_database_failure_cannot_block_the_terminal_write(target, execution):
    actor, _sent = execution

    def undecorated(sender, *, run, **kwargs):
        # Raw SQL has no savepoint: on PostgreSQL this aborts the transaction,
        # and only the sender's savepoint recovers it.
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM workflow_cleanup_missing_table")

    run_stopping.connect(undecorated)
    try:
        assert WorkflowRun.objects.cancel(target, actor=actor).canceled
    finally:
        run_stopping.disconnect(undecorated)
    target.refresh_from_db()
    assert target.status == "canceled" and target.finished_at is not None


@pytest.mark.django_db(transaction=True)
def test_cancellation_waits_for_commit_and_duplicate_delivery_changes_nothing(target, execution):
    actor, sent = execution
    with transaction.atomic():
        target.cancel_on_commit(actor)
        assert cancellations(sent) == []
        target.refresh_from_db()
        assert target.status == "running"
    assert cancellations(sent) == [(target.pk, str(to_subject_ref(actor)))]
    replay_cancel(*cancellations(sent)[0])
    target.refresh_from_db()
    assert target.status == "canceled"
    assert StepRun.system_queryset().get(run=target).status == "canceled"
    finished_at = target.finished_at
    replay_cancel(*cancellations(sent)[0])
    target.refresh_from_db()
    assert target.finished_at == finished_at


@pytest.mark.django_db(transaction=True)
def test_system_cancellation_remains_deferred_without_lending_actor_write(target, execution):
    _actor, sent = execution
    with transaction.atomic(), system_context(reason="workflows.deleted_record"):
        retained = WorkflowRun.objects.get(pk=target.pk)
        retained.cancel_on_commit(None)
        assert cancellations(sent) == []
    assert cancellations(sent) == [(target.pk, None)]
    target.refresh_from_db()
    assert target.status == "running"
    replay_cancel(*cancellations(sent)[0])
    target.refresh_from_db()
    assert target.status == "canceled"


def test_actorless_cancellation_without_system_authority_is_denied(target, execution):
    _actor, sent = execution
    unbound = WorkflowRun(pk=target.pk)
    with pytest.raises(PermissionDenied, match="requires an actor"):
        unbound.cancel_on_commit(None)
    assert cancellations(sent) == []


def test_cleanup_receiver_keeps_native_sender_duplicate_and_disconnect_behavior(target):
    observed = []

    @isolated_run_cleanup
    def stopping(sender, *, run, **kwargs):
        observed.append(run.pk)
        return "cleaned"

    uid = "test.workflows.run_stopping"
    run_stopping.connect(stopping, sender=WorkflowRun, dispatch_uid=uid)
    run_stopping.connect(stopping, sender=WorkflowRun, dispatch_uid=uid)
    try:
        assert run_stopping.send_robust(sender=StepRun, run=target) == []
        assert run_stopping.send_robust(sender=WorkflowRun, run=target) == [(stopping, "cleaned")]
        assert observed == [target.pk]
    finally:
        assert run_stopping.disconnect(sender=WorkflowRun, dispatch_uid=uid)
    assert run_stopping.send_robust(sender=WorkflowRun, run=target) == []


def test_cleanup_receiver_refuses_async_database_cleanup():
    async def stopping(sender, **kwargs):
        pass

    with pytest.raises(TypeError, match="must be synchronous"):
        isolated_run_cleanup(stopping)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("body_rollback", [False, True])
def test_context_cancellation_follows_the_body_transaction(target, execution, register_step, body_rollback):
    actor, sent = execution

    class CancelOther(Echo):
        key = "cancel_other"

        def run(self, ctx):
            ctx.cancel_run(ctx.load(WorkflowRun, target.sqid))
            assert cancellations(sent) == []
            return ctx.fail("Discard this body.") if body_rollback else ctx.done(ctx.input)

    register_step(CancelOther)
    workflow = load_workflow(document("entry", step=CancelOther.key), key="caller", actor=actor)
    caller = WorkflowRun.objects.start(workflow, actor=actor)
    assert runner.execute(StepRun.system_queryset().get(run=caller).pk)
    caller.refresh_from_db()
    assert caller.status == ("failed" if body_rollback else "succeeded")
    assert len(cancellations(sent)) == (0 if body_rollback else 1)
    target.refresh_from_db()
    assert target.status == "running"


@pytest.mark.django_db(transaction=True)
def test_outer_rollback_discards_cancellation(target, execution):
    actor, sent = execution
    with transaction.atomic():
        target.cancel_on_commit(actor)
        transaction.set_rollback(True)
    assert cancellations(sent) == []
    target.refresh_from_db()
    assert target.status == "running"


@pytest.mark.django_db(transaction=True)
def test_cancellation_rechecks_the_original_requesters_permission(target, execution):
    actor, sent = execution
    viewer = create_user("cancel-viewer", audience="member")
    with system_context(reason="fixtures.load"):
        target.version.workflow.system_grant_record_access('viewer', viewer)
    with pytest.raises(PermissionDenied):
        target.cancel_on_commit(viewer)
    assert cancellations(sent) == []

    with system_context(reason="fixtures.load"):

        target.version.workflow.system_grant_record_access("editor", viewer)
    target.cancel_on_commit(viewer)
    assert cancellations(sent)[0][1] == str(to_subject_ref(viewer))
    with system_context(reason="fixtures.load"):
        target.version.workflow.system_revoke_record_access("editor", viewer)
    with pytest.raises(PermissionDenied):
        replay_cancel(*cancellations(sent)[0])
    target.refresh_from_db()
    assert target.status == "running"


def test_missing_cancellation_target_is_an_idempotent_delivery(target, execution):
    actor, _sent = execution
    replay_cancel(run_id=target.pk + 1, actor=str(to_subject_ref(actor)))


def test_lifecycle_cancel_tolerates_a_run_pruned_before_locking(target, monkeypatch):
    """The target may disappear between the access check and the lock query."""
    lock = WorkflowRunQuerySet.lock_owned_runs

    def missing(self, run_id, **kwargs):
        return lock(self, run_id + 1, **kwargs)

    monkeypatch.setattr(WorkflowRunQuerySet, "lock_owned_runs", missing)
    replay_cancel(run_id=target.pk, actor=None)


def test_worker_cancellation_uses_a_short_run_lock_budget(target, execution, monkeypatch):
    """A deferred task cannot monopolize recovery while another transaction owns the run."""
    actor, _sent = execution
    timeouts = []
    cancel = WorkflowRunManager.cancel

    def observe(self, run, **kwargs):
        timeouts.append(kwargs["timeout"])
        return cancel(self, run, **kwargs)

    monkeypatch.setattr(WorkflowRunManager, "cancel", observe)
    replay_cancel(run_id=target.pk, actor=str(to_subject_ref(actor)))
    assert timeouts == [timedelta(milliseconds=250)]
    target.refresh_from_db()
    assert target.status == "canceled"
