"""Celery routing, robust commit sends, reservation and timeout translation."""

from datetime import timedelta

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models.functions import Now
from rebac import system_context

from angee.jobs.enqueue import celery_app
from angee.jobs.testing import capture_task_sends
from angee.workflows.managers import StepRunQuerySet, WorkflowRunManager
from angee.workflows.runner import runner
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows.steps import StepMode, resolve_step
from angee.workflows.testing.drivers import load_workflow, observe, run_until
from angee.workflows.testing.steps import Echo, body_rows, document, start_map
from angee.workflows_celery.delivery import CeleryScheduler
from angee.workflows_celery.tasks import execute

StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


@pytest.fixture
def execution(celery_execution):
    """Bind the shared child graph to real delivery in this module."""
    return celery_execution


class RetainedBody(Echo):
    """Make a domain write that a later settlement timeout must preserve."""

    def run(self, ctx):
        Workflow.objects.filter(pk=ctx.run.version.workflow_id).update(name="Successful body retained")
        return ctx.done(ctx.input)


@pytest.mark.django_db(transaction=True)
def test_publish_precedes_failing_commit_send(celery_execution, caplog):
    """One explicit run publication survives a logged commit-time enqueue failure."""
    actor, _ = celery_execution
    workflow = load_workflow(document("entry", "last"), key="publish_before_send", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    step_run = StepRun.system_queryset().get(run=run)
    with observe(WorkflowRun) as published, capture_task_sends(error=RuntimeError("Broker unavailable.")):
        assert runner.execute(step_run.pk)
    assert len(published) == 1
    assert "Broker unavailable" in caplog.text
    assert StepRun.system_queryset().get(pk=step_run.pk).status == StepRunStatus.SUCCEEDED
    assert StepRun.system_queryset().get(run=run, node_key="last").status == StepRunStatus.READY


def test_soft_time_limit_records_timed_out_and_keeps_input(celery_execution, register_step):
    """A Celery soft timeout rolls back body writes and records its distinct result."""
    actor, _ = celery_execution
    workflow = load_workflow(document("entry"), key="soft_limit", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor, input={"value": 14})

    class TimedOutBody(Echo):
        def run(self, ctx):
            Workflow.objects.filter(pk=workflow.pk).update(name="Rolled back")
            raise SoftTimeLimitExceeded()

    register_step(TimedOutBody)
    step_run = StepRun.system_queryset().get(run=run)
    assert execute(step_run.pk)
    retained = StepRun.system_queryset().get(pk=step_run.pk)
    assert retained.input == {"value": 14} and retained.status == StepRunStatus.FAILED
    assert StepAttempt.system_queryset().get(step_run=step_run).result == "timed_out"
    assert Workflow.system_queryset().get(pk=workflow.pk).name != "Rolled back"


@pytest.mark.django_db(transaction=True)
def test_sustained_backlog_retains_the_oldest_delivery_without_an_attempt(celery_execution, settings):
    """Broker recovery remains bounded by age, and the oldest queued copy can still claim."""
    actor, sent = celery_execution
    settings.ANGEE_WORKFLOW_QUEUE = "workflows"
    workflow = load_workflow(
        {
            "nodes": {
                "entry": {"step": "echo", "next": {"error": "recover"}},
                "recover": {"step": "echo", "input": {"value": {"value": 1}}},
            },
            "results": [{"from": "recover"}],
        },
        key="delivery_backlog", actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor)
    step_run = StepRun.system_queryset().get(run=run)
    assert step_run.dispatches == 1
    for count in range(2, 24):
        assert runner.redispatch() == 0
        with system_context(reason="test.undelivered_message"):
            with system_context(reason="fixtures.load"):
                StepRun.objects.filter(pk=step_run.pk).update(dispatched_at=Now() - timedelta(seconds=61))
        assert runner.redispatch() == 1
        retained = StepRun.system_queryset().get(pk=step_run.pk)
        assert (retained.status, retained.dispatches, retained.retries, retained.wait_reason) == (
            StepRunStatus.READY, count, 0, "",
        )
    retained_run = WorkflowRun.system_queryset().get(pk=run.pk)
    assert (retained_run.status, retained_run.outcome, retained_run.error) == (RunStatus.RUNNING, "", "")
    assert not StepRun.system_queryset().filter(run=run, node_key="recover").exists()
    assert not StepAttempt.system_queryset().filter(step_run=step_run).exists()

    copies = [payload for name, payload in sent if name == "workflows.execute"]
    assert len(copies) == 23
    assert all(payload["queue"] == "workflows" and payload["expires"] is None for payload in copies)
    assert execute(**copies[0]["kwargs"])
    assert not any(execute(**payload["kwargs"]) for payload in copies[1:])
    assert StepAttempt.system_queryset().filter(step_run=step_run).count() == 1
    assert WorkflowRun.system_queryset().get(pk=run.pk).status == RunStatus.SUCCEEDED
    assert next(payload for name, payload in sent if name == "workflows.wake_run")["queue"] == "workflows"
    assert settings.CELERY_BEAT_SCHEDULE["workflows.tick"]["options"] == {"expires": 45}

    queued = WorkflowRun.objects.start(workflow, actor=actor)
    queued.cancel_on_commit(actor)
    cancellation = next(payload for name, payload in sent if name == "workflows.cancel")
    assert cancellation["queue"] is None and cancellation["kwargs"]["run_id"] == queued.pk


@pytest.mark.django_db(transaction=True)
def test_ready_stamp_reserves_each_generation_once(celery_execution):
    """Database-generated stamps survive reservation without accepting a stale callback."""
    actor, sent = celery_execution
    workflow = load_workflow(document("entry", step="pause"), key="ready_stamp", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    step_run = StepRun.system_queryset().get(run=run)
    with system_context(reason="test original READY stamp"):
        first_ready = tuple(StepRun.objects.filter(pk=step_run.pk).ready_stamps())
    assert step_run.dispatches == 1
    assert runner.execute(step_run.pk)

    reservations = []

    def prior_delivery():
        CeleryScheduler().dispatch(first_ready)
        reservations.append(StepRun.system_queryset().get(pk=step_run.pk).dispatches)

    with transaction.atomic():
        transaction.on_commit(prior_delivery)
        assert runner.wake() == 1

    assert reservations == [0]
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
        step_run.pk, step_run.pk,
    ]
    assert StepRun.system_queryset().get(pk=step_run.pk).dispatches == 1


@pytest.mark.django_db(transaction=True)
def test_tick_commits_delivery_recovery_before_a_late_lifecycle_failure(celery_execution, monkeypatch):
    """A failing prune does not prevent sending an older READY step."""
    actor, sent = celery_execution
    workflow = load_workflow(document("entry"), key="tick_lifecycle_failure", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    step_run = StepRun.system_queryset().get(run=run)
    with system_context(reason='fixtures.load'):
        StepRun.objects.filter(pk=step_run.pk).update(dispatched_at=Now() - timedelta(minutes=2))
    sent.clear()

    def fail_prune(self):
        raise RuntimeError("Prune unavailable.")

    monkeypatch.setattr(WorkflowRunManager, "prune", fail_prune)
    with pytest.raises(RuntimeError, match="Prune unavailable"):
        runner.tick()

    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
        step_run.pk,
    ]
    assert runner.redispatch() == 0


def test_soft_time_limit_during_settlement_belongs_to_open_attempt(celery_execution, register_step, monkeypatch):
    """A timeout before closing the invocation stays on that invocation's attempt."""
    actor, _ = celery_execution
    workflow = load_workflow(document("entry"), key="settlement_timeout", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    step_run = StepRun.system_queryset().get(run=run)

    def timeout(*args, **kwargs):
        raise SoftTimeLimitExceeded()

    register_step(RetainedBody)
    monkeypatch.setattr(StepRunQuerySet, "settle", timeout)
    assert execute(step_run.pk)
    assert Workflow.system_queryset().get(pk=workflow.pk).name == "Successful body retained"
    attempt = StepAttempt.system_queryset().get(step_run=step_run)
    assert attempt.result == "timed_out" and attempt.finished_at is not None
    assert "SoftTimeLimitExceeded" in attempt.error and "SoftTimeLimitExceeded" in attempt.stacktrace
    retained_run = WorkflowRun.system_queryset().get(pk=run.pk)
    assert retained_run.status == RunStatus.FAILED and retained_run.error == ""


@pytest.mark.django_db(transaction=True)
def test_terminal_siblings_do_not_starve_later_tick_candidates(celery_execution):
    """The tick excludes preserved terminal-run rows before its bounded batch."""

    actor, sent = celery_execution
    siblings = [f"preserved_{index}" for index in range(101)]
    workflow = load_workflow({"nodes": {
        "entry": {"step": "echo", "next": {"done": ["failure", *siblings]}},
        "failure": {"step": "reject"},
        **{key: {"step": "echo"} for key in siblings},
    }}, key="terminal_batch", actor=actor)
    failed = WorkflowRun.objects.start(workflow, actor=actor)
    assert runner.execute(StepRun.system_queryset().get(run=failed, node_key="entry").pk)
    assert runner.execute(StepRun.system_queryset().get(run=failed, node_key="failure").pk)
    assert WorkflowRun.system_queryset().get(pk=failed.pk).status == RunStatus.FAILED
    retained = StepRun.system_queryset().filter(run=failed, status=StepRunStatus.READY)
    assert retained.count() == 101

    live_workflow = load_workflow(document("entry"), key="live_after_terminal_batch", actor=actor)
    live = WorkflowRun.objects.start(live_workflow, actor=actor)
    live_step = StepRun.system_queryset().get(run=live)
    with system_context(reason='fixtures.load'):
        StepRun.objects.filter(status=StepRunStatus.READY).update(dispatched_at=Now() - timedelta(seconds=61))
    sent.clear()

    assert runner.redispatch() == 1

    assert StepRun.system_queryset().get(pk=live_step.pk).dispatches == 2
    assert list(retained.values_list("dispatches", flat=True)) == [1] * 101
    assert [payload["kwargs"]["step_run_id"] for _name, payload in sent] == [live_step.pk]


@pytest.mark.django_db(transaction=True)
def test_io_soft_limit_records_a_timed_out_attempt(celery_execution, register_step):
    """The worker's soft time limit keeps its real cause on the attempt."""
    actor, _ = celery_execution

    class LimitedIO(Echo):
        mode = StepMode.IO

        def run(self, ctx):
            raise SoftTimeLimitExceeded()

    register_step(LimitedIO)
    workflow = load_workflow(document("entry"), key="io_soft_limit", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    assert execute(StepRun.system_queryset().get(run=run).pk)
    attempt = StepAttempt.system_queryset().get(step_run__run=run)
    assert attempt.result == "timed_out" and "SoftTimeLimitExceeded" in attempt.stacktrace
    assert WorkflowRun.system_queryset().get(pk=run.pk).error == ""


@pytest.mark.django_db(transaction=True)
def test_robust_delivery_failure_keeps_commit_and_later_callbacks(celery_execution, monkeypatch, caplog):
    actor, _sent = celery_execution
    workflow = load_workflow(document("entry"), actor=actor)
    target = WorkflowRun.objects.start(workflow, actor=actor)
    observed = []

    def unavailable(*args, **kwargs):
        raise RuntimeError("Task transport unavailable")

    monkeypatch.setattr(celery_app, "send_task", unavailable)
    with transaction.atomic():
        target.cancel_on_commit(actor)
        transaction.on_commit(lambda: observed.append("committed"))
    assert observed == ["committed"]
    assert "Task transport unavailable" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_child_delivery_failures_cannot_suppress_parent_publication(child_graph, caplog):
    """Nested dispatch and terminal wake failures leave all committed changes observable."""
    _, _, admitted, build = child_graph
    parent, _ = build()
    with observe(WorkflowRun) as published, capture_task_sends(
        error=RuntimeError("Broker unavailable during child delivery."),
    ):
        run_until(parent)
        assert sum(payload.id == str(parent.sqid) for payload in published) == 2
        assert any(payload.id == str(admitted[0].sqid) for payload in published)
        published.clear()
        run_until(admitted[0])
        assert [payload.id for payload in published] == [str(admitted[0].sqid)]
        assert runner.wake_runs(admitted[0].pk) == 1
        run_until(parent)
        assert parent.status == "succeeded"
        assert sum(payload.id == str(parent.sqid) for payload in published) == 3
    assert "Broker unavailable during child delivery" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_settling_one_map_item_never_resends_its_overdue_siblings(celery_execution, map_steps, settings):
    actor, sent = celery_execution
    settings.ANGEE_WORKFLOW_MAP_CONCURRENCY = 24
    run, _map = start_map(actor, list(range(25)))
    first, *siblings = list(body_rows(run))
    assert len(siblings) == 23
    oldest = siblings[-1]
    with system_context(reason='fixtures.load'):
        StepRun.objects.filter(run=run, node_key="items.body").update(dispatched_at=Now() - timedelta(minutes=2))
        StepRun.objects.filter(pk=oldest.pk).update(dispatched_at=Now() - timedelta(minutes=3))
    sent.clear()

    assert runner.execute(first.pk)
    new = body_rows(run).get(map_index=24)
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [new.pk]

    assert runner.redispatch() == len(siblings)
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
        new.pk, oldest.pk, *(step.pk for step in siblings[:-1]),
    ]
    assert runner.redispatch() == 0
    assert StepAttempt.system_queryset().filter(step_run__run=run).count() == 2


@pytest.mark.usefixtures("celery_scheduler")
@pytest.mark.parametrize("soft, hard", [(840, 900), (120, 90)])
@pytest.mark.parametrize("margin_ms", [1, 0, -1])
def test_io_timeout_preserves_settlement_time_below_both_worker_limits(
    register_step, settings, soft, hard, margin_ms,
):
    """Publication requires more than the settlement reserve below either worker limit."""

    settings.CELERY_TASK_SOFT_TIME_LIMIT = soft
    settings.CELERY_TASK_TIME_LIMIT = hard

    class BoundedIO(Echo):
        mode = StepMode.IO
        timeout = timedelta(seconds=min(soft, hard) - 30, milliseconds=-margin_ms)

    register_step(BoundedIO)
    if margin_ms > 0:
        assert resolve_step(BoundedIO.key) is BoundedIO
    else:
        with pytest.raises(ImproperlyConfigured, match="scheduler's IO budget"):
            resolve_step(BoundedIO.key)


@pytest.mark.django_db(transaction=True)
def test_interrupted_sibling_on_a_terminal_run_stays_dormant(celery_execution, register_step):
    """Neither commit nor overdue dispatch sends a preserved interruption before an authorized reopen."""
    actor, sent = celery_execution

    class Sibling(Echo):
        key = "interrupted_sibling"
        mode = StepMode.IO

        def run(self, ctx):
            assert runner.execute(failed.pk)
            runner.stopping.set()
            ctx.checkpoint()
            return ctx.done(ctx.input)

    register_step(Sibling)
    workflow = load_workflow(
        {
            "nodes": {
                "entry": {"step": "echo", "next": {"done": ["failure", "sibling"]}},
                "failure": {"step": "reject"},
                "sibling": {"step": Sibling.key},
            }
        },
        key="terminal_interruption",
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor)
    rows = StepRun.system_queryset().filter(run=run)
    assert runner.execute(rows.get(node_key="entry").pk)
    failed, sibling = rows.get(node_key="failure"), rows.get(node_key="sibling")
    sent.clear()
    try:
        assert runner.execute(sibling.pk)
    finally:
        runner.stopping.clear()
    run.refresh_from_db()
    sibling.refresh_from_db()
    assert run.status == "failed" and sibling.status == "ready"
    assert StepAttempt.system_queryset().get(step_run=sibling).result == "interrupted"
    assert not runner.execute(sibling.pk)
    with system_context(reason="fixtures.load"):
        StepRun.objects.filter(pk=sibling.pk).update(dispatched_at=Now() - timedelta(minutes=2))
    assert runner.redispatch() == 0
    assert all(name != "workflows.execute" for name, _ in sent)
    StepRun.objects.retry_step(failed, actor=actor)
    assert runner.redispatch() == 1
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
        failed.pk,
        sibling.pk,
    ]
