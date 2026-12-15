"""Conversation labels, turn outcomes and transactional cleanup."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from psycopg.errors import LockNotAvailable
from rebac import actor_context, system_context, to_subject_ref

from angee.agents.models import AdmissionBinding, AgentSessionManager, SettleResult
from angee.agents.protocol import TURN_EFFECT_UNKNOWN_NOTE
from angee.agents.runners import TurnOutcome
from angee.agents.testing import drivers
from angee.base import transactions
from angee.base.testing.locks import submit, wait_for_lock
from angee.iam.testing import create_user
from angee.jobs.enqueue import celery_app
from angee.jobs.testing import capture_task_sends
from angee.workflows.managers import CancellationBusy
from angee.workflows.runner import runner
from angee.workflows.testing.drivers import load_workflow, run_until, step_notes
from angee.workflows.testing.steps import Echo, document
from angee.workflows_agents import apps as bridge
from angee.workflows_agents.steps import GroundingPolicy
from angee.workflows_agents.tests.test_agent_call import make_agent

AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
StepRun = apps.get_model("workflows", "StepRun")
StepWatch = apps.get_model("workflows", "StepWatch")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = pytest.mark.django_db(transaction=True)


def test_mapped_conversation_label_is_bound_on_claim_but_not_while_queued(execution: Any) -> None:
    """The authored label names a claimed row; an unclaimed explicit body still has no input."""

    actor, _deliveries = execution
    agent = make_agent(actor)
    workflow = load_workflow(
        {
            "nodes": {
                "write": {
                    "step": "map",
                    "body": {
                        "step": "start_conversation",
                        "input": {
                            "data": {"from": "item"},
                            "label": {"from": "item", "path": ["title"]},
                        },
                        "config": {"agent": agent.sqid, "prompt_template": "Write {input[title]}"},
                    },
                }
            },
            "results": [{"from": "write"}],
        },
        key="mapped-conversation-label",
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, input={"items": [{"title": "Retries"}]})
    run_until(run, node="write.body")
    body = StepRun.system_queryset().get(run=run, node_key="write.body")

    assert body.input == {}
    assert body.label == "Start conversation 1"
    assert runner.execute(body.pk)
    body.refresh_from_db()
    assert body.input == {"data": {"title": "Retries"}, "label": "Retries"}
    assert body.label == "Retries"


ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"markdown": {"type": "string"}},
    "required": ["markdown"],
    "additionalProperties": False,
}


def start_conversation(actor: Any, *, continued: bool = False) -> tuple[Any, Any]:
    """Wait on a real pending turn, optionally in a session the run does not own."""
    agent = make_agent(actor)
    inputs: dict[str, Any] = {"data": {"from": "input"}}
    data = {"topic": "retries"}
    if continued:
        session = AgentSession.objects.start(agent, user=actor, context={}, actor=actor)
        data["session"] = session.sqid
        inputs["session"] = {"from": "input", "path": ["session"]}
    workflow = load_workflow(
        {
            "nodes": {
                "ask": {
                    "step": "start_conversation",
                    "input": inputs,
                    "config": {"agent": agent.sqid, "prompt_template": "Write {input}", "output": ANSWER_SCHEMA},
                }
            },
            "results": [{"from": "ask"}],
        },
        key="structured-conversation",
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, input=data)
    return run_until(run), AgentSession.system_queryset().get(turns__isnull=False)


@pytest.mark.skipif(connection.vendor != "postgresql", reason="requires row locks")
@pytest.mark.parametrize("expired", [False, True], ids=["admitted", "deadline"])
def test_creator_delete_waits_for_governed_claim(execution: Any, register_step: Any, expired: bool) -> None:
    """A workflow claim can commit either outcome while deletion holds the creator row."""
    actor, _ = execution
    register_step(Echo)
    run = WorkflowRun.objects.start(load_workflow(document("entry"), actor=actor), actor=actor)
    # WorkflowRun protects run_as. Bind a different creator's turn to this real run.
    creator = create_user("governed-turn-creator")
    agent = make_agent(creator)
    deadline = timezone.now() + timedelta(minutes=-1 if expired else 1)
    with actor_context(creator), capture_task_sends():
        session = AgentSession.objects.start(agent, user=creator, context={})
        turn = session.post("Governed", admission=AdmissionBinding(run, run.generation, deadline))
    assert session.user_id == session.created_by_id == turn.created_by_id == creator.pk

    def delete_creator() -> None:
        with actor_context(actor):
            get_user_model().objects.get(pk=creator.pk).delete()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with WorkflowRun.objects.lock_run(run.pk):
            session.lock_subject()
            future, pid = submit(pool, delete_creator)
            wait_for_lock(pid, future)
            claim = session.claim_turn(expected_turn_id=turn.pk)
        future.result(timeout=10)

    assert not get_user_model().system_queryset().filter(pk=creator.pk).exists()
    session.refresh_from_db()
    turn.refresh_from_db()
    assert session.user_id is session.created_by_id is turn.created_by_id is None
    assert turn.bound and turn.admission_object_id == run.pk
    if expired:
        assert claim is None and (turn.status, turn.admission_refusal, turn.attempt) == ("canceled", "deadline", 0)
    else:
        assert claim is not None and claim.owns(turn)
        assert turn.status == session.status == "running" and turn.admission_refusal == ""
        assert turn.started_at < turn.admission_deadline and turn.deadline_at > turn.started_at


@pytest.mark.parametrize("held", ["session", "turn"])
def test_busy_conversation_cleanup_retries_the_whole_cancellation(
    execution: Any,
    monkeypatch: pytest.MonkeyPatch,
    held: str,
) -> None:
    actor, _ = execution
    run, session = start_conversation(actor, continued=held == "turn")
    turn = AgentTurn.system_queryset().get(session=session)
    original = run.status

    def cancel() -> None:
        runner.cancel(run.pk, actor=to_subject_ref(actor))

    if connection.vendor == "postgresql":
        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            (session if held == "session" else turn).lock_subject()
            future, pid = submit(pool, cancel)
            wait_for_lock(pid, future)
            with pytest.raises(CancellationBusy):
                future.result(timeout=2)
    else:

        def busy(*args: Any, **kwargs: Any) -> None:
            raise OperationalError from LockNotAvailable()

        with monkeypatch.context() as patch, pytest.raises(CancellationBusy):
            patch.setattr(AgentSessionManager, "release", busy)
            cancel()
    run.refresh_from_db()
    session.refresh_from_db()
    turn.refresh_from_db()
    assert run.status == original and run.finished_at is None and run.generation == 0
    assert session.status != "closed" and turn.status == "pending"
    cancel()
    run.refresh_from_db()
    session.refresh_from_db()
    turn.refresh_from_db()
    assert run.status == "canceled" and turn.status == "canceled"
    assert (session.status == "closed") == (held == "session")


@pytest.mark.parametrize(("answer", "status"), [({"markdown": "# Page"}, "succeeded"), (None, "failed")])
def test_a_conversation_with_an_output_schema_carries_the_answer_object(
    execution: Any,
    answer: dict[str, Any] | None,
    status: str,
) -> None:
    """The turn is posted with the schema. A turn without an answer fails the step."""
    actor, _ = execution
    run, session = start_conversation(actor)
    claim = drivers.claim(session)
    assert claim.turn.output_schema == ANSWER_SCHEMA
    text = "Plain text" if answer is None else "{}"
    session.settle_turn(claim, TurnOutcome(kind="completed", text=text, output=answer))
    runner.wake_records()
    run = run_until(run)
    step = StepRun.system_queryset().get(run=run, node_key="ask")

    assert (run.status, step.status) == (status, "succeeded" if answer else "failed")
    if answer is not None:
        assert step.output["output"] == answer
    # Whatever the outcome, the finished run closed the conversation it started.
    session.refresh_from_db()
    assert session.status == "closed"


def _wake(run: Any, *, overdue: bool = False, **state: Any) -> Any:
    step = StepRun.system_queryset().get(run=run, node_key="ask")
    if overdue:
        past = timezone.now() - timedelta(seconds=1)
        StepRun.objects.system_context(reason="fixtures.load").filter(pk=step.pk).update(
            state={**step.state, "deadline": past.isoformat(), **state},
            wake_at=past,
        )
        assert runner.wake() == 1
    else:
        assert runner.wake_records() == 1
    run_until(run)
    step.refresh_from_db()
    return step


def ready_at_deadline(actor: Any) -> tuple[Any, Any, Any, Any]:
    """Observe RUNNING, then ready the step with its turn watch still present."""
    run, session = start_conversation(actor)
    claim = drivers.claim(session)
    step = _wake(run)
    assert step.state["running_since"]
    # A normal StepRun.wake consumes the watch before settlement can exercise its cleanup.
    with WorkflowRun.objects.lock_run(run.pk) as locked, system_context(reason="workflows.tick"):
        state = {**step.state, "deadline": step.state["running_since"]}
        assert locked.step_runs.filter(pk=step.pk).to_ready(state=state) == 1
        runner.advance(locked)
    return run, session, claim, step


@contextmanager
def release_ordering_wait() -> Iterator[None]:
    """Give the winning transaction time to commit in tests that require both releases to succeed."""
    wait = timedelta(seconds=5)
    with patch.object(transactions, "RECOVERY_LOCK_TIMEOUT", wait), patch.object(bridge, "RECOVERY_LOCK_TIMEOUT", wait):
        yield


@pytest.mark.skipif(connection.vendor != "postgresql", reason="requires row locks")
def test_deadline_settlement_waits_for_settle_turn_before_removing_watch(execution: Any) -> None:
    actor, _ = execution
    run, session, claim, step = ready_at_deadline(actor)
    watch = StepWatch.system_queryset().get(step_run=step, object_id=claim.turn_id)
    assert not watch.pending
    settled, release = Event(), Event()

    def expire() -> None:
        # Pause after the failed body gave up its locks, before the outer scope releases the session.
        with WorkflowRun.objects.lock_run(run.pk):
            assert runner.execute(step.pk)
            settled.set()
            assert release.wait(10)

    with release_ordering_wait(), ThreadPoolExecutor(max_workers=1) as pool:
        future, pid = submit(pool, expire)
        try:
            assert settled.wait(10)
            with transaction.atomic():
                session.lock_subject()
                release.set()
                wait_for_lock(pid, future)
                answer = TurnOutcome(kind="completed", text="{}", output={"markdown": "Done"})
                assert session.settle_turn(claim, answer) == SettleResult.SETTLED
                watch.refresh_from_db()
                assert watch.pending
        finally:
            release.set()
        future.result(timeout=10)
    for row in (run, step, session, claim.turn):
        row.refresh_from_db()
    assert (run.status, step.status, session.status, claim.turn.status) == ("failed", "failed", "closed", "completed")
    assert "exceeded its deadline" in step.failure_reason
    assert not StepWatch.system_queryset().filter(step_run=step).exists()


def test_start_conversation_waits_for_stop_acknowledgement(execution: Any) -> None:
    actor, _ = execution
    run, session = start_conversation(actor)
    claim = drivers.claim(session)
    session.cancel_turn(claim.turn, actor=actor)
    assert _wake(run).status == "waiting"
    session.settle_turn(claim)
    step = _wake(run)
    assert (step.status, step.failure_reason) == ("failed", "The agent turn was canceled.")


def test_first_observed_stopping_starts_no_execution_budget(execution: Any) -> None:
    actor, _ = execution
    run, session = start_conversation(actor)
    deadline = StepRun.system_queryset().get(run=run, node_key="ask").state["deadline"]
    session.cancel_turn(drivers.claim(session).turn, actor=actor)
    step = _wake(run)
    assert step.state["running_since"] is None and step.state["deadline"] == deadline
    assert step.wake_at == datetime.fromisoformat(step.state["stopping_since"]) + timedelta(seconds=90)


def test_stopping_at_the_deadline_is_not_failed_early(execution: Any) -> None:
    actor, _ = execution
    run, session = start_conversation(actor)
    session.cancel_turn(drivers.claim(session).turn, actor=actor)
    step = _wake(run, overdue=True)
    assert step.status == "waiting" and datetime.fromisoformat(step.state["deadline"]) < timezone.now()
    past = timezone.now() - timedelta(seconds=91)
    step = _wake(run, overdue=True, stopping_since=past.isoformat())
    assert (step.status, step.failure_reason) == ("failed", "The agent turn was canceled.")


def test_retry_while_stopping_queues_a_new_turn(execution: Any) -> None:
    actor, _ = execution
    run, session = start_conversation(actor, continued=True)
    claim = drivers.claim(session)
    _wake(run)
    step = _wake(run, overdue=True)
    assert step.status == "failed"
    with patch.object(celery_app, "send_task") as publish:
        StepRun.objects.retry_step(step, actor=actor)
        run_until(run)
        head = AgentTurn.system_queryset().get(session=session, status="pending")
        assert head.dispatched_at is None
        publish.assert_not_called()
        session.settle_turn(claim)
        publish.assert_called_once()
        assert publish.call_args.kwargs["kwargs"]["turn_id"] == head.pk


@pytest.mark.skipif(connection.vendor != "postgresql", reason="requires row locks")
def test_running_cleanup_under_contention_stops_turns_once(execution: Any) -> None:
    actor, _ = execution
    run, session = start_conversation(actor, continued=True)
    turn = drivers.claim(session).turn
    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        session.lock_subject()
        future, pid = submit(pool, lambda: runner.cancel(run.pk, actor=to_subject_ref(actor)))
        wait_for_lock(pid, future)
        with pytest.raises(CancellationBusy):
            future.result(timeout=2)
    turn.refresh_from_db()
    assert turn.status == "running"
    with patch.object(AgentSessionManager, "release", autospec=True, side_effect=AgentSessionManager.release) as stop:
        runner.cancel(run.pk, actor=to_subject_ref(actor))
    stop.assert_called_once()
    turn.refresh_from_db()
    assert turn.status == "stopping"


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("opening_kind", ["paired", "standalone", "untitled"])
def test_unknown_effects_warning_is_the_first_note(execution, retry, opening_kind):
    actor, _ = execution
    run, session = start_conversation(actor)
    claim = drivers.claim(session)
    calls = [item for n in range(52) for item in drivers.tool_call_updates("inspect", str(n))]
    opening = drivers.tool_call_updates("write", "first")[:2]
    if opening_kind != "paired":
        opening = opening[1:]
    if opening_kind == "untitled":
        del opening[0]["title"]
    drivers.append(claim, *opening, *calls)
    session.settle_turn(claim, TurnOutcome(kind="failed"))
    step = _wake(run)
    assert TURN_EFFECT_UNKNOWN_NOTE in step.failure_reason
    if retry:
        StepRun.objects.retry_step(step, actor=actor)
        run_until(run)
        step.refresh_from_db()
    notes = step_notes(step)
    assert len(notes) == (100 if retry else 50)
    for start in range(0, len(notes), 50):
        assert notes[start]["message"] == TURN_EFFECT_UNKNOWN_NOTE
        assert "result unknown" in notes[start + 1]["message"]
        if opening_kind == "untitled":
            assert notes[start + 1]["data"] == {"tool": None, "status": "unknown"}
            assert "None" not in notes[start + 1]["message"]


def test_untitled_completed_call_cannot_ground_an_answer(execution):
    actor, _ = execution
    _, session = start_conversation(actor)
    claim = drivers.claim(session)
    _, opening, result = drivers.tool_call_updates("write", "legacy")
    del opening["title"]
    drivers.append(claim, opening, result)
    session.settle_turn(claim, TurnOutcome(kind="completed", text="Answer"))
    progress = claim.turn.tool_progress(actor=actor)
    assert progress == ((None, "completed"),)
    assert GroundingPolicy(fetch=("Tool",)).unmet(progress)
