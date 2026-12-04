"""The ``agent_call`` step: one request to the agent's own model, else the configured fallback."""

from __future__ import annotations

import json
from time import monotonic
from typing import Any

import pytest
from django.apps import apps
from django.utils import timezone
from pydantic import BaseModel, ConfigDict
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.profiles import ModelProfile
from rebac import RelationshipTuple, current_actor, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.agents.models import AgentLifecycle, RuntimeStatus
from angee.agents.runtimes import CallOutcome
from angee.agents.testing.providers import make_provider
from angee.agents_runtime_pydantic.runner import PydanticAICallRunner
from angee.workflows.context import StepContext
from angee.workflows.definition import DefinitionInvalid
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows_agents.steps import SETTLEMENT_ALLOWANCE

pytestmark = pytest.mark.django_db(transaction=True)

Agent = apps.get_model("agents", "Agent")
InferenceModel = apps.get_model("agents", "InferenceModel")
StepRun = apps.get_model("workflows", "StepRun")

DECISION = {
    "type": "object",
    "properties": {
        "bill_in_text": {"type": "boolean"},
        "needs_review": {"type": "boolean"},
        "purpose": {"type": ["string", "null"]},
    },
    "required": ["bill_in_text", "needs_review"],
    "additionalProperties": False,
}
FALLBACK = {"bill_in_text": True, "needs_review": False}
ASSESS = ("output", "bill_in_text")
ANSWER ={"bill_in_text": False, "needs_review": True, "purpose": "Invented hosting for November."}
LOCAL_PROFILE = ModelProfile(
    supports_thinking=True, supports_json_schema_output=True,
    default_structured_output_mode="native", native_output_requires_schema_in_instructions=True,
)
"""The profile shape Angee's Ollama binding gives a local model: native structured output, switchable thinking."""


class AdmitInput(BaseModel):
    """The two flags a later node binds from the decision, declared as their consumer declares them."""

    model_config = ConfigDict(extra="forbid")
    assess_body: bool
    followup: bool


class Admit(Step[AdmitInput, AdmitInput, None]):
    """Echo the flags bound from the agent node's output."""

    key = "test_agent_call_admit"

    def run(self, ctx: Any) -> Any:
        return ctx.done(ctx.input)


class Model:
    """The agent's bound model: answers each request with the next scripted text and records it."""

    def __init__(self) -> None:
        self.script: list[str] = []
        self.requests: list[tuple[list[ModelMessage], AgentInfo, Any]] = []

    def respond(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.requests.append((messages, info, current_actor()))
        return ModelResponse(parts=[TextPart(self.script.pop(0))])


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch, register_step: Any) -> Model:
    register_step(Admit)
    scripted = Model()
    bound = FunctionModel(scripted.respond, profile=LOCAL_PROFILE)
    monkeypatch.setattr(InferenceModel, "bind", lambda _model, *, credential=None: bound)
    return scripted


def make_agent(
    owner: Any, *, runtime: str = "pydantic", with_model: bool = True, status: Any = RuntimeStatus.RUNNING,
) -> Any:
    provider = make_provider("agent-call-local", backend_class="ollama", name="Invented local", credential=None)
    with system_context(reason="tests.agent_call.agent"):
        inference = (
            InferenceModel.objects.create(provider=provider, name="invented-local", model_use="chat")
            if with_model else None
        )
        return Agent.objects.create(
            owner=owner, name="Mail reader", instructions="Read the email and decide.", model=inference,
            runtime_class=runtime, lifecycle=AgentLifecycle.READY, runtime_status=status,
        )


def document(
    agent: Any, *, output: Any = DECISION, fallback: Any = FALLBACK, assess: tuple[str, ...] = ASSESS,
) -> Any:
    return {
        "nodes": {
            "agent": {
                "step": "agent_call",
                "config": {
                    "agent": str(agent.sqid),
                    "prompt_template": "Mail {subject[sqid]}: {input[text]}",
                    "output": output,
                    "fallback": fallback,
                },
                "input": {"data": {"from": "input"}},
                "next": {"done": "admit", "no_answer": "admit"},
            },
            "admit": {
                "step": Admit.key,
                "input": {
                    "assess_body": {"from": "agent", "path": list(assess)},
                    "followup": {"from": "agent", "path": ["output", "needs_review"]},
                },
            },
        },
        "results": [{"from": "admit"}],
    }


def run_mail(agent: Any, actor: Any, *, output: Any = DECISION) -> tuple[Any, dict[str, Any]]:
    workflow = load_workflow(
        document(agent, output=output), key="agent-call", actor=actor, subject_model="agents.Agent",
    )
    run = run_until(start_run(workflow, actor=actor, subject=agent, input={"text": "Invented invoice text."}))
    rows = {row.node_key: row for row in StepRun.system_queryset().filter(run=run)}
    return run, rows


@pytest.mark.parametrize("runtime", ["pydantic", "pydantic_restricted"])
def test_done_carries_the_answer_from_one_request_as_the_agent(
    execution: Any, model: Model, settings: Any, runtime: str,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor, runtime=runtime)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [agent.model.deployment_identity()]}
    model.script.append(json.dumps(ANSWER))

    run, rows = run_mail(agent, actor)

    assert rows["agent"].outcome == "done"
    assert rows["agent"].output == {"output": ANSWER}
    assert rows["admit"].input == {"assess_body": False, "followup": True}
    assert run.status == RunStatus.SUCCEEDED
    [(messages, info, acting)] = model.requests
    assert acting == agent.principal_subject()
    [prompt] = [
        part.content for message in messages if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, UserPromptPart)
    ]
    assert prompt == f"Mail {agent.sqid}: Invented invoice text."
    assert info.instructions is not None and info.instructions.startswith("Read the email and decide.")
    assert info.model_request_parameters.output_mode == "native"
    assert info.model_request_parameters.function_tools == []
    restricted = runtime == "pydantic_restricted"
    assert info.model_request_parameters.thinking is (False if restricted else None)
    assert (info.model_settings or {}).get("max_tokens") == (2_048 if restricted else None)


def test_a_schema_with_local_definitions_is_relocated_under_output(execution: Any, model: Model) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    flag = {"$ref": "#/$defs/flag"}
    output = {
        **DECISION, "$defs": {"flag": {"type": "boolean"}},
        "properties": {**DECISION["properties"], "bill_in_text": flag, "needs_review": flag},
    }
    model.script.append(json.dumps(ANSWER))

    run, rows = run_mail(agent, actor, output=output)

    assert rows["agent"].outcome == "done"
    assert rows["admit"].input == {"assess_body": False, "followup": True}
    assert run.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize(("reply", "reason"), [
    (json.dumps({"bill_in_text": "maybe", "needs_review": False}), "does not match the output schema"),
    ("I think this is an invoice.", "did not return a usable response"),
], ids=["breaks-the-schema", "not-json"])
def test_an_unusable_answer_settles_the_fallback_after_one_request(
    execution: Any, model: Model, reply: str, reason: str,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    model.script.append(reply)

    run, rows = run_mail(agent, actor)

    assert len(model.requests) == 1
    assert rows["agent"].status == StepRunStatus.SUCCEEDED
    assert rows["agent"].outcome == "no_answer"
    assert rows["agent"].output == {"output": FALLBACK}
    [note] = rows["agent"].notes
    assert note["tone"] == "warning" and reason in note["message"]
    assert rows["admit"].input == {"assess_body": True, "followup": False}
    assert run.status == RunStatus.SUCCEEDED


def test_a_call_that_runs_out_of_time_keeps_its_claim_and_settles_the_fallback(
    execution: Any, model: Model, monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    seen: dict[str, Any] = {}

    def out_of_time(_runner: Any, _agent: Any, _prompt: str, *, output_schema: Any, deadline: float) -> CallOutcome:
        step = StepRun.system_queryset().get(node_key="agent")
        seen["allowed"] = deadline - monotonic()
        seen["claim"] = (step.deadline_at - timezone.now()).total_seconds()
        # The request ends when its limit does; by then most of the claim is used.
        StepRun.system_queryset().filter(pk=step.pk).update(deadline_at=timezone.now() + SETTLEMENT_ALLOWANCE)
        return CallOutcome(error="The agent call exceeded its time limit.")

    monkeypatch.setattr(PydanticAICallRunner, "run_call", out_of_time)
    renewals: list[bool] = []
    heartbeat = StepContext.heartbeat

    def counted(ctx: Any) -> None:
        renewals.append("allowed" in seen)
        heartbeat(ctx)

    monkeypatch.setattr(StepContext, "heartbeat", counted)

    run, rows = run_mail(agent, actor)

    assert seen["claim"] - seen["allowed"] >= SETTLEMENT_ALLOWANCE.total_seconds() - 1
    assert renewals == [False, True], "the claim is renewed before the request and again after it"
    assert rows["agent"].status == StepRunStatus.SUCCEEDED
    assert rows["agent"].outcome == "no_answer"
    assert rows["agent"].output == {"output": FALLBACK}
    [note] = rows["agent"].notes
    assert "exceeded its time limit" in note["message"]
    assert run.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize(("unusable", "reason"), [
    ("no_model", "Select an inference model"),
    ("not_running", "not running"),
    ("not_approved", "not approved"),
])
def test_an_agent_without_a_usable_model_settles_the_fallback_without_a_request(
    execution: Any, model: Model, settings: Any, unusable: str, reason: str,
) -> None:
    actor, _sent = execution
    if unusable == "no_model":
        agent = make_agent(actor, with_model=False)
    elif unusable == "not_running":
        agent = make_agent(actor, status=RuntimeStatus.STOPPED)
    else:
        agent = make_agent(actor, runtime="pydantic_restricted")
        settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": []}

    run, rows = run_mail(agent, actor)

    assert model.requests == []
    assert rows["agent"].outcome == "no_answer"
    assert rows["agent"].output == {"output": FALLBACK}
    assert reason in rows["agent"].notes[-1]["message"]
    assert run.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize("declared", [True, False], ids=["workflow-caller", "no-grant"])
def test_a_declared_workflow_caller_lets_the_workflow_principal_call_the_agent(
    execution: Any, model: Model, declared: bool,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    workflow = load_workflow(document(agent), key="agent-call", actor=actor, subject_model="agents.Agent")
    principal = workflow.user
    with system_context(reason="tests.agent_call.principal_subject"):
        mail = Agent.objects.create(owner=actor, name="Invented mail record")
        mail.system_grant_record_access("reader", principal)
    if declared:
        # The tuple a grants resource row writes: resource the agent, subject the workflow row.
        write_relationships([RelationshipTuple(
            resource=to_object_ref(agent), relation="workflow_caller", subject=to_subject_ref(workflow),
        )])
    model.script.append(json.dumps(ANSWER))

    run = run_until(start_run(workflow, actor=principal, subject=mail, input={"text": "Invented invoice text."}))
    rows = {row.node_key: row for row in StepRun.system_queryset().filter(run=run)}

    if declared:
        assert rows["agent"].outcome == "done"
        assert len(model.requests) == 1
        assert run.status == RunStatus.SUCCEEDED
    else:
        assert rows["agent"].status == StepRunStatus.FAILED
        assert model.requests == []
        assert run.status == RunStatus.FAILED


def test_a_runtime_without_a_one_shot_call_fails_the_step(execution: Any, model: Model) -> None:
    actor, _sent = execution
    agent = make_agent(actor, runtime="none")

    run, rows = run_mail(agent, actor)

    assert model.requests == []
    assert rows["agent"].status == StepRunStatus.FAILED
    assert "admit" not in rows
    assert run.status == RunStatus.FAILED


@pytest.mark.parametrize(("change", "node", "code"), [
    ({"fallback": {"bill_in_text": "yes", "needs_review": False}}, "agent", "config"),
    ({"fallback": {"needs_review": False}}, "agent", "config"),
    ({"assess": ("output", "bill_in_body")}, "admit", "binding"),
], ids=["fallback-wrong-type", "fallback-missing-field", "undeclared-field"])
def test_publication_refuses_a_bad_fallback_and_an_undeclared_binding(
    execution: Any, model: Model, change: dict[str, Any], node: str, code: str,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)

    with pytest.raises(DefinitionInvalid) as refused:
        load_workflow(document(agent, **change), key="agent-call", actor=actor, subject_model="agents.Agent")

    assert {(issue.node, issue.code) for issue in refused.value.issues} == {(node, code)}
