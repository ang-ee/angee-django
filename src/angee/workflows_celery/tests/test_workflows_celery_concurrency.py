"""PostgreSQL races in Celery delivery reservation, hand-back and recovery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event, Lock, local

import pytest
from django.apps import apps
from django.db import connection, transaction
from django.db.models.functions import Now
from rebac import system_context

from angee.jobs.enqueue import celery_app
from angee.workflows.managers import WorkflowRunQuerySet
from angee.workflows.runner import runner
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows.testing.concurrency import fanout, in_connection, row
from angee.workflows.testing.drivers import load_workflow
from angee.workflows.testing.steps import Echo, document
from angee.workflows_celery import tasks as workflow_tasks
from angee.workflows_celery.delivery import CeleryScheduler

StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("workflow_step_classes"),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required."),
]


def test_t2_serialized_branch_settlements_plan_one_join(celery_execution, register_step):
    """Deliver overlapping branches and consume only their actual commit messages."""
    actor, sent = celery_execution
    run = fanout(actor, "join")
    sent.clear()
    entered, release = Event(), Event()

    class BlockingBranch(Echo):
        def run(self, ctx):
            if ctx.step_run.node_key == "left":
                entered.set()
                assert release.wait(10)
            return ctx.done(ctx.input)

    register_step(BlockingBranch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(in_connection, runner.execute, row(run, "left").pk)
        assert entered.wait(10)
        try:
            second = pool.submit(in_connection, runner.execute, row(run, "right").pk)
            assert second.result(timeout=5) is False
            assert sent == []
        finally:
            release.set()
        assert first.result(timeout=10)
    # No table scan drives recovery: only messages sent by committed advances.
    delivered = 0
    handlers = {task.name: task for task in (workflow_tasks.execute, workflow_tasks.wake_run)}
    while delivered < len(sent):
        assert delivered < 20, "Unexpected redispatch loop."
        name, envelope = sent[delivered]
        handlers[name](**envelope["kwargs"])
        delivered += 1
    assert row(run, "join").pk in [envelope["kwargs"]["step_run_id"] for name, envelope in sent
                                   if name == "workflows.execute"]
    assert row(run, "join").status == StepRunStatus.SUCCEEDED
    assert StepRun.system_queryset().filter(run=run, node_key="join").count() == 1
    assert StepAttempt.system_queryset().filter(step_run__run=run, step_run__node_key="join").count() == 1
    assert WorkflowRun.system_queryset().get(pk=run.pk).status == RunStatus.SUCCEEDED


def test_t15_busy_branch_is_dispatched_on_holder_commit_without_tick(celery_execution, register_step, monkeypatch):
    """A busy sibling gets a fresh commit-time send from its successful lock holder."""
    actor, _ = celery_execution
    run = fanout(actor, "prompt_branch")
    left, right = row(run, "left"), row(run, "right")
    entered, release = Event(), Event()
    sends, mutex = [], Lock()

    def send(name, **kwargs):
        with mutex:
            sends.append(kwargs["kwargs"]["step_run_id"])

    class BlockingBranch(Echo):
        def run(self, ctx):
            if ctx.step_run.node_key == "left":
                entered.set()
                assert release.wait(10)
            return ctx.done(ctx.input)

    monkeypatch.setattr(celery_app, "send_task", send)
    register_step(BlockingBranch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(in_connection, runner.execute, left.pk)
        assert entered.wait(10)
        try:
            dropped = pool.submit(in_connection, runner.execute, right.pk)
            assert dropped.result(timeout=5) is False
            assert sends == []
        finally:
            release.set()
        assert first.result(timeout=10)
        assert right.pk in sends, "Holder commit must restore the busy branch's delivery."
        second = pool.submit(in_connection, runner.execute, right.pk)
        assert second.result(timeout=5)
    assert row(run, "right").status == StepRunStatus.SUCCEEDED
    assert row(run, "right").dispatches == 0
    assert row(run, "join").status == StepRunStatus.READY


@pytest.mark.parametrize("first_holder", ["worker", "tick"])
def test_t16_redispatch_and_settlement_follow_both_lock_orders(celery_execution, register_step, first_holder):
    """Both candidate orders skip a busy run and commit without a lock inversion."""
    actor, sent = celery_execution
    workflow = load_workflow(document("entry"), key="tick_race", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    step_run = row(run)
    with system_context(reason="test.old_delivery"):
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk=step_run.pk).update(dispatched_at=Now() - timedelta(seconds=61))
    entered, release = Event(), Event()
    def after_run_selection(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if f'FOR NO KEY UPDATE OF "{WorkflowRun._meta.db_table}" SKIP LOCKED' in sql:
            entered.set()
            assert release.wait(10)
        return result

    def tick():
        with connection.execute_wrapper(after_run_selection):
            return runner.redispatch()

    class BlockingWorker(Echo):
        def run(self, ctx):
            if first_holder == "worker":
                entered.set()
                assert release.wait(10)
            return ctx.done(ctx.input)

    register_step(BlockingWorker)
    with ThreadPoolExecutor(max_workers=2) as pool:
        action = tick if first_holder == "tick" else lambda: runner.execute(step_run.pk)
        first = pool.submit(in_connection, action)
        assert entered.wait(10)
        try:
            if first_holder == "worker":
                assert StepRun.system_queryset().filter(pk=step_run.pk, status="ready").exists()
                assert pool.submit(in_connection, runner.redispatch).result(timeout=5) == 0
            else:
                assert pool.submit(in_connection, runner.execute, step_run.pk).result(timeout=5) is False
        finally:
            release.set()
        assert first.result(timeout=10) == (1 if first_holder == "worker" else 0)
    if first_holder == "tick":
        # Hand-back invalidates the sweep's snapshot and stays recoverable by age.
        returned = row(run)
        assert returned.dispatched_at > step_run.dispatched_at and returned.dispatches == 0
        assert runner.redispatch() == 0
        with system_context(reason="test age a returned delivery"):
            with system_context(reason="fixtures.load"):
                StepRun.objects.filter(pk=returned.pk).update(dispatched_at=Now() - timedelta(minutes=2))
        assert runner.redispatch() == 1
        assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
            step_run.pk, step_run.pk,
        ]
        assert runner.execute(step_run.pk)
    assert runner.redispatch() == 0
    assert row(run).status == StepRunStatus.SUCCEEDED and row(run).dispatches == 0
    assert WorkflowRun.system_queryset().get(pk=run.pk).status == RunStatus.SUCCEEDED


def test_t15_duplicate_delivery_holder_restores_busy_sibling(celery_execution, monkeypatch):
    """A duplicate that became stale before locking still restores a busy sibling."""
    actor, sent = celery_execution
    run = fanout(actor, "duplicate_holder")
    left, right = row(run, "left"), row(run, "right")
    pending, allow_lock, locked, release = Event(), Event(), Event(), Event()
    role = local()
    original_hold = WorkflowRunQuerySet.lock_run

    @contextmanager
    def lock_run(self, run_id, *, skip_locked=False, **kwargs):
        duplicate = getattr(role, "duplicate", False)
        if duplicate:
            pending.set()
            assert allow_lock.wait(10)
        with original_hold(self, run_id, skip_locked=skip_locked, **kwargs) as held:
            if duplicate:
                assert held is not None
                locked.set()
                assert release.wait(10)
            yield held

    def duplicate():
        role.duplicate = True
        return runner.execute(left.pk)

    monkeypatch.setattr(WorkflowRunQuerySet, "lock_run", lock_run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        stale = pool.submit(in_connection, duplicate)
        assert pending.wait(10)
        assert runner.execute(left.pk)
        sent.clear()
        allow_lock.set()
        assert locked.wait(10)
        try:
            assert pool.submit(in_connection, runner.execute, right.pk).result(timeout=5) is False
            assert sent == []
        finally:
            release.set()
        assert stale.result(timeout=10) is False
    assert right.pk in [envelope["kwargs"]["step_run_id"] for _, envelope in sent]
    assert runner.execute(right.pk)
    assert row(run, "right").status == StepRunStatus.SUCCEEDED
    assert row(run, "right").dispatches == 0
    assert StepAttempt.system_queryset().filter(step_run=left).count() == 1


def test_a_returned_delivery_leaves_a_row_someone_is_claiming(celery_execution):
    """Handing a delivery back waits a moment for the row, then leaves it and keeps the connection usable."""
    actor, sent = celery_execution
    workflow = load_workflow(document("entry"), key="return_locked_row", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    step_run = row(run)
    locked, release = Event(), Event()

    def claim_lock():
        with transaction.atomic(), system_context(reason="test.concurrent_claim"):
            StepRun.objects.filter(pk=step_run.pk).lock_if_supported().get()
            locked.set()
            assert release.wait(10)

    def hand_back():
        with system_context(reason="test.return_delivery"):
            StepRun.objects.return_delivery(step_run.pk, wait=timedelta(milliseconds=100))
            returned = row(run).dispatched_at != step_run.dispatched_at
            # The connection is not left in a failed transaction or with the short lock timeout.
            return returned, StepRun.objects.filter(pk=step_run.pk).count()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimant = pool.submit(in_connection, claim_lock)
        assert locked.wait(5)
        try:
            assert pool.submit(in_connection, hand_back).result(timeout=5) == (0, 1)
            assert row(run).dispatched_at == step_run.dispatched_at
        finally:
            release.set()
        claimant.result(timeout=5)
    assert hand_back() == (1, 1)
    assert row(run).dispatched_at > step_run.dispatched_at


def test_commit_dispatch_skips_a_locked_row_and_reserves_its_stamp_once(celery_execution):
    """The adapter neither waits for a row lock nor reserves the same stamp twice."""
    actor, sent = celery_execution
    workflow = load_workflow(document("entry"), key="dispatch_locked_row", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    # Its first copy is old enough to count as lost, so a scope that passes by would send another.
    with system_context(reason="test.dispatch_locked_row"):
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(run=run).update(dispatched_at=Now() - timedelta(seconds=61))
    step_run = row(run)
    with system_context(reason="test unreserved delivery"):
        rows = StepRun.objects.filter(pk=step_run.pk)
        rows.update(dispatches=0)
        ready = tuple(rows.ready_stamps())
    sent.clear()
    locked, release = Event(), Event()

    def claim_lock():
        with transaction.atomic(), system_context(reason="test concurrent claim"):
            StepRun.objects.filter(pk=step_run.pk).lock_if_supported().get()
            locked.set()
            assert release.wait(10)

    def dispatch():
        CeleryScheduler().dispatch(ready)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimant = pool.submit(in_connection, claim_lock)
        assert locked.wait(5)
        try:
            pool.submit(in_connection, dispatch).result(timeout=5)
            assert sent == []
        finally:
            release.set()
        claimant.result(timeout=5)

    dispatch()
    dispatch()
    assert len(sent) == 1
    retained = row(run)
    assert (retained.dispatched_at, retained.dispatches) == (step_run.dispatched_at, 1)


def test_recovery_cannot_change_stamps_under_another_run_lock(celery_execution):
    """An overdue row is only sent by a sweep that can lock its run."""
    actor, sent = celery_execution
    workflow = load_workflow(document("entry"), key="sweep_and_scope", actor=actor)
    held_run = WorkflowRun.objects.start(workflow, actor=actor)
    free_run = WorkflowRun.objects.start(workflow, actor=actor)
    held_row, free_row = row(held_run), row(free_run)
    with system_context(reason="test old deliveries"):
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk=held_row.pk).update(dispatched_at=Now() - timedelta(minutes=3))
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk=free_row.pk).update(dispatched_at=Now() - timedelta(minutes=2))
    held_stamp = row(held_run).dispatched_at
    sent.clear()

    with ThreadPoolExecutor(max_workers=1) as pool, WorkflowRun.objects.lock_run(held_run.pk):
        assert pool.submit(in_connection, runner.redispatch).result(timeout=5) == 1
        assert row(held_run).dispatched_at == held_stamp
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [free_row.pk]

    assert runner.redispatch() == 1
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
        free_row.pk, held_row.pk,
    ]
    assert runner.redispatch() == 0


def test_busy_map_rows_do_not_consume_the_delivery_batch(celery_execution, settings):
    """A thousand older rows on a locked run cannot hide a newer free run."""
    actor, sent = celery_execution
    settings.ANGEE_WORKFLOW_MAP_CONCURRENCY = 1000
    workflow = load_workflow(
        {"nodes": {"items": {"step": "map", "body": {"step": "echo"}}}},
        key="busy_prefix", actor=actor,
    )
    held = WorkflowRun.objects.start(workflow, actor=actor, input={"items": [{"value": n} for n in range(1000)]})
    assert runner.execute(row(held, "items").pk)
    ready_items = StepRun.system_queryset().filter(run=held, node_key="items.body", status=StepRunStatus.READY)
    assert ready_items.count() == 1000

    free = WorkflowRun.objects.start(load_workflow(document("entry"), key="free_run", actor=actor), actor=actor)
    free_step = row(free)
    with system_context(reason="test age busy prefix"):
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk__in=ready_items.values("pk")).update(dispatched_at=Now() - timedelta(minutes=3))
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk=free_step.pk).update(dispatched_at=Now() - timedelta(minutes=2))
    sent.clear()

    with WorkflowRun.objects.lock_run(held.pk), ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(in_connection, runner.redispatch).result(timeout=10) == 1
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
        free_step.pk,
    ]
    assert runner.execute(free_step.pk)
    assert ready_items.count() == 1000


def test_one_broker_failure_preserves_other_callbacks_and_recovers(celery_execution, monkeypatch, caplog):
    """A broker error on one committed branch leaves its sibling's send intact."""
    actor, sent = celery_execution
    workflow = load_workflow(
        {"nodes": {"entry": {"step": "echo", "next": {"done": ["left", "right"]}},
                   "left": {"step": "echo"}, "right": {"step": "echo"}}},
        key="broker_recovery", actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor)
    sent.clear()
    capture = celery_app.send_task
    failed = []

    def fail_first(name, **payload):
        if not failed:
            failed.append(payload["kwargs"]["step_run_id"])
            raise RuntimeError("Broker unavailable")
        return capture(name, **payload)

    with monkeypatch.context() as patch:
        patch.setattr(celery_app, "send_task", fail_first)
        assert runner.execute(row(run).pk)
    assert "Broker unavailable" in caplog.text
    left, right = row(run, "left"), row(run, "right")
    assert failed == [left.pk]
    assert (left.status, left.attempt, left.dispatches) == (StepRunStatus.READY, 0, 1)
    assert [payload["kwargs"]["step_run_id"] for _, payload in sent] == [right.pk]

    with system_context(reason="test missed broker delivery"):
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk=left.pk).update(dispatched_at=Now() - timedelta(seconds=61))
    assert runner.redispatch() == 1
    assert [payload["kwargs"]["step_run_id"] for _, payload in sent] == [right.pk, left.pk]
    assert runner.execute(right.pk)
    assert runner.execute(left.pk)
    assert WorkflowRun.system_queryset().get(pk=run.pk).status == RunStatus.SUCCEEDED
