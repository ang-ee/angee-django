"""Celery routing, robust commit sends, reservation and timeout translation."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from celery.exceptions import Retry, SoftTimeLimitExceeded
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connection, transaction
from django.db.models.functions import Now
from psycopg.errors import LockNotAvailable
from rebac import system_context, to_subject_ref

from angee.base.testing.locks import submit, wait_for_lock
from angee.jobs.enqueue import celery_app
from angee.jobs.scheduler import DatabaseScheduler
from angee.jobs.testing import capture_task_sends
from angee.jobs.testing import routed_tasks as routed_tasks
from angee.workflows.managers import StepRunQuerySet, WorkflowRunManager, WorkflowRunQuerySet
from angee.workflows.runner import runner
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows.steps import StepMode, Workload, resolve_step
from angee.workflows.testing.concurrency import in_connection
from angee.workflows.testing.drivers import load_workflow, observe, run_until
from angee.workflows.testing.steps import Echo, MapEcho, body_rows, document, start_map
from angee.workflows_celery.constants import TICK_TASK
from angee.workflows_celery.delivery import CeleryScheduler, _VersionWorkloads
from angee.workflows_celery.tasks import execute

StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")
WorkflowVersion = apps.get_model("workflows", "WorkflowVersion")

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


def test_workflow_tick_keeps_expiry_after_beat_reload(settings):
    declaration = settings.CELERY_BEAT_SCHEDULE[TICK_TASK]
    assert declaration["options"] == {"expires": 45}

    entry = DatabaseScheduler.Entry.from_entry(TICK_TASK, app=celery_app, **declaration)
    entry.model.refresh_from_db()
    rebuilt = DatabaseScheduler.Entry(entry.model, app=celery_app)
    assert rebuilt.options["expires"] == 45


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("control", ["", "control"])
def test_beat_publishes_the_persisted_tick_to_the_selected_queue(routed_tasks, settings, control):
    settings.ANGEE_CONTROL_QUEUE = control
    settings.ANGEE_WORKFLOW_QUEUE = "steps"
    scheduler = DatabaseScheduler(app=celery_app, lazy=True)
    entries = settings.CELERY_BEAT_SCHEDULE
    scheduler.update_from_dict({TICK_TASK: {**entries[TICK_TASK], "options": {"queue": "old"}}})
    scheduler.update_from_dict(entries)
    entry = scheduler.all_as_schedule()[TICK_TASK]
    assert entry.model.queue is None and entry.options["expires"] == 45
    scheduler.apply_async(entry, advance=False)
    assert routed_tasks == [(TICK_TASK, control or "celery")]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("workflow", ["", "steps"])
@pytest.mark.parametrize("control", ["", "recovery"])
def test_only_cancellation_uses_control_for_workflow_sends(
    celery_scheduler,
    execution_actor,
    routed_tasks,
    settings,
    workflow,
    control,
):
    actor = execution_actor
    settings.ANGEE_WORKFLOW_QUEUE = workflow
    settings.ANGEE_CONTROL_QUEUE = control
    run = WorkflowRun.objects.start(load_workflow(document("entry"), actor=actor), actor=actor)
    run.cancel_on_commit(actor)
    scheduler = CeleryScheduler()
    scheduler.wake_run(run.pk)
    scheduler.wake_decisions(1)
    scheduler.wake_records(2, 3)
    assert routed_tasks == [
        ("workflows.execute", workflow or "celery"),
        ("workflows.cancel", control or "celery"),
        ("workflows.wake_run", workflow or "celery"),
        ("workflows.wake_decisions", workflow or "celery"),
        ("workflows.wake_records", workflow or "celery"),
    ]


@pytest.mark.django_db(transaction=True)
def test_redispatch_routes_to_workflow_queue(celery_scheduler, execution_actor, routed_tasks, settings):
    workflow = load_workflow(document("entry"), actor=execution_actor)
    run = WorkflowRun.objects.start(workflow, actor=execution_actor)
    with system_context(reason="fixtures.load"):
        StepRun.objects.filter(run=run).update(dispatched_at=Now() - timedelta(minutes=2))
    routed_tasks.clear()
    settings.ANGEE_WORKFLOW_QUEUE = "workflows"
    assert CeleryScheduler().redispatch() == 1
    assert routed_tasks == [("workflows.execute", "workflows")]


class BulkEcho(MapEcho):
    """A bulk body that accepts no configuration."""

    key = "bulk_echo"
    workload = Workload.BULK


@pytest.fixture
def workload_batch(celery_execution, register_step, settings, request):
    """Leave two versions and repeated body keys ready with the classifier still cold."""
    actor, sent = celery_execution
    register_step(BulkEcho)
    settings.ANGEE_WORKFLOW_QUEUE = "steps"
    settings.ANGEE_BULK_QUEUE = ""
    workflow = load_workflow(document("entry"), key="standard", actor=actor)
    standard = StepRun.system_queryset().get(run=WorkflowRun.objects.start(workflow, actor=actor))
    run, _ = start_map(actor, [1, 2], body=BulkEcho.key)
    bodies = list(body_rows(run).values_list("pk", flat=True))
    # Set the lane before preparing stamps so settings invalidation stays outside the query budget.
    settings.ANGEE_BULK_QUEUE = getattr(request, "param", "bulk")
    with system_context(reason="fixtures.load"):
        rows = StepRun.objects.filter(pk__in=[standard.pk, *bodies])
        rows.update(dispatched_at=Now() - timedelta(minutes=2), dispatches=0)
        ready = tuple(rows.ready_stamps())
    sent.clear()
    return standard.pk, bodies, ready, sent


@pytest.mark.parametrize("workload_batch", ["", "steps"], indirect=True)
def test_workload_no_queries_without_a_distinct_lane(workload_batch, django_assert_num_queries):
    _, _, ready, _ = workload_batch
    scheduler = CeleryScheduler()
    # Three reservations with their audits. Recovery adds locks and per-row savepoints.
    with django_assert_num_queries(27):
        scheduler.dispatch(ready)
    # PostgreSQL also reads, sets and restores lock_timeout.
    with django_assert_num_queries(39 if connection.vendor == "postgresql" else 36):
        assert scheduler.redispatch() == len(ready)


def test_workload_queries_batch_versions_and_reuse_across_schedulers(workload_batch, django_assert_num_queries):
    _, bodies, ready, _ = workload_batch
    # Dispatch and recovery have already entered their audited system context before classifying.
    with system_context(reason="test delivery batch"):
        # One savepoint pair around the step projection and any cold version load.
        for cost in (4, 3):
            with django_assert_num_queries(cost):
                assert CeleryScheduler()._bulk_queues(ready) == dict.fromkeys(bodies, "bulk")


def test_workload_missing_version_is_retried_next_batch(django_assert_num_queries):
    with system_context(reason="test delivery batch"):
        for _ in range(2):
            with django_assert_num_queries(1):
                assert _VersionWorkloads.for_batch({-1})[-1].workload("entry") is Workload.STANDARD


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "model",
    [
        StepRun,
        pytest.param(
            WorkflowVersion,
            marks=pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL aborts the transaction."),
        ),
    ],
)
def test_workload_read_error_preserves_dispatch_and_redispatch(workload_batch, model, caplog):
    standard, bodies, ready, sent = workload_batch
    ids = [standard, *bodies]

    def fail_read(execute, sql, params, many, context):
        if sql.startswith("SELECT") and model._meta.db_table in sql:
            if model is WorkflowVersion:
                # Make PostgreSQL reject the actual ORM query for integer version keys.
                params = ("invalid",) * len(params)
            elif "node_key" in sql:
                transaction.set_rollback(True)
                raise OperationalError("Step projection failed")
        return execute(sql, params, many, context)

    scheduler = CeleryScheduler()
    with connection.execute_wrapper(fail_read):
        scheduler.dispatch(ready)
        assert scheduler.redispatch() == len(ids)
    assert caplog.text.count("Workflow step classification failed") == 2
    assert [(p["kwargs"]["step_run_id"], p["queue"]) for name, p in sent if name == "workflows.execute"] == [
        (pk, None) for pk in ids * 2
    ]
    assert StepRun.system_queryset().filter(pk__in=ids, dispatches=2).count() == len(ids)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("recovery", [False, True], ids=["dispatch", "redispatch"])
def test_workload_routes_mapped_bodies_and_standard_together(workload_batch, recovery, monkeypatch):
    standard, bodies, ready, sent = workload_batch
    scheduler = CeleryScheduler()
    if recovery:
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk__in=[standard, *bodies]).update(dispatches=1)
        reserve = StepRunQuerySet.reserve_delivery

        def fail_one(rows, pk, stamp, **kwargs):
            reserved = reserve(rows, pk, stamp, **kwargs)
            if pk == bodies[0]:
                raise RuntimeError("Roll back this reservation alone")
            return reserved

        monkeypatch.setattr(StepRunQuerySet, "reserve_delivery", fail_one)
        assert scheduler.redispatch() == 2
        assert StepRun.system_queryset().get(pk=bodies[0]).dispatches == 1
        assert StepRun.system_queryset().get(pk=bodies[1]).dispatches == 2
        bodies = bodies[1:]
    else:
        scheduler.dispatch(ready)
        scheduler.dispatch(ready)
    assert [(payload["kwargs"], payload["queue"]) for name, payload in sent if name == "workflows.execute"] == [
        ({"step_run_id": standard}, None),
        *(({"step_run_id": pk}, "bulk") for pk in bodies),
    ]


@pytest.mark.django_db(transaction=True)
def test_workload_recovery_isolates_bad_versions_and_ignores_invalid_config(
    celery_execution,
    register_step,
    settings,
    caplog,
):
    actor, sent = celery_execution
    settings.ANGEE_BULK_QUEUE = ""
    register_step(BulkEcho)
    workflow = load_workflow(document("entry", step=BulkEcho.key), actor=actor)
    expected = {}
    reasons = []
    # Retained versions may no longer pass publication. Insert separate snapshots without mutating published rows.
    documents = [
        ({"nodes": []}, "ValidationError"),
        (document("elsewhere"), "KeyError"),
        (document("entry", step="retired"), "ImproperlyConfigured"),
        ({"nodes": {"entry": {"step": BulkEcho.key, "config": {"invalid": True}}}}, None),
    ]
    for number, (snapshot, reason) in enumerate(documents, start=2):
        with system_context(reason="fixtures.load"):
            version = workflow.versions.create(number=number, document=snapshot, content_hash=str(number))
        if reason:
            reasons.append((version.pk, "entry", reason))
        for _ in range(2):
            run = WorkflowRun.objects.start(workflow, actor=actor)
            with system_context(reason="fixtures.load"):
                WorkflowRun.objects.filter(pk=run.pk).update(version=version)
            expected[StepRun.system_queryset().get(run=run).pk] = None if reason else "bulk"
    run = WorkflowRun.objects.start(workflow, actor=actor)
    expected[StepRun.system_queryset().get(run=run).pk] = "bulk"
    sent.clear()
    settings.ANGEE_BULK_QUEUE = "bulk"
    caplog.clear()
    for _ in range(2):
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk__in=expected).update(dispatched_at=Now() - timedelta(minutes=2))
        assert CeleryScheduler().redispatch() == len(expected)
        assert {p["kwargs"]["step_run_id"]: p["queue"] for name, p in sent if name == "workflows.execute"} == expected
        sent.clear()
    warnings = [r for r in caplog.records if r.name == CeleryScheduler.__module__ and r.levelname == "WARNING"]
    assert sorted(r.args for r in warnings) == reasons


@pytest.mark.django_db(transaction=True)
def test_bulk_override_wins_over_workflow_lane(settings, routed_tasks):
    settings.ANGEE_WORKFLOW_QUEUE = "steps"
    CeleryScheduler._enqueue_execute(1, "bulk")
    assert routed_tasks == [("workflows.execute", "bulk")]


def test_retry_keeps_original_queue_after_route_change(settings, routed_tasks):
    settings.ANGEE_CONTROL_QUEUE = "control"
    cancel = celery_app.tasks["workflows.cancel"]
    cancel.push_request(
        args=(),
        kwargs={"run_id": 1, "actor": None},
        id="retry",
        called_directly=False,
        delivery_info={"exchange": "", "routing_key": "original"},
    )
    try:
        with pytest.raises(Retry):
            cancel.retry()
    finally:
        cancel.pop_request()
    assert routed_tasks == [("workflows.cancel", "original")]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("system", [False, True])
def test_busy_cancellation_retries_on_its_queue_with_the_original_actor(celery_execution, system, monkeypatch):
    actor, sent = celery_execution
    run = WorkflowRun.objects.start(load_workflow(document("entry"), actor=actor), actor=actor)
    sent.clear()
    payload = {"run_id": run.pk, "actor": None if system else str(to_subject_ref(actor))}
    # Resolve on the captured app before crossing to a new thread with its own current app.
    cancel = celery_app.tasks["workflows.cancel"]

    def deliver():
        cancel.push_request(
            args=(),
            kwargs=payload,
            id="busy",
            retries=4,
            called_directly=False,
            delivery_info={"exchange": "", "routing_key": "recovery"},
        )
        try:
            with pytest.raises(Retry):
                cancel.run(**payload)
        finally:
            cancel.pop_request()

    if connection.vendor == "postgresql":
        with ThreadPoolExecutor(max_workers=1) as pool, WorkflowRun.objects.lock_run(run.pk):
            pool.submit(in_connection, deliver).result(timeout=2)
    else:
        # SQLite ignores SELECT FOR UPDATE. Inject the driver's lock failure at the same boundary.
        def busy(*args, **kwargs):
            raise OperationalError from LockNotAvailable()

        with monkeypatch.context() as patch:
            patch.setattr(WorkflowRunQuerySet, "lock_owned_runs", busy)
            deliver()

    run.refresh_from_db()
    assert run.status == RunStatus.RUNNING
    [(name, retry)] = sent
    assert name == "workflows.cancel" and retry["kwargs"] == payload and retry["queue"] == "recovery"
    assert retry["retries"] == 5 and 0 < retry["countdown"] <= 15
    cancel(**retry["kwargs"])
    run.refresh_from_db()
    assert run.status == RunStatus.CANCELED


@pytest.mark.django_db(transaction=True)
def test_tick_reaps_expired_claims_before_a_failing_redispatch(celery_execution, register_step, monkeypatch):
    actor, _ = celery_execution

    class Crash(BaseException):
        pass

    class CrashedIO(Echo):
        mode = StepMode.IO

        def run(self, ctx):
            raise Crash

    register_step(CrashedIO)
    run = WorkflowRun.objects.start(load_workflow(document("entry"), actor=actor), actor=actor)
    step = StepRun.system_queryset().get(run=run)
    with pytest.raises(Crash):
        runner.execute(step.pk)
    with system_context(reason="fixtures.load"):
        StepRun.objects.filter(pk=step.pk).update(deadline_at=Now() - timedelta(seconds=1))

    def unavailable(self):
        raise RuntimeError("Redispatch unavailable")

    monkeypatch.setattr(CeleryScheduler, "redispatch", unavailable)
    with pytest.raises(RuntimeError, match="Redispatch unavailable"):
        runner.tick()
    assert StepAttempt.system_queryset().get(step_run=step).result == "timed_out"


def due_steps_and_overdue_delivery(actor):
    workflow = load_workflow(document("entry", step="pause"), actor=actor)
    rows = [StepRun.system_queryset().get(run=WorkflowRun.objects.start(workflow, actor=actor)) for _ in range(3)]
    first, second, overdue = rows
    assert runner.execute(first.pk)
    assert runner.execute(second.pk)
    with system_context(reason="fixtures.load"):
        StepRun.objects.filter(pk=overdue.pk).update(dispatched_at=Now() - timedelta(minutes=2))
    return first, second, overdue


@pytest.mark.django_db(transaction=True)
def test_tick_leaves_a_busy_step_pending_and_redispatches(celery_execution, monkeypatch, caplog):
    actor, _ = celery_execution
    busy, other, _ = due_steps_and_overdue_delivery(actor)
    caplog.set_level("INFO", logger="angee.workflows")
    if connection.vendor == "postgresql":
        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            busy.lock_subject()
            future, pid = submit(pool, runner.tick)
            wait_for_lock(pid, future)
            result = future.result(timeout=2)
    else:
        wake = StepRunQuerySet.to_ready

        def contention(rows, **kwargs):
            if rows.filter(pk=busy.pk).exists():
                raise OperationalError from LockNotAvailable()
            return wake(rows, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(StepRunQuerySet, "to_ready", contention)
            result = runner.tick()
    assert result["woken"] == result["redispatched"] == 1
    assert f"tick candidate {busy.pk} skipped" in caplog.text
    assert StepRun.system_queryset().get(pk=busy.pk).status == StepRunStatus.WAITING
    assert StepRun.system_queryset().get(pk=other.pk).status == StepRunStatus.READY
    assert runner.tick()["woken"] == 1
    assert StepRun.system_queryset().get(pk=busy.pk).status == StepRunStatus.READY


@pytest.mark.django_db(transaction=True)
def test_recovery_deadline_yields_to_redispatch_between_candidates(celery_execution, monkeypatch):
    actor, sent = celery_execution
    _, second, overdue = due_steps_and_overdue_delivery(actor)
    sent.clear()
    clock = time.monotonic()
    wake = StepRunQuerySet.to_ready

    def slow_wake(rows, **kwargs):
        nonlocal clock
        clock += 11
        return wake(rows, **kwargs)

    def late_phase(self):
        pytest.fail("Recovery started another phase after its deadline.")

    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: clock)
        patch.setattr(StepRunQuerySet, "to_ready", slow_wake)
        patch.setattr(WorkflowRunManager, "prune", late_phase)
        result = runner.tick()
    assert result["woken"] == result["redispatched"] == 1
    assert result["pruned"] == 0
    assert StepRun.system_queryset().get(pk=second.pk).status == StepRunStatus.WAITING
    assert sent[-1][1]["kwargs"] == {"step_run_id": overdue.pk}
    assert runner.tick()["woken"] == 1


@pytest.mark.django_db(transaction=True)
def test_redispatch_limits_each_tick_and_advances_oldest_first(celery_execution, map_steps, settings, caplog):
    actor, sent = celery_execution
    settings.ANGEE_WORKFLOW_MAP_CONCURRENCY = 27
    run, _ = start_map(actor, list(range(27)))
    ids = list(body_rows(run).values_list("pk", flat=True))
    with system_context(reason="fixtures.load"):
        StepRun.objects.filter(pk__in=ids).update(dispatched_at=Now() - timedelta(minutes=2))
        StepRun.objects.filter(pk=ids[-1]).update(dispatched_at=Now() - timedelta(minutes=3))
    sent.clear()
    caplog.set_level("INFO", logger="angee.workflows_celery")
    assert runner.tick()["redispatched"] == 25
    assert runner.tick()["redispatched"] == 2
    assert runner.tick()["redispatched"] == 0
    assert caplog.text.count("redispatch cap 25 reached") == 1
    assert "2 overdue deliveries left" in caplog.text
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
        ids[-1],
        *sorted(ids[:-1]),
    ]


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
        key="delivery_backlog",
        actor=actor,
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
            StepRunStatus.READY,
            count,
            0,
            "",
        )
    retained_run = WorkflowRun.system_queryset().get(pk=run.pk)
    assert (retained_run.status, retained_run.outcome, retained_run.error) == (RunStatus.RUNNING, "", "")
    assert not StepRun.system_queryset().filter(run=run, node_key="recover").exists()
    assert not StepAttempt.system_queryset().filter(step_run=step_run).exists()

    copies = [payload for name, payload in sent if name == "workflows.execute"]
    assert len(copies) == 23
    assert all(payload["queue"] is None and payload["expires"] is None for payload in copies)
    assert execute(**copies[0]["kwargs"])
    assert not any(execute(**payload["kwargs"]) for payload in copies[1:])
    assert StepAttempt.system_queryset().filter(step_run=step_run).count() == 1
    assert WorkflowRun.system_queryset().get(pk=run.pk).status == RunStatus.SUCCEEDED
    assert next(payload for name, payload in sent if name == "workflows.wake_run")["queue"] is None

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
        step_run.pk,
        step_run.pk,
    ]
    assert StepRun.system_queryset().get(pk=step_run.pk).dispatches == 1


@pytest.mark.django_db(transaction=True)
def test_tick_still_redispatches_after_a_late_lifecycle_failure(celery_execution, monkeypatch):
    """A failing prune does not prevent sending an older READY step."""
    actor, sent = celery_execution
    workflow = load_workflow(document("entry"), key="tick_lifecycle_failure", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    step_run = StepRun.system_queryset().get(run=run)
    with system_context(reason="fixtures.load"):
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
    workflow = load_workflow(
        {
            "nodes": {
                "entry": {"step": "echo", "next": {"done": ["failure", *siblings]}},
                "failure": {"step": "reject"},
                **{key: {"step": "echo"} for key in siblings},
            }
        },
        key="terminal_batch",
        actor=actor,
    )
    failed = WorkflowRun.objects.start(workflow, actor=actor)
    assert runner.execute(StepRun.system_queryset().get(run=failed, node_key="entry").pk)
    assert runner.execute(StepRun.system_queryset().get(run=failed, node_key="failure").pk)
    assert WorkflowRun.system_queryset().get(pk=failed.pk).status == RunStatus.FAILED
    retained = StepRun.system_queryset().filter(run=failed, status=StepRunStatus.READY)
    assert retained.count() == 101

    live_workflow = load_workflow(document("entry"), key="live_after_terminal_batch", actor=actor)
    live = WorkflowRun.objects.start(live_workflow, actor=actor)
    live_step = StepRun.system_queryset().get(run=live)
    with system_context(reason="fixtures.load"):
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
def test_robust_delivery_failure_keeps_commit_and_later_callbacks(celery_execution, caplog):
    actor, _sent = celery_execution
    workflow = load_workflow(document("entry"), actor=actor)
    target = WorkflowRun.objects.start(workflow, actor=actor)
    observed = []

    with capture_task_sends(error=RuntimeError("Task transport unavailable")), transaction.atomic():
        target.cancel_on_commit(actor)
        transaction.on_commit(lambda: observed.append("committed"))
    assert observed == ["committed"]
    assert "Task transport unavailable" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_child_delivery_failures_cannot_suppress_parent_publication(child_graph, caplog):
    """Nested dispatch and terminal wake failures leave all committed changes observable."""
    _, _, admitted, build = child_graph
    parent, _ = build()
    with (
        observe(WorkflowRun) as published,
        capture_task_sends(
            error=RuntimeError("Broker unavailable during child delivery."),
        ),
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
    with system_context(reason="fixtures.load"):
        StepRun.objects.filter(run=run, node_key="items.body").update(dispatched_at=Now() - timedelta(minutes=2))
        StepRun.objects.filter(pk=oldest.pk).update(dispatched_at=Now() - timedelta(minutes=3))
    sent.clear()

    assert runner.execute(first.pk)
    new = body_rows(run).get(map_index=24)
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [new.pk]

    assert runner.redispatch() == len(siblings)
    assert [payload["kwargs"]["step_run_id"] for name, payload in sent if name == "workflows.execute"] == [
        new.pk,
        oldest.pk,
        *(step.pk for step in siblings[:-1]),
    ]
    assert runner.redispatch() == 0
    assert StepAttempt.system_queryset().filter(step_run__run=run).count() == 2


@pytest.mark.usefixtures("celery_scheduler")
@pytest.mark.parametrize("soft, hard", [(840, 900), (120, 90)])
@pytest.mark.parametrize("margin_ms", [1, 0, -1])
def test_io_timeout_preserves_settlement_time_below_both_worker_limits(
    register_step,
    settings,
    soft,
    hard,
    margin_ms,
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
