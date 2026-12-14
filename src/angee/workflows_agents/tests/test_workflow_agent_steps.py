"""Conversation labels, turn outcomes and transactional cleanup."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from django.apps import apps
from django.db import OperationalError, connection, transaction
from psycopg.errors import LockNotAvailable
from rebac import to_subject_ref

from angee.agents.models import AgentSessionQuerySet
from angee.agents.runners import TurnOutcome
from angee.agents.testing import drivers
from angee.base.testing.locks import submit, wait_for_lock
from angee.workflows.managers import CancellationBusy
from angee.workflows.runner import runner
from angee.workflows.testing.drivers import load_workflow, run_until
from angee.workflows_agents.tests.test_agent_call import make_agent

AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
StepRun = apps.get_model("workflows", "StepRun")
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
            if held == "session":
                patch.setattr(AgentSessionQuerySet, "close_as_system", busy)
            else:
                patch.setattr(AgentSession, "cancel_turn", busy)
            cancel()
    run.refresh_from_db()
    session.refresh_from_db()
    turn.refresh_from_db()
    assert run.status == original and run.finished_at is None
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
