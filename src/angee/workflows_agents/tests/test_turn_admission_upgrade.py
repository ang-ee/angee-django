"""Exercise the actual host plans and the evidence required to bind a legacy turn."""

from datetime import datetime, timedelta
from importlib import import_module
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState
from django.utils import timezone

from angee.agents.compose_migrations.agents import turn_admission_delivery_window, turn_admission_fields
from angee.agents.testing import drivers
from angee.base.testing.migrations import project_history
from angee.jobs.testing import capture_tasks as capture_tasks  # noqa: F401
from angee.workflows.compose_migrations.workflows import run_generation
from angee.workflows.runner import runner
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows_agents.tests.test_agent_call import make_agent
from angee.workflows_agents.tests.test_turn_admission import UNVERIFIED, conversation
from angee.workflows_agents.tests.test_turn_stopping_upgrade import (
    A1,
    A2,
    G1,
    M1,
    M2,
    M3,
    W1,
    W2,
    StepWatch,
    _install,
    _restore_schema,
    _state_4b,
    _verify,
)
from angee.workflows_agents.tests.test_workflow_agent_steps import (
    AgentSession,
    AgentTurn,
    StepRun,
    WorkflowRun,
    start_conversation,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("capture_tasks")]


def test_turn_admission_templates_match_model_state():

    state = _state_4b()
    for module, label in (
        (turn_admission_fields, "agents"),
        (run_generation, "workflows"),
        (turn_admission_delivery_window, "agents"),
    ):
        state = module.Migration("test", label).mutate_state(state)
    changes = MigrationAutodetector(state, ProjectState.from_apps(apps))._detect_changes()
    assert not changes.keys() & {"agents", "workflows"}


def assert_bound(turn, run, step):
    turn.refresh_from_db()
    assert turn.status == "pending" and turn.admission_refusal == ""
    assert turn.admission_content_type == ContentType.objects.get_for_model(WorkflowRun)
    assert turn.admission_object_id == run.pk and turn.admission_generation == 0
    assert turn.admission_deadline == datetime.fromisoformat(step.state["deadline"]).replace(microsecond=0)


def assert_quarantined(turn):
    turn.refresh_from_db()
    assert (turn.status, turn.admission_refusal, turn.governed) == ("canceled", "unverified", False)


def _conversations(actor, *names):
    agent = make_agent(actor)
    workflow = load_workflow({"nodes": {"ask": conversation(agent)}}, actor=actor)
    cases = {}
    for case in names:
        run = run_until(start_run(workflow, actor=actor, input={"topic": case}))
        step = StepRun.system_queryset().get(run=run)
        watch = StepWatch.system_queryset().get(step_run=step)
        turn = AgentTurn.system_queryset().get(pk=watch.object_id)
        cases[case] = run, step, watch, turn
    return cases


def _install_4b(history, boundary):
    _install(history, bridge=True, direct=False)
    assert MigrationRecorder(connection).migration_qs.filter(app="agents", name=M1).update(applied=boundary) == 1


def test_4b_host_disposes_every_pending_turn(execution, tmp_path):
    actor, _ = execution
    cases = _conversations(
        actor,
        "verified",
        "two",
        "terminal",
        "stopped",
        "failed",
        "retried",
        "ready",
        "time",
        "extra",
        "missing",
        "session",
        "redispatches",
        "mismatch",
        "running_since",
        "stopping_since",
        "deadline",
        "marker",
        "unmarked",
        "started",
    )
    session = cases["started"][-1].session
    started = drivers.dead_worker(session)
    ordinary = session.post("Ordinary", actor=actor)
    old = session.post("Legacy", actor=actor)
    boundary = ordinary.created_at - timedelta(hours=1)
    state = _restore_schema(direct=False).apps
    turns = state.get_model("agents", "AgentTurn")._base_manager
    turns.filter(pk=old.pk).update(created_at=boundary - timedelta(seconds=1))
    watches = state.get_model("workflows", "StepWatch")._base_manager
    watches.update(pending=False)
    for case, (run, step, watch, turn) in cases.items():
        runs = state.get_model("workflows", "WorkflowRun")._base_manager.filter(pk=run.pk)
        steps = state.get_model("workflows", "StepRun")._base_manager.filter(pk=step.pk)
        records = state.get_model("workflows", "StepRecord")._base_manager.filter(run_id=run.pk)
        created = records.filter(content_type_id=watch.content_type_id, object_id=turn.pk, operation="created")
        deadline = datetime.fromisoformat(step.state["deadline"])
        if case != "unmarked":
            turns.filter(pk=turn.pk).update(dispatch_expires=deadline + timedelta(seconds=case == "mismatch"))
        if case == "two":
            record = created.get()
            record.pk = record.step_run_id = None
            record.save(force_insert=True)
        elif case == "terminal":
            runs.update(status="failed", finished_at=timezone.now())
        elif case == "stopped":
            runs.update(stopped_at=timezone.now())
        elif case == "failed":
            assert (
                state.get_model("workflows", "StepAttempt")
                ._base_manager.filter(step_run_id=step.pk)
                .update(result="failed")
            )
        elif case == "retried":
            steps.update(retries=1, state={**step.state, "retry": 1})
        elif case == "ready":
            steps.update(status="ready", waiting_kind=None, wake_at=None)
        elif case == "time":
            steps.update(waiting_kind="time")
        elif case == "extra":
            extra = watches.get(pk=watch.pk)
            extra.pk, extra.object_id = None, ordinary.pk
            extra.save(force_insert=True)
        elif case == "missing":
            watches.filter(pk=watch.pk).delete()
        elif case == "session":
            records.filter(content_type__model="agentsession").delete()
        elif case == "marker":
            created.delete()
        elif case in ("redispatches", "running_since", "stopping_since", "deadline"):
            value = {"redispatches": 1, "deadline": "garbage"}.get(case, deadline.isoformat())
            steps.update(state={**step.state, case: value})
    with project_history(tmp_path) as history:
        _install_4b(history, boundary)
        history.migrate("agents", A2)

    stamp = ordinary.updated_at
    ordinary.refresh_from_db()
    assert ordinary.status == "pending" and not ordinary.governed and ordinary.updated_at == stamp
    assert_quarantined(old)
    started.refresh_from_db()
    assert started.status == "running" and not started.governed
    for case, (run, step, watch, turn) in cases.items():
        if case == "verified":
            assert_bound(turn, run, step)
        elif case != "started":
            assert_quarantined(turn)
        if case != "missing":
            watch.refresh_from_db()
            assert watch.pending == (case not in {"verified", "started", "ready", "time"}), case
    run, step, watch, turn = cases["redispatches"]
    assert runner.wake_records(content_type_id=watch.content_type_id, object_id=turn.pk) == 1
    run_until(run)
    step.refresh_from_db()
    assert (step.status, step.failure_reason) == ("failed", UNVERIFIED)
    StepRun.objects.retry_step(step, actor=actor)
    run_until(run)
    fresh = AgentTurn.system_queryset().get(admission_object_id=run.pk, status="pending")
    assert fresh.pk != turn.pk and fresh.admission_generation == run.generation == 1


def test_direct_4a_upgrade_quarantines_every_unverified_pending_turn(execution, tmp_path):
    actor, _ = execution
    run, session = start_conversation(actor)
    step = StepRun.system_queryset().get(run=run)
    turn = AgentTurn.system_queryset().get(session=session)
    ordinary = session.post("legacy", actor=actor)
    _restore_schema(direct=True)
    with project_history(tmp_path) as history:
        _install(history, bridge=True, direct=True)
        history.migrate("agents", A2)
    assert_bound(turn, run, step)
    assert_quarantined(ordinary)
    if connection.vendor == "postgresql":
        assert all(ok for ok, _ in _verify().values())


def test_disposition_is_idempotent_before_the_column_is_dropped(execution, tmp_path):
    actor, _ = execution
    cases = _conversations(actor, "verified", "unmarked")
    run, step, watch, verified = cases["verified"]
    _, _, unmarked_watch, unmarked = cases["unmarked"]
    ordinary = verified.session.post("Ordinary", actor=actor)
    legacy = _restore_schema(direct=False).apps
    legacy.get_model("agents", "AgentTurn")._base_manager.filter(pk=verified.pk).update(
        dispatch_expires=datetime.fromisoformat(step.state["deadline"])
    )
    with project_history(tmp_path) as history:
        _install_4b(history, ordinary.created_at - timedelta(hours=1))
        history.migrate("workflows", W2)
        loader = MigrationExecutor(connection).loader
        state = loader.project_state(sorted(loader.applied_migrations.keys() & loader.graph.nodes.keys())).apps
        module = import_module(f"{history.modules['workflows']}.{W2}")
        turns = state.get_model("agents", "AgentTurn")._base_manager
        watches = state.get_model("workflows", "StepWatch")._base_manager
        pending = turns.filter(status="pending")
        assert pending.get(module.BOUND).pk == verified.pk
        assert pending.get(module.ORDINARY).pk == ordinary.pk
        assert dict(watches.values_list("pk", "pending")) == {watch.pk: False, unmarked_watch.pk: True}

        def snapshot():
            return list(turns.order_by("pk").values()), list(watches.order_by("pk").values())

        before = snapshot()
        with connection.schema_editor() as editor:
            module.dispose_legacy_turns(state, editor)
        assert before == snapshot()
        history.migrate("agents", A2)
    assert_bound(verified, run, step)
    assert_quarantined(unmarked)


def test_disposition_validation_refuses_unresolved_rows(execution, tmp_path):
    actor, _ = execution
    _, session = start_conversation(actor)
    turn = AgentTurn.system_queryset().get(session=session)
    second = session.post("Unproven", actor=actor)
    state = _restore_schema(direct=False).apps
    turns = state.get_model("agents", "AgentTurn")._base_manager
    turns.filter(pk=second.pk).update(dispatch_expires=timezone.now())
    with project_history(tmp_path) as history:
        _install(history, bridge=True, direct=False)
        module = import_module(f"{history.modules['workflows']}.{W2}")
        classify = module.classify_pending

        def skip_second(*args, **kwargs):
            if kwargs["pk"] != second.pk:
                return classify(*args, **kwargs)

        with patch.object(module, "classify_pending", skip_second), pytest.raises(RuntimeError, match="marked_unbound"):
            history.migrate("workflows", W2)
        assert not history.applied("workflows", W2)
        assert turns.get(pk=turn.pk).status == "pending"
        history.migrate("agents", A2)
    assert_quarantined(second)


def test_missing_turn_content_type_still_disposes_marked_turns(execution, tmp_path):
    actor, _ = execution
    session = AgentSession.objects.start(make_agent(actor), actor=actor, user=actor, context={})
    marked, legacy = (session.post(body, actor=actor) for body in ("Marked", "Old"))
    state = _restore_schema(direct=False).apps
    types = state.get_model("contenttypes", "ContentType")._base_manager
    types.filter(app_label="agents", model="agentturn").update(model="temporarily_absent")
    turns = state.get_model("agents", "AgentTurn")._base_manager
    turns.filter(pk=marked.pk).update(dispatch_expires=timezone.now(), created_at=timezone.now() + timedelta(days=1))
    with project_history(tmp_path) as history:
        _install(history, bridge=True, direct=False)
        history.migrate("agents", A2)
    types.filter(app_label="agents", model="temporarily_absent").update(model="agentturn")
    assert_quarantined(marked)
    assert_quarantined(legacy)


@pytest.mark.parametrize("bridge", [False, True], ids=["agents_only", "bridge_without_w2"])
def test_dispatch_expires_removal_refuses_undisposed_turns(execution, tmp_path, bridge):
    actor, _ = execution
    _, session = start_conversation(actor)
    state = _restore_schema(direct=False, bridge=bridge).apps
    turns = state.get_model("agents", "AgentTurn")._base_manager
    if not bridge:
        turns.update(dispatch_expires=timezone.now())
    with project_history(tmp_path) as history:
        _install(history, bridge=bridge, direct=False, disposition=False)
        if bridge:
            history.migrate("workflows", G1)
        with pytest.raises(RuntimeError, match="recorded_unbound" if bridge else "marked_unbound"):
            history.migrate("agents", A2)
        assert not history.applied("agents", A2)
        assert turns.get(session_id=session.pk).status == "pending"
        turns.update(status="canceled")
        history.migrate("agents", A2)


@pytest.mark.parametrize("host", ["4b_bridge", "4b_agents_only", "4a_bridge"])
def test_migration_plan_order(tmp_path, host):
    bridge, direct = host != "4b_agents_only", host == "4a_bridge"
    with project_history(tmp_path) as history:
        _install(history, bridge=bridge, direct=direct)
        executor = MigrationExecutor(connection)
        plan = [name for label, name in executor.loader.graph.forwards_plan(("agents", A2))]
        assert plan.index(M1) < plan.index(M2) < plan.index(M3) < plan.index(A1) < plan.index(A2)
        if bridge:
            assert plan.index(M3) < plan.index(W1) < plan.index(G1) < plan.index(W2) < plan.index(A2)
            assert plan.index(A1) < plan.index(W2)
        else:
            assert not {W1, G1, W2}.intersection(plan)
        pending = {migration.name for migration, _ in executor.migration_plan([("agents", A2)])}
        assert (M1 in pending) == direct
