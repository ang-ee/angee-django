"""Mapped conversation row-label contract."""

from typing import Any

import pytest
from django.apps import apps

from angee.agents.runners import TurnOutcome
from angee.workflows.runner import runner
from angee.workflows.testing.drivers import load_workflow, run_until
from angee.workflows_agents.tests.test_agent_call import make_agent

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


ANSWER_SCHEMA = {"type": "object", "properties": {"markdown": {"type": "string"}}, "required": ["markdown"],
                 "additionalProperties": False}


@pytest.mark.parametrize(("answer", "status"), [({"markdown": "# Page"}, "succeeded"), (None, "failed")])
def test_a_conversation_with_an_output_schema_carries_the_answer_object(
    execution: Any, answer: dict[str, Any] | None, status: str,
) -> None:
    """The turn is posted with the schema; the step result carries ``output``, and a turn without one fails."""

    actor, _deliveries = execution
    agent = make_agent(actor)
    workflow = load_workflow(
        {
            "nodes": {"ask": {"step": "start_conversation", "input": {"data": {"from": "input"}},
                              "config": {"agent": agent.sqid, "prompt_template": "Write {input}",
                                         "output": ANSWER_SCHEMA}}},
            "results": [{"from": "ask"}],
        },
        key=f"structured-conversation-{status}",
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, input={"topic": "retries"})
    run_until(run)
    AgentSession = apps.get_model("agents", "AgentSession")
    session = AgentSession.system_queryset().get(turns__isnull=False)
    claim = session.claim_turn()
    assert claim is not None and claim.turn.output_schema == ANSWER_SCHEMA
    text = "" if answer is None else "{}"
    session.settle_turn(claim, TurnOutcome(kind="completed", text=text or "Plain text", output=answer))
    runner.wake_records()
    run = run_until(run)
    step = StepRun.system_queryset().get(run=run, node_key="ask")

    assert (run.status, step.status) == (status, "succeeded" if answer else "failed")
    if answer is not None:
        assert step.output["output"] == answer
    # Whatever the outcome, the finished run closed the conversation it started.
    session.refresh_from_db()
    assert session.status == "closed"
