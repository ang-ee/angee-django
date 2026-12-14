"""Durable authority to start a conversation, including cleanup and claim races."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from django.db.migrations.state import ProjectState
from django.utils import timezone
from rebac import system_context

from angee.agents import models as agents
from angee.agents.sessions import run_next_turn
from angee.agents.testing import drivers
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.base.testing.locks import submit, wait_for_lock
from angee.base.transactions import is_lock_timeout
from angee.jobs.testing import capture_tasks as capture_tasks  # noqa: F401 - committed deliveries
from angee.workflows.managers import CancellationBusy
from angee.workflows.runner import runner as workflow_runner
from angee.workflows.steps import AttemptRecord, Step
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows.testing.scheduling import FakeScheduler
from angee.workflows.testing.steps import Echo, Retry
from angee.workflows_agents import steps
from angee.workflows_agents.tests.test_agent_call import make_agent
from angee.workflows_agents.tests.test_workflow_agent_steps import (
    AgentSession,
    AgentTurn,
    StepRun,
    StepWatch,
    WorkflowRun,
    _wake,
    ready_at_deadline,
    release_ordering_wait,
    start_conversation,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("capture_tasks")]
postgres = pytest.mark.skipif(connection.vendor != "postgresql", reason="requires PostgreSQL row locks")
NOT_STARTED = "The agent turn did not start before its deadline, so it was canceled."
REVOKED = "The workflow run ended before the agent turn started, so it was canceled."
UNVERIFIED = (
    "The agent turn was queued before an upgrade and could not be verified, so it was canceled. Retry to send it again."
)


def conversation(agent, session_key=None):
    inputs = {"data": {"from": "input"}}
    if session_key:
        inputs["session"] = {"from": "input", "path": [session_key]}
    return {
        "step": "start_conversation",
        "input": inputs,
        "config": {"agent": agent.sqid, "prompt_template": "Write {input}"},
    }


def siblings(**nodes):
    return {"nodes": {"entry": {"step": Echo.key, "next": {"done": list(nodes)}}, **nodes}}


def sent_turns(sent):
    return [envelope["kwargs"]["turn_id"] for name, envelope in sent if name == "agents.run_session"]


def failed_release():
    return patch.object(agents.AgentSessionManager, "release", side_effect=RuntimeError("cleanup unavailable"))


def test_start_conversation_binds_its_turn_to_the_run(execution):
    actor, _ = execution
    run, session = start_conversation(actor)
    turn = AgentTurn.system_queryset().get(session=session)
    state = StepRun.system_queryset().get(run=run).state
    assert turn.admission_content_type == ContentType.objects.get_for_model(WorkflowRun)
    assert turn.admission_object_id == run.pk and turn.admission_generation == run.generation == 0
    assert turn.admission_deadline == datetime.fromisoformat(state["deadline"]).replace(microsecond=0)
    assert turn.governor_admits(lock=False)


def test_canceled_run_with_failed_cleanup_cannot_start_its_turn(execution, runner, caplog):
    actor, _ = execution
    run, session = start_conversation(actor)
    with failed_release():
        assert WorkflowRun.objects.cancel(run, actor=actor).canceled
    run.refresh_from_db()
    turn = AgentTurn.system_queryset().get(session=session)
    assert (run.status, run.generation, turn.status) == ("canceled", 1, "pending")
    assert "cleanup unavailable" in caplog.text
    run_next_turn(session.pk, turn.pk)
    turn.refresh_from_db()
    assert (turn.status, turn.admission_refusal) == ("canceled", "revoked")
    assert not runner.prompts and not turn.attempt


def test_reopened_run_never_starts_a_turn_posted_before_it_ended(execution, register_step, runner):
    actor, _ = execution
    register_step(Echo)
    register_step(Retry)
    agent = make_agent(actor)
    workflow = load_workflow(
        siblings(
            ask=conversation(agent), flaky={"step": Retry.key, "input": {"value": {"from": "input", "path": ["value"]}}}
        ),
        actor=actor,
    )
    with failed_release():
        run = run_until(start_run(workflow, actor=actor, input={"value": 2}))
        assert workflow_runner.wake() == 1
        run_until(run)
    flaky = StepRun.system_queryset().get(run=run, node_key="flaky")
    turn = AgentTurn.system_queryset().get()
    assert (flaky.attempt, flaky.status, run.status, turn.status) == (2, "failed", "failed", "pending")
    StepRun.objects.retry_step(flaky, actor=actor)
    run_until(run)
    flaky.refresh_from_db()
    assert (flaky.status, run.status, run.generation) == ("succeeded", "waiting", 1)
    run_next_turn(turn.session_id)
    turn.refresh_from_db()
    assert turn.status == "canceled" and turn.admission_refusal == "revoked" and not runner.prompts
    ask = _wake(run)
    assert (ask.status, ask.failure_reason) == ("failed", REVOKED)
    StepRun.objects.retry_step(ask, actor=actor)
    run_until(run)
    fresh = AgentTurn.system_queryset().get(status="pending")
    assert fresh.pk != turn.pk and fresh.admission_generation == run.generation == 2
    assert drivers.claim(fresh.session).turn_id == fresh.pk


@pytest.mark.parametrize("deleted", ["records", "run"])
def test_deleted_records_or_run_do_not_restore_admission(execution, runner, deleted):
    actor, _ = execution
    run, session = start_conversation(actor)
    with failed_release():
        if deleted == "run":
            assert WorkflowRun.objects.discard_exact([run.pk], actor=actor) == 1
        else:
            WorkflowRun.objects.cancel(run, actor=actor)
            # Historical rows simulate lost creation evidence without bypassing live retention rules.
            records = ProjectState.from_apps(apps).apps.get_model("workflows", "StepRecord")
            assert records._base_manager.filter(run_id=run.pk).delete()[0] >= 2
    run_next_turn(session.pk)
    turn = AgentTurn.system_queryset().get(session=session)
    assert (turn.status, turn.admission_refusal) == ("canceled", "revoked")
    assert not runner.prompts


def set_deadline(turn, deadline):
    turns = ProjectState.from_apps(apps).apps.get_model("agents", "AgentTurn")._base_manager
    turns.filter(pk=turn.pk).update(admission_deadline=deadline.replace(microsecond=0))


@pytest.mark.parametrize("case", ["deadline_early", "deadline_late", "stop_late", "unverified"])
def test_cancellation_is_reported_by_cause_at_either_timing(execution, case):
    actor, _ = execution
    run, session = start_conversation(actor)
    turn = AgentTurn.system_queryset().get(session=session)
    if case == "stop_late":
        session.cancel_turn(turn, actor=actor)
        expected = "The agent turn was canceled."
    elif case == "unverified":
        with system_context(reason="agents.session.claim"):
            turn.mark_canceled(refusal="unverified")
        expected = UNVERIFIED
    else:
        set_deadline(turn, timezone.now() - timedelta(seconds=1))
        assert session.claim_turn() is None
        expected = NOT_STARTED
    turn.refresh_from_db()
    if case == "stop_late":
        assert turn.admission_refusal == ""
    step = _wake(run, overdue=case.endswith("_late"))
    assert (step.status, step.failure_reason) == ("failed", expected)


def test_pending_turn_at_the_step_deadline_is_canceled_without_redispatch(execution, capture_tasks):
    actor, _ = execution
    run, session = start_conversation(actor, continued=True)
    step = _wake(run, overdue=True)
    turn = AgentTurn.system_queryset().get(session=session)
    assert (step.status, step.failure_reason, turn.status) == ("failed", NOT_STARTED, "canceled")
    assert sent_turns(capture_tasks) == [turn.pk]


def test_checkpoint_with_legacy_redispatches_loads():
    state = steps.ConversationState(session="one", turn="two", redispatches=2, deadline=timezone.now())
    assert "redispatches" not in state.model_dump(mode="json")
    assert "redispatches" not in steps.ConversationState.model_json_schema()["properties"]


def test_settlement_and_cleanup_release_once_per_scope(execution, capture_tasks):
    actor, _ = execution
    run, session = start_conversation(actor)
    turn = AgentTurn.system_queryset().get(session=session)
    successor = session.post("Never sent", actor=actor)
    capture_tasks.clear()
    manager = agents.AgentSessionManager
    with patch.object(manager, "release", autospec=True, side_effect=manager.release) as release:
        assert _wake(run, overdue=True).status == "failed"
    release.assert_called_once()
    assert release.call_args.kwargs == {"close": {session.pk}, "stop": {turn.pk}}
    session.refresh_from_db()
    turn.refresh_from_db()
    successor.refresh_from_db()
    assert session.status == "closed" and turn.status == successor.status == "canceled"
    assert not successor.dispatched_at and not sent_turns(capture_tasks)


@pytest.mark.parametrize("action", ["cancel", "deadline"])
def test_release_precedes_watch_removal(execution, action):
    actor, _ = execution
    if action == "cancel":
        run, _ = start_conversation(actor)
    else:
        run, _, _, step = ready_at_deadline(actor)
    watches = StepWatch.system_queryset().filter(step_run__run=run)
    assert not watches.get().pending
    release = agents.AgentSessionManager.release
    seen = []

    def observe(manager, **kwargs):
        seen.append(watches.exists())
        release(manager, **kwargs)

    with patch.object(agents.AgentSessionManager, "release", observe):
        if action == "cancel":
            assert WorkflowRun.objects.cancel(run, actor=actor).canceled
        else:
            assert workflow_runner.execute(step.pk)
            step.refresh_from_db()
            assert step.status == "failed" and "exceeded its deadline" in step.failure_reason
    assert seen == [True] and not watches.exists()


def test_rolled_back_cancel_keeps_the_record_watch(execution):
    actor, _ = execution
    run, session = start_conversation(actor)
    with WorkflowRun.objects.lock_run(run.pk), transaction.atomic():
        assert WorkflowRun.objects.cancel(run, actor=actor).canceled
        transaction.set_rollback(True)
    claim = drivers.claim(session)
    assert StepWatch.system_queryset().get(step_run__run=run, object_id=claim.turn_id).pending


def test_rolled_back_terminal_write_releases_nothing(execution):
    actor, _ = execution
    run, session = start_conversation(actor)
    with patch.object(FakeScheduler, "wake_run", side_effect=RuntimeError("after registration")) as wake:
        with WorkflowRun.objects.lock_run(run.pk) as locked:
            locked.fail_advance(None, None, AttemptRecord.failure("failed"))
        wake.assert_called_once()
    run.refresh_from_db()
    session.refresh_from_db()
    assert run.generation == 0 and run.status == "waiting" and session.status == "idle"
    assert drivers.claim(session)


@postgres
def test_claim_waits_for_the_terminal_transaction_and_is_refused(execution, runner):
    actor, _ = execution
    run, session = start_conversation(actor)
    with ThreadPoolExecutor(max_workers=1) as pool, failed_release():
        with WorkflowRun.objects.lock_run(run.pk):
            WorkflowRun.objects.cancel(run, actor=actor)
            future, pid = submit(pool, lambda: run_next_turn(session.pk))
            wait_for_lock(pid, future)
        future.result(timeout=5)
    turn = AgentTurn.system_queryset().get(session=session)
    assert (turn.status, turn.admission_refusal) == ("canceled", "revoked")
    assert not runner.prompts


@postgres
def test_terminal_transaction_after_a_claim_stops_the_started_turn(execution):
    actor, _ = execution
    run, session = start_conversation(actor)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with drivers.hold(AgentSession, session.pk):
            claim, pid = submit(pool, session.claim_turn)
            wait_for_lock(pid, claim)
            cancel, pid = submit(pool, lambda: WorkflowRun.objects.cancel(run, actor=actor))
            wait_for_lock(pid, cancel)
        started = claim.result(timeout=5).turn
        assert started.status == "running" and cancel.result(timeout=5).canceled
    started.refresh_from_db()
    assert started.status == "stopping"


@postgres
def test_deadline_passing_during_the_session_wait_is_refused(execution):
    actor, _ = execution
    _, session = start_conversation(actor)
    turn = AgentTurn.system_queryset().get(session=session)
    set_deadline(turn, timezone.now() + timedelta(seconds=2))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with drivers.hold(AgentSession, session.pk):
            future, pid = submit(pool, session.claim_turn)
            wait_for_lock(pid, future)
            time.sleep(3)
        assert future.result(timeout=5) is None
    turn.refresh_from_db()
    assert (turn.status, turn.admission_refusal) == ("canceled", "deadline")


@postgres
def test_busy_run_defers_the_claim_to_repair(execution, capture_tasks, monkeypatch):
    actor, _ = execution
    run, session = start_conversation(actor)
    turn = AgentTurn.system_queryset().get(session=session)
    monkeypatch.setattr(agents, "TURN_ADMISSION_LOCK_TIMEOUT", timedelta(milliseconds=200))
    with drivers.hold(WorkflowRun, run.pk):
        assert session.claim_turn() is None
    turn.refresh_from_db()
    assert turn.status == "pending" and turn.dispatched_at
    drivers.age_dispatch(turn)
    assert drivers.sweep()["sent"] == 1 and sent_turns(capture_tasks) == [turn.pk, turn.pk]
    assert drivers.claim(session).turn_id == turn.pk


def crossed_trees(actor, register_step):
    agent = make_agent(actor)
    first, second = [AgentSession.objects.start(agent, user=actor, actor=actor, context={}) for _ in range(2)]
    child = load_workflow({"nodes": {"ask": conversation(agent, "child")}}, key="child", actor=actor)

    class Spawn(Step[None, None, None]):
        key = "spawn_child"

        def run(self, ctx):
            ctx.start_run(child, input=ctx.run.input)
            return ctx.done({})

    register_step(Echo)
    register_step(Spawn)
    parent = load_workflow(
        siblings(ask=conversation(agent, "parent"), spawn={"step": Spawn.key}),
        key="parent",
        actor=actor,
    )
    trees = []
    for a, b in ((second, first), (first, second)):
        root = run_until(start_run(parent, actor=actor, input={"parent": a.sqid, "child": b.sqid}))
        owned = run_until(WorkflowRun.system_queryset().get(parent_step__run=root))
        assert root.status == owned.status == "waiting"
        trees.append((root, owned))
    return first, second, trees


def race_releases(first, left, right):
    """Put both releases at their first lock together and require both to commit."""
    barrier = Barrier(2)
    release = agents.AgentSessionManager.release

    def synchronized(manager, **kwargs):
        barrier.wait(timeout=10)
        return release(manager, **kwargs)

    with (
        release_ordering_wait(),
        patch.object(agents.AgentSessionManager, "release", synchronized),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        with drivers.hold(AgentSession, first.pk):
            contenders = [submit(pool, action) for action in (left, right)]
            for future, pid in contenders:
                wait_for_lock(pid, future)
        return [future.result(timeout=10) for future, _ in contenders]


def check_crossed_trees(execution, register_step, capture_tasks, discard):
    actor, _ = execution
    first, second, trees = crossed_trees(actor, register_step)
    capture_tasks.clear()

    def finish(tree):
        if discard:
            return WorkflowRun.objects.discard_exact([run.pk for run in tree], actor=actor)
        return WorkflowRun.objects.cancel(tree[0], actor=actor).children

    assert race_releases(first, lambda: finish(trees[0]), lambda: finish(trees[1])) == [2 if discard else 1] * 2
    remaining = WorkflowRun.system_queryset().filter(pk__in=[run.pk for tree in trees for run in tree])
    assert list(remaining.values_list("status", flat=True)) == ([] if discard else ["canceled"] * 4)
    assert list(AgentTurn.system_queryset().values_list("status", flat=True)) == ["canceled"] * 4
    deliveries = [envelope["kwargs"]["session_id"] for name, envelope in capture_tasks if name == "agents.run_session"]
    assert len(deliveries) == len(set(deliveries)) and set(deliveries) <= {first.pk, second.pk}


def test_crossed_trees_release_surviving_sessions_once(execution, register_step):
    actor, _ = execution
    _, _, (left, right) = crossed_trees(actor, register_step)
    with patch.object(
        agents.AgentSessionManager, "release", autospec=True, side_effect=agents.AgentSessionManager.release
    ) as release:
        assert WorkflowRun.objects.cancel(left[0], actor=actor).children == 1
        assert WorkflowRun.objects.discard_exact([run.pk for run in right], actor=actor) == 2
    assert [len(call.kwargs["stop"]) for call in release.call_args_list] == [2, 2]
    assert not AgentTurn.system_queryset().open().exists()


@postgres
def test_crossed_run_trees_cancel_without_deadlock(execution, register_step, capture_tasks):
    check_crossed_trees(execution, register_step, capture_tasks, discard=False)


@postgres
def test_crossed_discards_without_deadlock(execution, register_step, capture_tasks):
    check_crossed_trees(execution, register_step, capture_tasks, discard=True)


def crossing_runs(actor, register_step):
    register_step(Echo)
    agent = make_agent(actor)
    workflow = load_workflow(
        siblings(a=conversation(agent), ask=conversation(agent)),
        key="deadline",
        actor=actor,
    )
    run = run_until(start_run(workflow, actor=actor))
    first, second = AgentSession.system_queryset().order_by("pk")
    assert StepRun.system_queryset().get(run=run, node_key="ask").state["session"] == second.sqid
    other = load_workflow(
        siblings(first=conversation(agent, "first"), second=conversation(agent, "second")),
        key="other",
        actor=actor,
    )
    peer = run_until(start_run(other, actor=actor, input={"first": first.sqid, "second": second.sqid}))
    assert run.status == peer.status == "waiting"
    return first, second, run, peer


def test_deadline_release_closes_owned_sessions_with_continued_work(execution, register_step):
    actor, _ = execution
    first, second, run, peer = crossing_runs(actor, register_step)
    assert _wake(run, overdue=True).status == "failed"
    assert WorkflowRun.objects.cancel(peer, actor=actor).canceled
    assert not AgentTurn.system_queryset().open().exists()
    assert AgentSession.system_queryset().filter(pk__in=[first.pk, second.pk], status="closed").count() == 2


@postgres
def test_deadline_settlement_crossing_cleanup_without_deadlock(execution, register_step):
    actor, _ = execution
    first, second, run, peer = crossing_runs(actor, register_step)
    assert race_releases(
        first,
        lambda: _wake(run, overdue=True).status,
        lambda: WorkflowRun.objects.cancel(peer, actor=actor).canceled,
    ) == ["failed", True]
    for session in (first, second):
        session.refresh_from_db()
        assert session.status == "closed"
    assert not AgentTurn.system_queryset().open().exists()


@postgres
def test_body_held_session_inversion_is_busy_not_deadlock(execution, register_step):
    actor, _ = execution
    first, second, run, peer = crossing_runs(actor, register_step)
    start = Event()

    def cancel_peer():
        assert start.wait(5)
        WorkflowRun.objects.cancel(peer, actor=actor)

    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel, pid = submit(pool, cancel_peer)
        with WorkflowRun.objects.lock_run(run.pk) as locked:
            # A successful body retains S2 through commit. The peer takes S1 and waits for S2.
            second.lock_subject()
            start.set()
            wait_for_lock(pid, cancel)
            with system_context(reason="workflows.advance"):
                locked.fail_advance(None, None, AttemptRecord.failure("failed after body"))
        with pytest.raises(CancellationBusy) as exc:
            cancel.result(timeout=5)
        assert is_lock_timeout(exc.value.__cause__)
    first.refresh_from_db()
    assert first.status == "closed"
    assert WorkflowRun.objects.cancel(peer, actor=actor).canceled
    assert not AgentTurn.system_queryset().open().exists()
