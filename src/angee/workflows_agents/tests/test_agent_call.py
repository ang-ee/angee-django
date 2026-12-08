"""The ``agent_call`` step: one request to the agent's own model, else the configured fallback."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import OperationalError
from django.db.models.functions import Now
from django.utils import timezone
from pydantic import BaseModel, ConfigDict
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.profiles import ModelProfile
from rebac import RelationshipTuple, current_actor, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.agents.backends import InferenceDiagnostic, TransientInferenceError
from angee.agents.models import AgentLifecycle, RuntimeStatus
from angee.agents.testing.providers import make_provider
from angee.agents_integrate_ollama.backend import OllamaInferenceBackend
from angee.iam.testing import create_user
from angee.workflows.context import StepContext
from angee.workflows.definition import DefinitionInvalid
from angee.workflows.execution import executor
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import load_workflow, publish_draft, run_until, start_run, step_notes
from angee.workflows_agents.steps import SETTLEMENT_ALLOWANCE, AgentCall

pytestmark = pytest.mark.django_db(transaction=True)

Agent = apps.get_model("agents", "Agent")
InferenceModel = apps.get_model("agents", "InferenceModel")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")

DECISION = {
    "type": "object",
    "properties": {
        "relevant": {"type": "boolean"},
        "escalate": {"type": "boolean"},
        "summary": {"type": ["string", "null"]},
    },
    "required": ["relevant", "escalate"],
    "additionalProperties": False,
}
FALLBACK = {"relevant": True, "escalate": False}
RELEVANT = ("output", "relevant")
ANSWER = {"relevant": False, "escalate": True, "summary": "Invented summary."}
LOCAL_PROFILE = ModelProfile(
    supports_thinking=True, supports_json_schema_output=True,
    default_structured_output_mode="native", native_output_requires_schema_in_instructions=True,
)
"""The profile shape Angee's Ollama binding gives a local model: native structured output, switchable thinking."""


class WorkerLost(BaseException):
    """Leave the claim unfinished during the request, as a killed worker would."""


class ConsumeInput(BaseModel):
    """The two flags a later node binds from the answer, declared as their consumer declares them."""

    model_config = ConfigDict(extra="forbid")
    relevant: bool
    escalate: bool


class Consume(Step[ConsumeInput, ConsumeInput, None]):
    """Echo the flags bound from the agent node's output."""

    key = "test_agent_call_consume"

    def run(self, ctx: Any) -> Any:
        return ctx.done(ctx.input)


class Model:
    """The agent's bound model: answers each request with the next scripted reply and records it."""

    def __init__(self) -> None:
        self.script: list[str | BaseException] = []
        self.requests: list[tuple[list[ModelMessage], AgentInfo, Any]] = []

    async def respond(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.requests.append((messages, info, current_actor()))
        reply = self.script.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return ModelResponse(parts=[TextPart(reply)])


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch, register_step: Any) -> Model:
    """Bind every request of the test provider's backend to the scripted model."""
    register_step(Consume)
    scripted = Model()
    bound = FunctionModel(scripted.respond, profile=LOCAL_PROFILE)
    monkeypatch.setattr(OllamaInferenceBackend, "model", lambda _backend, _handle, *, credential=None: bound)
    return scripted


def make_agent(
    owner: Any, *, runtime: str = "pydantic", with_model: bool = True, status: Any = RuntimeStatus.RUNNING,
) -> Any:
    # A closed local port: a request the scripted model does not take fails instead of reaching a server.
    provider = make_provider(
        "agent-call-local", backend_class="ollama", name="Invented local", credential=None,
        base_url="http://127.0.0.1:9/v1",
    )
    with system_context(reason='fixtures.load'):
        inference = (
            InferenceModel.objects.create(provider=provider, name="invented-local", model_use="chat")
            if with_model else None
        )
        return Agent.objects.create(
            owner=owner, name="Reader", instructions="Read the text and decide.", model=inference,
            runtime_class=runtime, lifecycle=AgentLifecycle.READY, runtime_status=status,
        )


def document(
    agent: Any, *, output: Any = DECISION, fallback: Any = FALLBACK, relevant: tuple[str, ...] = RELEVANT,
) -> Any:
    return {
        "nodes": {
            "agent": {
                "step": "agent_call",
                "config": {
                    "agent": str(agent.sqid),
                    "prompt_template": "Record {subject[sqid]}: {input[text]}",
                    "output": output,
                    "fallback": fallback,
                },
                "input": {"data": {"from": "input"}},
                "next": {"done": "consume", "no_answer": "consume"},
            },
            "consume": {
                "step": Consume.key,
                "input": {
                    "relevant": {"from": "agent", "path": list(relevant)},
                    "escalate": {"from": "agent", "path": ["output", "escalate"]},
                },
            },
        },
        "results": [{"from": "consume"}],
    }


def start_call(agent: Any, actor: Any, *, output: Any = DECISION) -> Any:
    workflow = load_workflow(
        document(agent, output=output), key="agent-call", actor=actor, subject_model="agents.Agent",
    )
    return start_run(workflow, actor=actor, subject=agent, input={"text": "Invented text."})


def rows_of(run: Any) -> dict[str, Any]:
    return {row.node_key: row for row in StepRun.system_queryset().filter(run=run)}


def run_call(agent: Any, actor: Any, *, output: Any = DECISION) -> tuple[Any, dict[str, Any]]:
    run = run_until(start_call(agent, actor, output=output))
    return run, rows_of(run)


@pytest.mark.parametrize("runtime", ["pydantic", "pydantic_restricted"])
def test_done_carries_the_answer_from_one_request_as_the_agent(
    execution: Any, model: Model, settings: Any, runtime: str,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor, runtime=runtime)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [agent.model.deployment_identity()]}
    model.script.append(json.dumps(ANSWER))

    run, rows = run_call(agent, actor)

    assert rows["agent"].outcome == "done"
    assert rows["agent"].output == {"output": ANSWER}
    assert rows["consume"].input == {"relevant": False, "escalate": True}
    assert run.status == RunStatus.SUCCEEDED
    [(messages, info, acting)] = model.requests
    assert acting == agent.principal_subject()
    [prompt] = [
        part.content for message in messages if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, UserPromptPart)
    ]
    assert prompt == f"Record {agent.sqid}: Invented text."
    assert info.instructions is not None and info.instructions.startswith("Read the text and decide.")
    assert info.model_request_parameters.output_mode == "native"
    assert info.model_request_parameters.function_tools == []
    restricted = runtime == "pydantic_restricted"
    assert info.model_request_parameters.thinking is (False if restricted else None)
    assert (info.model_settings or {}).get("max_tokens") == (2_048 if restricted else None)
    assert 0 < (info.model_settings or {})["timeout"] <= (AgentCall.timeout - SETTLEMENT_ALLOWANCE).total_seconds()


def test_a_schema_with_local_definitions_is_relocated_under_output(execution: Any, model: Model) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    flag = {"$ref": "#/$defs/flag"}
    output = {
        **DECISION, "$defs": {"flag": {"type": "boolean"}},
        "properties": {**DECISION["properties"], "relevant": flag, "escalate": flag},
    }
    model.script.append(json.dumps(ANSWER))

    run, rows = run_call(agent, actor, output=output)

    assert rows["agent"].outcome == "done"
    assert rows["consume"].input == {"relevant": False, "escalate": True}
    assert run.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize(("reply", "reason"), [
    (json.dumps({"relevant": "maybe", "escalate": False}), "does not match the output schema"),
    ("I think this is relevant.", "did not return a usable response"),
], ids=["breaks-the-schema", "not-json"])
def test_an_unusable_answer_settles_the_fallback_after_one_request(
    execution: Any, model: Model, reply: str, reason: str,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    model.script.append(reply)

    run, rows = run_call(agent, actor)

    assert len(model.requests) == 1
    assert rows["agent"].status == StepRunStatus.SUCCEEDED
    assert rows["agent"].outcome == "no_answer"
    assert rows["agent"].output == {"output": FALLBACK}
    [note] = step_notes(rows["agent"])
    assert note["tone"] == "warning" and reason in note["message"]
    assert rows["consume"].input == {"relevant": True, "escalate": False}
    assert run.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize("renewal_fails", [False, True], ids=["renewed", "renewal-fails"])
def test_a_call_that_runs_out_of_time_keeps_its_claim_and_settles_the_fallback(
    execution: Any, model: Model, monkeypatch: pytest.MonkeyPatch, renewal_fails: bool,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    seen: dict[str, Any] = {}

    def out_of_time(_agent: Any, _prompt: str, *, output_schema: Any, timeout: float) -> Any:
        step = StepRun.system_queryset().get(node_key="agent")
        seen["timeout"] = timeout
        seen["claim"] = (step.deadline_at - timezone.now()).total_seconds()
        # The request ends when its timeout does; by then most of the claim is used.
        with system_context(reason="fixtures.load"):
            StepRun.objects.system_context(reason="fixtures.load").filter(pk=step.pk).update(
                deadline_at=timezone.now() + SETTLEMENT_ALLOWANCE
            )
        raise TransientInferenceError("timed out", diagnostic=InferenceDiagnostic.TEMPORARY_FAILURE)

    monkeypatch.setattr(Agent, "infer", out_of_time)
    renewals: list[bool] = []
    heartbeat = StepContext.heartbeat

    def counted(ctx: Any) -> None:
        after = "timeout" in seen
        renewals.append(after)
        if after and renewal_fails:
            raise OperationalError("server closed the connection unexpectedly")
        heartbeat(ctx)

    monkeypatch.setattr(StepContext, "heartbeat", counted)

    run, rows = run_call(agent, actor)

    assert seen["claim"] - seen["timeout"] >= SETTLEMENT_ALLOWANCE.total_seconds() - 1
    assert renewals == [False, True], "the claim is renewed before the request and again after it"
    assert rows["agent"].status == StepRunStatus.SUCCEEDED
    assert rows["agent"].outcome == "no_answer"
    assert rows["agent"].output == {"output": FALLBACK}
    [note] = step_notes(rows["agent"])
    assert InferenceDiagnostic.TEMPORARY_FAILURE.message in note["message"]
    assert run.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize(("lost", "settled"), [(1, True), (2, False)], ids=["retry-answers", "both-lost"])
def test_a_lost_worker_is_followed_by_one_more_attempt(
    execution: Any, model: Model, lost: int, settled: bool,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    model.script.extend([WorkerLost() for _ in range(lost)] + [json.dumps(ANSWER)])
    run = start_call(agent, actor)
    row = StepRun.system_queryset().get(run=run, node_key="agent")

    for _attempt in range(lost):
        with pytest.raises(WorkerLost):
            executor.execute(row.pk)
        with system_context(reason="tests.agent_call.expire_lost_claim"):
            with system_context(reason="fixtures.load"):
                StepRun.objects.filter(pk=row.pk).update(deadline_at=Now() - timedelta(seconds=1))
        assert executor.reap() == 1
        with system_context(reason="tests.agent_call.retry_due"):
            with system_context(reason="fixtures.load"):
                StepRun.objects.filter(pk=row.pk, wake_at__isnull=False).update(wake_at=Now() - timedelta(seconds=1))
        executor.wake()
    run = run_until(run)
    rows = rows_of(run)

    attempts = list(
        StepAttempt.system_queryset().filter(step_run=row).order_by("number").values_list("result", flat=True),
    )
    if settled:
        assert attempts == ["timed_out", "succeeded"]
        assert rows["agent"].outcome == "done" and rows["agent"].output == {"output": ANSWER}
        assert run.status == RunStatus.SUCCEEDED
    else:
        assert attempts == ["timed_out", "timed_out"]
        assert rows["agent"].status == StepRunStatus.FAILED
        assert run.status == RunStatus.FAILED
    assert len(model.requests) == lost + int(settled)


@pytest.mark.parametrize(("unusable", "reason"), [
    ("no_model", "Select an inference model"),
    ("not_running", "not running"),
    ("not_approved", "not approved"),
    ("not_in_process", "container ACP sessions"),
])
def test_an_agent_that_cannot_answer_settles_the_fallback_without_a_request(
    execution: Any, model: Model, settings: Any, unusable: str, reason: str,
) -> None:
    actor, _sent = execution
    if unusable == "no_model":
        agent = make_agent(actor, with_model=False)
    elif unusable == "not_running":
        agent = make_agent(actor, status=RuntimeStatus.STOPPED)
    elif unusable == "not_approved":
        agent = make_agent(actor, runtime="pydantic_restricted")
        settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": []}
    else:
        agent = make_agent(actor, runtime="none")

    run, rows = run_call(agent, actor)

    assert model.requests == []
    assert rows["agent"].outcome == "no_answer"
    assert rows["agent"].output == {"output": FALLBACK}
    assert reason in step_notes(rows["agent"])[-1]["message"]
    assert run.status == RunStatus.SUCCEEDED


@pytest.mark.parametrize("declared", [True, False], ids=["principal-commenter", "no-grant"])
def test_an_agent_commenter_grant_lets_the_workflow_principal_call_the_agent(
    execution: Any, model: Model, declared: bool,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    workflow = load_workflow(document(agent), key="agent-call", actor=actor, subject_model="agents.Agent")
    principal = workflow.user
    with system_context(reason="tests.agent_call.principal_subject"):
        record = Agent.objects.create(owner=actor, name="Invented record")
        record.system_grant_record_access('viewer', principal)
    if declared:
        # The install grant targets the workflow service user.
        write_relationships([RelationshipTuple(
            resource=to_object_ref(agent), relation="commenter", subject=to_subject_ref(principal),
        )])
    model.script.append(json.dumps(ANSWER))

    run = run_until(start_run(workflow, actor=principal, subject=record, input={"text": "Invented text."}))
    rows = rows_of(run)

    if declared:
        assert rows["agent"].outcome == "done"
        assert len(model.requests) == 1
        assert run.status == RunStatus.SUCCEEDED
    else:
        assert rows["agent"].status == StepRunStatus.FAILED
        assert model.requests == []
        assert run.status == RunStatus.FAILED


@pytest.mark.parametrize(("change", "node", "code"), [
    ({"fallback": {"relevant": "yes", "escalate": False}}, "agent", "config"),
    ({"fallback": {"escalate": False}}, "agent", "config"),
    ({"relevant": ("output", "relevance")}, "consume", "binding"),
], ids=["fallback-wrong-type", "fallback-missing-field", "undeclared-field"])
def test_publication_refuses_a_bad_fallback_and_an_undeclared_binding(
    execution: Any, model: Model, change: dict[str, Any], node: str, code: str,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)

    with pytest.raises(DefinitionInvalid) as refused:
        load_workflow(document(agent, **change), key="agent-call", actor=actor, subject_model="agents.Agent")

    assert {(issue.node, issue.code) for issue in refused.value.issues} == {(node, code)}


def start_subjectless_call(agent: Any, actor: Any, *, template: str) -> Any:
    graph = document(agent)
    graph["nodes"]["agent"]["config"]["prompt_template"] = template
    workflow = load_workflow(graph, key="agent-call-subjectless", actor=actor, subject_model="")
    return start_run(workflow, actor=actor, input={"text": "Invented text."})


def test_a_run_without_a_subject_asks_with_only_its_input(
    execution: Any, model: Model, settings: Any,
) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [agent.model.deployment_identity()]}
    model.script.append(json.dumps(ANSWER))

    run = run_until(start_subjectless_call(agent, actor, template="Decide: {input[text]}"))
    rows = rows_of(run)

    assert rows["agent"].outcome == "done"
    assert run.status == RunStatus.SUCCEEDED
    [(messages, _info, _acting)] = model.requests
    [prompt] = [
        part.content for message in messages if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, UserPromptPart)
    ]
    assert prompt == "Decide: Invented text."


def test_a_subject_template_in_a_run_without_a_subject_fails_readably(execution: Any, model: Model) -> None:
    actor, _sent = execution
    agent = make_agent(actor)

    run = run_until(start_subjectless_call(agent, actor, template="Record {subject[sqid]}"))

    assert run.status == RunStatus.FAILED
    assert model.requests == []
    assert "prompt template" in (run.failure_reason or "")


def test_named_inputs_take_each_value_from_its_own_source(execution: Any, model: Model, settings: Any) -> None:
    """Two producers fill two named inputs; the template reads both."""
    actor, _sent = execution
    agent = make_agent(actor)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [agent.model.deployment_identity()]}
    model.script.append(json.dumps(ANSWER))
    graph = document(agent)
    graph["nodes"]["agent"]["config"]["inputs"] = ["text", "focus"]
    graph["nodes"]["agent"]["config"]["prompt_template"] = "Focus {input[focus]}: {input[text]}"
    graph["nodes"]["agent"]["input"] = {
        "text": {"from": "input", "path": ["text"]},
        "focus": {"value": "tools"},
    }
    workflow = load_workflow(graph, key="agent-call-named", actor=actor, subject_model="")

    run = run_until(start_run(workflow, actor=actor, input={"text": "Invented text."}))

    assert run.status == RunStatus.SUCCEEDED
    [(messages, _info, _acting)] = model.requests
    [prompt] = [
        part.content for message in messages if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, UserPromptPart)
    ]
    assert prompt == "Focus tools: Invented text."


@pytest.mark.parametrize("change", ["undeclared", "missing", "reserved"])
def test_named_inputs_are_checked_at_publication(execution: Any, model: Model, change: str) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    graph = document(agent)
    graph["nodes"]["agent"]["config"]["inputs"] = ["data"] if change == "reserved" else ["text", "focus"]
    graph["nodes"]["agent"]["input"] = {"text": {"from": "input", "path": ["text"]}}
    if change == "undeclared":
        graph["nodes"]["agent"]["input"].update({"focus": {"value": "x"}, "other": {"value": "y"}})

    with pytest.raises(DefinitionInvalid):
        load_workflow(graph, key=f"agent-call-named-{change}", actor=actor, subject_model="")


def test_publication_refuses_an_agent_its_publisher_cannot_call(execution: Any, model: Model) -> None:
    actor, _sent = execution
    agent = make_agent(actor)
    workflow = load_workflow(document(agent), key="agent-call-editor", actor=actor, subject_model="agents.Agent")
    editor = create_user("editor@example.test")
    with system_context(reason="tests.agent_call.editor"):
        workflow.system_grant_record_access("editor", editor)

    with pytest.raises(DefinitionInvalid) as refused:
        publish_draft(workflow, draft=document(agent), actor=editor)

    [issue] = [issue for issue in refused.value.issues if issue.code == "publisher_access"]
    assert issue.node == "agent"
    assert "commenter" in issue.message


@pytest.mark.parametrize("inputs", [["text", "text"], ["session"]])
def test_both_agent_steps_refuse_the_same_bad_inputs_with_the_same_message(inputs: list[str]) -> None:
    from angee.workflows_agents.steps import StartConversation

    config = {"agent": "agt_any", "prompt_template": "{input}", "inputs": inputs}
    messages = []
    for step, extra in ((AgentCall, {"output": {"type": "object"}, "fallback": {}}), (StartConversation, {})):
        with pytest.raises(ValidationError) as refused:
            step.parse_config({**config, **extra})
        messages.append(refused.value.message_dict)
    assert messages[0] == messages[1]
