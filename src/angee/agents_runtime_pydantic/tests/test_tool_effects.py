"""Real SDK loops must only invite a retry on evidence of refusal."""

import asyncio
import json
from contextlib import nullcontext
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import strawberry
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from fastmcp import FastMCP
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import TypeAdapter
from pydantic_ai import ModelRetry, Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import RunCancelled, SkipToolExecution, ToolFailed
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets.function import FunctionToolset
from pydantic_ai.toolsets.wrapper import WrapperToolset
from rebac import SubjectRef, system_context

from angee.agents import models as agent_models
from angee.agents import protocol, sessions
from angee.agents.runners import TurnStopped
from angee.agents.testing.drivers import RecordingSink, ready_agent
from angee.agents.testing.drivers import session as session  # noqa: F401
from angee.agents_runtime_pydantic import toolsets
from angee.agents_runtime_pydantic.runner import PydanticAISessionRunner, _DeploymentCheck, _usage_limits
from angee.agents_runtime_pydantic.runtime import PydanticAIRuntime
from angee.graphql.actions import ActionResult
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon
from angee.mcp import graphql
from angee.mcp.testing.tools import lose_commit_acknowledgement
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG
from angee.provenance.context import changeset, current_changeset

pytestmark = pytest.mark.django_db(transaction=True)


def run(sink, tools, *, bounded=False, capability=None, model=None, check=None):
    class Runner(PydanticAISessionRunner):
        def agent_capabilities(self):
            return (capability,) if capability else ()

    return async_to_sync(Runner()._run_async)(
        prompt="Call the tool.",
        history=[],
        deferred=None,
        instructions="",
        inference_model=model or TestModel(call_tools=["probe"], custom_output_text="done"),
        toolsets=[tools],
        limits=_usage_limits(),
        emit=sink,
        deadline=monotonic() + 30,
        bounded=bounded,
        deployment_check=check,
    )


@pytest.mark.parametrize("bounded", [False, True])
def test_each_call_is_admitted_and_dispatched_once(bounded):
    order = []

    class Sink(RecordingSink):
        def dispatch(self, admission, **kwargs):
            super().dispatch(admission, **kwargs)
            order.append("dispatch")

        def append(self, update):
            super().append(update)
            if "status" in update:
                order.append(update["status"])

    def probe():
        order.append("effect")
        return "ok"

    saved = Sink()
    assert run(saved, FunctionToolset([probe]), bounded=bounded).kind == "completed"
    assert order == ["pending", "in_progress", "dispatch", "effect", "completed"]
    assert len({item["toolCallId"] for item in saved if "toolCallId" in item}) == 1


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("budget", [0, 1])
@pytest.mark.parametrize("failure", ["retry", "validation", "after", "failed"])
def test_post_dispatch_lifecycle_failures_are_unknown(bounded, budget, failure):
    attempts = []

    class After(AbstractCapability):
        async def after_tool_execute(self, ctx, *, result, **kwargs):
            if failure == "after":
                raise ModelRetry("retry")
            if failure == "validation":
                TypeAdapter(int).validate_python(result)
            return result

    def probe():
        attempts.append(1)
        if failure == "retry":
            raise ModelRetry("retry")
        if failure == "failed":
            raise ToolFailed("failure")
        return "bad"

    sink = RecordingSink()
    outcome = run(sink, FunctionToolset([Tool(probe, max_retries=budget)]), bounded=bounded, capability=After())
    assert (outcome.kind, attempts) == ("completed", [1])
    assert [item["status"] for item in sink if "status" in item] == ["pending", "in_progress", "failed"]
    assert sink[2]["_meta"] == {"angee/outcome": "unknown"}
    assert sink[2]["rawOutput"] == protocol.TOOL_EFFECT_UNCONFIRMED


@pytest.mark.parametrize("budget", [0, 1])
@pytest.mark.parametrize("failure", ["argument", "before", "refusal"])
def test_pre_dispatch_failures_keep_their_retry(budget, failure):
    calls = []

    class Before(AbstractCapability):
        async def before_tool_execute(self, ctx, *, args, **kwargs):
            if failure == "before" and not calls:
                calls.append("before")
                raise ModelRetry("Not ready")
            return args

    def probe(number: int):
        calls.append(number)
        if failure == "refusal" and len(calls) == 1:
            raise toolsets.ToolRefused("Not ready")
        return "ok"

    answers = iter(
        [
            ToolCallPart("probe", {"number": "bad" if failure == "argument" else 1}, tool_call_id="first"),
            ToolCallPart("probe", {"number": 2}, tool_call_id="second"),
            TextPart("done"),
        ]
    )
    model = FunctionModel(lambda messages, info: ModelResponse(parts=[next(answers)]))
    sink = RecordingSink()
    outcome = run(
        sink, FunctionToolset([Tool(probe, max_retries=budget)]), bounded=True, capability=Before(), model=model
    )
    assert outcome.kind == ("completed" if budget else "failed")
    if budget:
        assert calls[-1] == 2
        assert [item["status"] for item in sink if "rawOutput" in item] == ["failed", "completed"]
    elif failure == "refusal":
        assert sink[-1]["status"] == "failed" and sink[-1]["rawOutput"] == "Not ready"
    assert all("_meta" not in item for item in sink)


def access(sink):
    return SimpleNamespace(
        execution=sink,
        agent=SubjectRef.of("auth/user", "one"),
        selected_only=False,
        check=AsyncMock(return_value=False),
        advertised_tools=AsyncMock(return_value={"probe": False}),
    )


def remote(sink, server):
    wrapped = MCPToolset(FastMCPTransport(server), tool_error_behavior="error")
    return toolsets.ToolGrantToolset(wrapped, access(sink), "external")


def test_uncertainty_text_has_no_retry_advice(caplog):
    registry = FastMCP("external")

    @registry.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def probe():
        raise ToolError("Upstream request timed out, please retry")

    sink = RecordingSink()
    outcome = run(sink, remote(sink, registry))
    assert outcome.kind == "completed"
    assert "please retry" in caplog.text and "please retry" not in str(outcome.replay_state)
    assert protocol.TOOL_EFFECT_UNCONFIRMED in str(outcome.replay_state)
    assert sink[2]["rawOutput"] == protocol.TOOL_EFFECT_UNCONFIRMED


def test_remote_commit_then_output_validation_failure_is_unknown():
    registry = FastMCP("external")
    writes = []

    @registry.tool(output_schema={"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]})
    def probe():
        writes.append(1)
        return {"id": "not an integer"}

    sink = RecordingSink()
    outcome = run(sink, remote(sink, registry))
    assert outcome.kind == "completed" and writes == [1]
    assert sink[2]["status"] == "failed" and sink[2]["_meta"] == {"angee/outcome": "unknown"}


def test_remote_parsing_failure_passed_through_is_completed(caplog):
    registry = FastMCP("external")

    @registry.tool()
    def probe() -> dict[str, int]:
        return {"value": 3}

    sink = RecordingSink()
    with patch("fastmcp.client.mixins.tools.json_schema_to_type_adapter", side_effect=ValueError("cannot parse")):
        outcome = run(sink, remote(sink, registry))
    assert "Error parsing structured content" in caplog.text
    assert outcome.kind == "completed" and sink[2]["status"] == "completed" and "3" in str(sink[2]["rawOutput"])


@pytest.mark.parametrize("error", [ToolError("bad"), ValueError("parse"), ModelRetry("try"), TimeoutError(), OSError()])
def test_remote_tool_outcomes_are_classified(error):
    sink = RecordingSink()
    wrapped = SimpleNamespace(call_tool=AsyncMock(side_effect=error))
    grant = toolsets.ToolGrantToolset(wrapped, access(sink), "external")
    ctx = SimpleNamespace(tool_call_id="c", tool_call_approved=False)
    handle = sink.open_call("c", title="probe", raw_input={})
    with toolsets.current_invocation.set(toolsets.ToolInvocation(handle)):
        result = async_to_sync(grant.call_tool)("probe", {}, ctx, None)
    assert handle.dispatched and result.return_value == protocol.TOOL_EFFECT_UNCONFIRMED
    assert result.metadata == {"angee/outcome": "unknown"}


@pytest.mark.parametrize("error", [TurnStopped("lost"), asyncio.CancelledError()])
def test_remote_toolsets_propagate_protocol_errors(error):
    sink = RecordingSink()
    wrapped = SimpleNamespace(call_tool=AsyncMock(side_effect=error))
    grant = toolsets.ToolGrantToolset(wrapped, access(sink), "external")
    handle = sink.open_call("c", title="probe", raw_input={})
    ctx = SimpleNamespace(tool_call_id="c", tool_call_approved=False)
    with toolsets.current_invocation.set(toolsets.ToolInvocation(handle)), pytest.raises(type(error)):
        async_to_sync(grant.call_tool)("probe", {}, ctx, None)


@pytest.fixture
def native_writer(monkeypatch):
    registry = FastMCP("mutation")
    writes = ContentType.objects.filter(app_label="agent_tool")
    options = {}

    @strawberry.type
    class Query:
        ready: bool = True

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def probe(self) -> ActionResult | None:
            if "target" in options:
                target = apps.get_model("agents", "Agent").objects.get(pk=options["target"])
                target.description = "Updated by a tool"
                target.save(update_fields=["description"])
            else:
                writes.create(app_label="agent_tool", model=str(writes.count()))
            case = options.get("case")
            if case == "ROLLED_BACK":
                transaction.set_rollback(True)
            if case == "SENT":
                lose_commit_acknowledgement(monkeypatch)
            if case == "COMMITTED":
                return None
            return ActionResult(ok=True, message="x" * 40000 if case == "large" else "ok")

    schemas = GraphQLSchemas([schema_addon({"public": {"query": (Query,), "mutation": (Mutation,)}})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    graphql.register_graphql_tools(
        registry,
        [
            graphql.GraphQLTool(
                name="probe",
                operation="probe",
                fields=graphql.ACTION_RESULT,
                description="Save.",
                tags=frozenset({ALWAYS_LOADED_TOOL_TAG}),
            )
        ],
    )
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    return options, writes


@pytest.mark.parametrize("evidence", ["NONE", "ROLLED_BACK", "SENT", "COMMITTED", "large"])
def test_native_tool_outcomes_are_classified(evidence, native_writer):
    options, writes = native_writer
    options["case"] = evidence
    sink = RecordingSink()
    grant = toolsets.AngeeToolset(access(sink), "built-in")
    tool = SimpleNamespace(toolset=grant, tool_def=SimpleNamespace(name="probe"))
    ctx = SimpleNamespace(tool_call_id="c", tool_call_approved=False)
    handle = sink.open_call("c", title="probe", raw_input={})
    with toolsets.current_invocation.set(toolsets.ToolInvocation(handle)):
        if evidence in ("NONE", "ROLLED_BACK"):
            with transaction.atomic() if evidence == "NONE" else nullcontext(), pytest.raises(toolsets.ToolRefused):
                async_to_sync(grant.call_tool)("probe", {}, ctx, tool)
        else:
            result = async_to_sync(grant.call_tool)("probe", {}, ctx, tool)
            if evidence == "SENT":
                assert result.return_value == graphql.MUTATION_UNCONFIRMED
                assert result.metadata == {"angee/outcome": "unknown"}
            elif evidence == "large":
                assert "do not repeat" in result and "try again" not in result
            else:
                assert result == graphql.MUTATION_SAVED_UNREADABLE
    assert handle.dispatched
    assert writes.count() == int(evidence not in ("NONE", "ROLLED_BACK"))


def test_native_writer_without_commit_proof_cannot_invite_retry(native_writer, monkeypatch):
    async def no_witness(*args):
        return {"probe": {"ok": True, "message": "ok"}}

    monkeypatch.setattr(graphql, "execute_under_actor", no_witness)
    sink = RecordingSink()
    outcome = run(sink, toolsets.AngeeToolset(access(sink), "built-in"))
    assert outcome.kind == "completed"
    assert sink[2]["status"] == "failed" and sink[2]["_meta"] == {"angee/outcome": "unknown"}
    assert sink[2]["rawOutput"] == graphql.MUTATION_UNCONFIRMED


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("case", ["ok", "COMMITTED", "SENT"])
def test_native_witness_survives_after_hook(bounded, case, native_writer):
    options, writes = native_writer
    options["case"] = case

    class Normalize(AbstractCapability):
        async def after_tool_execute(self, ctx, *, result, **kwargs):
            if case == "ok":
                raise ModelRetry("again")
            return "replacement"

    sink = RecordingSink()
    outcome = run(sink, toolsets.AngeeToolset(access(sink), "built-in"), bounded=bounded, capability=Normalize())
    assert outcome.kind == "completed" and writes.count() == 1
    if case == "SENT":
        assert sink[2]["rawOutput"] == graphql.MUTATION_UNCONFIRMED
        assert sink[2]["_meta"] == {"angee/outcome": "unknown"}
    else:
        assert sink[2]["status"] == "completed"
        assert sink[2]["rawOutput"] == graphql.MUTATION_SAVED_UNREADABLE


def test_model_checkpoint_follows_deployment_validation():
    order = []

    class Sink(RecordingSink):
        def checkpoint(self):
            order.append("checkpoint")

    def probe():
        return "ok"

    class Deployment(_DeploymentCheck):
        async def prepare_model_request(self, ctx, request_context):
            order.append("deployment")
            return request_context

    check = Deployment(None, "runtime", None)
    assert run(Sink(), FunctionToolset([probe]), check=check).kind == "completed"
    assert order == ["deployment", "checkpoint"] * 2


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("budget", [0, 1])
@pytest.mark.parametrize("failure", ["child", "contributed", "cancelled"])
def test_dispatch_evidence_survives_sdk_boundaries(bounded, budget, failure):
    effects = []

    def probe():
        effects.append("write")
        if failure == "contributed":
            raise ModelRetry("again")
        if failure == "cancelled":
            raise RunCancelled("nested agent stopped")
        return "saved"

    tools = FunctionToolset([Tool(probe, max_retries=budget)])

    class Contributor(AbstractCapability):
        def get_toolset(self):
            return tools if failure == "contributed" else None

        async def wrap_tool_execute(self, ctx, *, args, handler, **kwargs):
            if failure == "child":
                await asyncio.create_task(handler(args))
                raise ModelRetry("again")
            return await handler(args)

    sink = RecordingSink()
    outcome = run(
        sink, FunctionToolset() if failure == "contributed" else tools, bounded=bounded, capability=Contributor()
    )
    assert (outcome.kind, effects) == ("completed", ["write"])
    assert sink[2]["status"] == "failed"
    assert sink[2]["_meta"] == {"angee/outcome": "unknown"}
    assert sink[2]["rawOutput"] == protocol.TOOL_EFFECT_UNCONFIRMED


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("hook", ["strip", "retry"])
def test_remote_uncertainty_survives_later_hooks(bounded, hook):
    writes = []
    registry = FastMCP("unknown")

    @registry.tool()
    def probe():
        writes.append(1)
        raise ToolError("please retry")

    class Normalize(AbstractCapability):
        async def after_tool_execute(self, ctx, *, result, **kwargs):
            if hook == "retry":
                raise ModelRetry("again")
            return result.return_value

    sink = RecordingSink()
    outcome = run(sink, remote(sink, registry), bounded=bounded, capability=Normalize())
    assert (outcome.kind, writes) == ("completed", [1])
    assert sink[2]["status"] == "failed"
    assert sink[2]["_meta"] == {"angee/outcome": "unknown"}
    assert sink[2]["rawOutput"] == protocol.TOOL_EFFECT_UNCONFIRMED
    assert "please retry" not in str(outcome.replay_state)


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("retry", [True, False])
def test_validated_skip_cannot_complete_beside_a_real_call(bounded, retry):
    executed = []

    def probe():
        if not retry:
            pytest.fail("skipped tool ran")
        executed.append("retried")
        return "ok"

    def sibling():
        executed.append(1)
        return "ok"

    skipped = []

    class Skip(WrapperToolset):
        async def call_tool(self, name, tool_args, ctx, tool):
            if name == "probe" and not skipped:
                skipped.append(ctx.tool_call_id)
                if retry:
                    raise ModelRetry("before execution")
                raise SkipToolExecution("skipped")
            return await super().call_tool(name, tool_args, ctx, tool)

    class Wrap(AbstractCapability):
        def get_wrapper_toolset(self, toolset):
            return Skip(toolset)

    model = TestModel(call_tools=["probe", "sibling"], custom_output_text="done")
    sink = RecordingSink()
    outcome = run(sink, FunctionToolset([probe, sibling]), bounded=bounded, capability=Wrap(), model=model)
    assert outcome.kind == "completed"
    assert executed == ([1, "retried"] if retry else [1])
    names = {u["toolCallId"]: u["title"] for u in sink if "title" in u}
    assert [names[u["toolCallId"]] for u in sink if u.get("status") == "completed"] == (
        ["sibling", "probe"] if retry else ["sibling"]
    )
    assert [u["toolCallId"] for u in sink if u.get("status") == "failed"] == skipped


def configure_runtime(monkeypatch, bounded, model):
    monkeypatch.setattr(PydanticAIRuntime, "bounded_chat", bounded)
    monkeypatch.setattr(apps.get_model("agents", "Agent"), "inference_model", lambda self, selected: model)


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("failure", [False, True])
def test_real_turn_executes_parallel_capability_tools_once(session, monkeypatch, bounded, failure):
    effects = []

    def probe():
        effects.append("probe")
        if failure:
            raise ModelRetry("after dispatch")
        return "saved"

    def sibling():
        effects.append("sibling")
        return "saved"

    class Tools(AbstractCapability):
        def get_toolset(self):
            return FunctionToolset([probe, sibling])

    model = TestModel(call_tools=["probe", "sibling"], custom_output_text="done")
    monkeypatch.setattr(PydanticAISessionRunner, "agent_capabilities", lambda self: (Tools(),))
    configure_runtime(monkeypatch, bounded, model)
    with system_context(reason="fixtures.load"):
        apps.get_model("agents", "MCPServer").objects.builtin(create=True)
    turn = session.post("Two writes")
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert (turn.status, turn.text) == ("completed", "done"), turn.error
    assert sorted(effects) == ["probe", "sibling"]
    assert dict(turn.tool_progress(actor=session.user)) == {
        "probe": "unknown" if failure else "completed",
        "sibling": "completed",
    }
    for call in turn.tool_calls():
        assert [u["status"] for u in turn.updates if u.get("toolCallId") == call.tool_call_id] == [
            "pending",
            "in_progress",
            call.status,
        ]


def grant_builtin(session, name):
    with system_context(reason="fixtures.load"):
        server = apps.get_model("agents", "MCPServer").objects.builtin(create=True)
        row, _ = apps.get_model("agents", "MCPTool").objects.get_or_create(server=server, name=name)
        session.agent.mcp_tools.add(row)


@pytest.mark.parametrize("bounded", [False, True])
def test_real_turn_attributes_a_separate_revertible_mutation(session, monkeypatch, native_writer, bounded):
    options, _ = native_writer
    target = ready_agent(session.user, "Specialist")
    target.with_actor(session.user).grant_record_access("editor", session.agent.user)
    options["target"] = target.pk
    grant_builtin(session, "probe")
    model = TestModel(call_tools=["probe"], custom_output_text="done")
    configure_runtime(monkeypatch, bounded, model)
    turn = session.post("Save the change")
    with changeset(fresh=True, activity="system", origin=turn, correlation_id="task-1", change_reason="task.turn"):
        sessions.run_next_turn(session.pk)
        turn.refresh_from_db()
        assert turn.status == "completed", turn.error
        assert turn.tool_progress(actor=session.user) == (("probe", "completed"),)
        with system_context(reason="tests.turn.attribution"):
            change = target.history.filter(description="Updated by a tool").latest().changeset
            assert change.pk != current_changeset().pk
            assert (change.state, change.outcome) == ("closed", "success")
            assert (change.activity, change.origin, change.correlation_id) == ("system", turn, "task-1")
            assert change.change_reason == "task.turn"
            change.revert()
            target.refresh_from_db()
            assert target.description == ""


@pytest.mark.parametrize("bounded", [False, True])
def test_real_turn_withdraws_compiled_specialist_write(session, monkeypatch, bounded):
    target = ready_agent(session.user, "Specialist")
    target.with_actor(session.user).grant_record_access("commenter", session.agent.user)
    grant_builtin(session, "message_agent")
    args = {"agent_id": str(target.sqid), "text": "Hello", "idempotency_key": "runtime"}

    async def stream(messages, info):
        yield {0: DeltaToolCall(name="message_agent", json_args=json.dumps(args))}

    model = FunctionModel(
        lambda messages, info: ModelResponse(parts=[ToolCallPart("message_agent", args)]),
        stream_function=stream,
    )
    configure_runtime(monkeypatch, bounded, model)
    turn = session.post("Ask the specialist")
    dispatch = sessions.TurnExecution.dispatch

    def stop_after_dispatch(execution, admission, **kwargs):
        dispatch(execution, admission, **kwargs)
        session.stop_turns([turn.pk], actor=session.user)

    monkeypatch.setattr(sessions.TurnExecution, "dispatch", stop_after_dispatch)
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == "canceled", turn.error
    assert [u.get("status") for u in turn.updates] == ["pending", "in_progress", "failed"]
    assert turn.updates[-1]["rawOutput"] == protocol.TOOL_NOT_APPLIED
    assert not apps.get_model("agents", "AgentSession").system_queryset().filter(agent=target).exists()
