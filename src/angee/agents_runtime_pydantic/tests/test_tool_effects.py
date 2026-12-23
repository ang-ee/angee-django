"""Real SDK loops must only invite a retry on evidence of refusal."""

import asyncio
import json
import re
from contextlib import asynccontextmanager, nullcontext
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import httpx
import pytest
import strawberry
from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import OperationalError, connection, transaction
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import TypeAdapter
from pydantic_ai import ModelRetry, RunContext, Tool
from pydantic_ai.exceptions import RunCancelled, SkipToolExecution, ToolFailed
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets.function import FunctionToolset
from pydantic_ai.toolsets.wrapper import WrapperToolset
from pydantic_ai.usage import RunUsage
from rebac import SubjectRef, system_context

from angee.agents import models as agent_models
from angee.agents import protocol, sessions
from angee.agents.runners import TurnStopped
from angee.agents.testing.drivers import RecordingSink, lease_round, ready_agent
from angee.agents.testing.drivers import session as session  # noqa: F401
from angee.agents_runtime_pydantic import runner, toolsets
from angee.agents_runtime_pydantic.runner import _DeploymentCheck, _usage_limits
from angee.agents_runtime_pydantic.runtime import PydanticAIRuntime
from angee.agents_runtime_pydantic.tests.drivers import run_prepared
from angee.graphql.actions import ActionResult
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon
from angee.mcp import graphql
from angee.mcp.testing.tools import allow_worker_write, in_worker, lose_commit_acknowledgement
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG
from angee.provenance.context import changeset, current_changeset

pytestmark = pytest.mark.django_db(transaction=True)


def run(sink, tools, *, bounded=False, model=None, check=None):
    return async_to_sync(run_prepared)(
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
@pytest.mark.parametrize("failure", ["retry", "validation", "after", "failed", "cancelled"])
def test_post_dispatch_lifecycle_failures_are_unknown(bounded, budget, failure):
    attempts = []

    class After(WrapperToolset):
        async def call_tool(self, name, tool_args, ctx, tool):
            result = await super().call_tool(name, tool_args, ctx, tool)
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
        if failure == "cancelled":
            raise RunCancelled("nested agent stopped")
        return "bad"

    sink = RecordingSink()
    outcome = run(sink, After(FunctionToolset([Tool(probe, max_retries=budget)])), bounded=bounded)
    assert (outcome.kind, attempts) == ("completed", [1])
    assert [item["status"] for item in sink if "status" in item] == ["pending", "in_progress", "failed"]
    assert sink[2]["_meta"] == {"angee/outcome": "unknown"}
    assert sink[2]["rawOutput"] == protocol.TOOL_EFFECT_UNCONFIRMED


@pytest.mark.parametrize("budget", [0, 1])
@pytest.mark.parametrize("failure", ["argument", "before", "refusal"])
def test_pre_dispatch_failures_keep_their_retry(budget, failure):
    calls = []

    def before(ctx, number):
        if failure == "before" and not calls:
            calls.append("before")
            raise ModelRetry("Not ready")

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
    tools = FunctionToolset([Tool(probe, max_retries=budget, args_validator=before)])
    outcome = run(sink, tools, bounded=True, model=model)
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


def remote(sink, server, calls=None):
    calls = calls or toolsets._MCPCalls("external")
    mcp = MCPToolset(server, tool_error_behavior="error", prefer_tasks=False, process_tool_call=calls.tag)
    return toolsets.ToolGrantToolset(mcp, access(sink), mcp, calls)


class MCPWire:
    """Drive the SDK's independent request tasks and serial notification writer."""

    def __init__(self):
        self.calls = []
        self.paths = []
        self.cancelled = []
        self.order = []
        self.arrived = asyncio.Queue()
        self.busy = asyncio.Event()
        self.release = asyncio.Event()
        self.task_support = "forbidden"
        self.redirect = None
        self.cancel_status = 202
        self.stop = None
        self.finish = False
        self.hang = None

    async def respond(self, request):
        if request.method == "GET":
            return httpx.Response(405)
        if request.method == "DELETE":
            assert request.headers["mcp-session-id"] == "probe-session"
            self.order.append("delete")
            return httpx.Response(204)
        assert request.method == "POST"
        message = json.loads(request.content)
        headers = {}
        match message["method"]:
            case "initialize":
                headers["mcp-session-id"] = "probe-session"
                result = {
                    "protocolVersion": message["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "external", "version": "1"},
                }
            case "notifications/initialized":
                return httpx.Response(202)
            case "tools/list":
                result = {
                    "tools": [
                        {
                            "name": "probe",
                            "inputSchema": {"type": "object"},
                            "execution": {"taskSupport": self.task_support},
                        }
                    ]
                }
            case "tools/call":
                assert request.headers["mcp-session-id"] == "probe-session"
                self.paths.append(request.url.path)
                self.calls.append(message)
                self.arrived.put_nowait(message)
                if self.redirect and len(self.calls) == 1:
                    return httpx.Response(self.redirect, headers={"Location": "/replay"})
                if self.stop:
                    await sync_to_async(self.stop)()
                if not self.finish:
                    await asyncio.Event().wait()
                result = {"content": [{"type": "text", "text": "saved"}]}
            case "notifications/progress":
                self.busy.set()
                await self.release.wait()
                return httpx.Response(202)
            case "notifications/cancelled":
                assert request.headers["mcp-session-id"] == "probe-session"
                self.cancelled.append(message["params"])
                self.order.append("post")
                if self.hang:
                    self.hang.set()
                    await asyncio.Event().wait()
                await asyncio.sleep(0)
                self.order.append("response")
                return httpx.Response(self.cancel_status)
            case _:
                pytest.fail(message["method"])
        return httpx.Response(200, headers=headers, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    async def start(self):
        ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), tool_call_id=f"model-{len(self.calls)}")
        tool = (await self.grant.get_tools(ctx))["probe"]
        handle = self.sink.open_call(ctx.tool_call_id, title="probe", raw_input={})
        with toolsets.current_admission.set(handle):
            task = asyncio.create_task(self.grant.call_tool("probe", {}, ctx, tool))
        await asyncio.wait_for(self.arrived.get(), 3)
        return task

    async def block_writer(self):
        await self.mcp.client.session.send_progress_notification("other", 1)
        await asyncio.wait_for(self.busy.wait(), 3)

    @asynccontextmanager
    async def cancellation_clock(self):
        """Advance the registry and AnyIO together while the real writer runs."""
        loop = asyncio.get_running_loop()
        real_time = loop.time
        clock = SimpleNamespace(now=real_time(), deadlines=asyncio.Queue())
        watchdog = clock.now + 10
        cancel = self.mcp.client.cancel

        def now():
            # Let the outer timeout fire even if a broken writer never signals.
            return clock.now if real_time() < watchdog else real_time()

        async def observe(*args, **kwargs):
            clock.deadlines.put_nowait(anyio.current_effective_deadline())
            await cancel(*args, **kwargs)

        async with asyncio.timeout_at(watchdog) as timeout:
            with (
                patch.object(loop, "time", now),
                patch.object(toolsets, "monotonic", now),
                patch.object(self.mcp.client, "cancel", observe),
            ):
                yield clock
        assert not timeout.expired()

    async def stop_call(self):
        async with self.grant:
            task = await self.start()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.fixture
def wire(monkeypatch):
    server = MCPWire()
    mock = httpx.MockTransport(server.respond)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock.handle_async_request)
    return server


@pytest.fixture
def external(session, wire, caplog):
    caplog.set_level("INFO", logger=toolsets.__name__)
    with system_context(reason="fixtures.load"):
        apps.get_model("agents", "MCPServer").objects.builtin(create=True)
        server = apps.get_model("agents", "MCPServer").objects.create(name="remote", url="https://remote.example/mcp")
        session.agent.mcp_servers.add(server)
        session.agent.mcp_tools.add(apps.get_model("agents", "MCPTool").objects.create(server=server, name="probe"))
    wire.sink = RecordingSink()
    _, wire.grant = toolsets.toolsets_for_session(session, wire.sink)
    leaves = []
    wire.grant.apply(leaves.append)
    [wire.mcp] = leaves
    return wire


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("status", [307, 308])
def test_remote_redirect_never_replays_a_dispatched_post(wire, bounded, status):
    wire.redirect = status
    wire.finish = True
    server = SimpleNamespace(resolved_url="https://remote.example/mcp", credential_id=None)
    calls = toolsets._MCPCalls("external")
    transport = toolsets._transport_for(server, None, calls)
    sink = RecordingSink()
    outcome = run(sink, remote(sink, transport, calls), bounded=bounded)
    assert wire.paths == ["/mcp"]
    assert outcome.kind == "completed"
    assert [u["status"] for u in sink if "status" in u] == ["pending", "in_progress", "failed"]
    assert sink[2]["_meta"] == {"angee/outcome": "unknown"}
    assert sink[2]["rawOutput"] == protocol.TOOL_EFFECT_UNCONFIRMED


@pytest.mark.parametrize("status", [202, 503])
def test_stop_sends_cancelled_for_the_inflight_call(external, session, monkeypatch, status, caplog):
    async def stream(messages, info):
        if len(messages) == 1:
            yield {0: DeltaToolCall(name="search_tools", json_args='{"queries":["probe"]}')}
        else:
            yield {0: DeltaToolCall(name="probe", json_args="{}", tool_call_id="model-call")}

    def stop():
        session.stop_turns([turn.pk], actor=session.user)
        lease_round(sessions.keeper)

    external.stop = stop
    external.cancel_status = status
    configure_runtime(monkeypatch, False, FunctionModel(stream_function=stream))
    turn = session.post("Run the remote tool")
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == "canceled", turn.error
    effective = turn.effective_updates()
    assert turn.has_unknown_effects(effective)
    assert effective[-1]["rawOutput"] == protocol.TOOL_RESULT_UNKNOWN
    assert external.cancelled == [{"requestId": external.calls[0]["id"], "reason": "angee: turn stopped"}]
    assert external.order == ["post", "response", "delete"]
    assert "not confirmed sent" not in caplog.text
    if status == 503:
        assert f"HTTP 503 for server {external.mcp.id}" in caplog.text


@pytest.mark.anyio
async def test_cancellation_hook_skips_unrelated_posts(external):
    request = httpx.Request("POST", "https://remote.example/mcp", json={"method": "tools/list"})
    with patch.object(json, "loads") as loads:
        await external.grant.calls.request(request)
        loads.assert_not_called()


@pytest.mark.anyio
async def test_cancellation_send_failure_logs_only_the_cause_and_server(external, caplog):
    async def fail(*args, **kwargs):
        raise RuntimeError(f"private request: {external.calls[0]}")

    with patch.object(external.mcp.client, "cancel", fail):
        await external.stop_call()
    assert external.order == ["delete"]
    [failure] = [record for record in caplog.records if record.name == toolsets.__name__]
    assert failure.levelname == "INFO"
    assert "not confirmed sent" in failure.message
    assert "RuntimeError" in failure.message and external.mcp.id in failure.message
    assert failure.exc_info is None
    assert "private request" not in caplog.text
    assert external.calls[0]["params"]["_meta"]["angee/call"] not in caplog.text


@pytest.mark.anyio
async def test_delayed_writer_acceptance_within_budget_is_sent(external):
    async with external.grant:
        task = await external.start()
        await external.block_writer()
        async with external.cancellation_clock() as clock:
            task.cancel()
            assert await clock.deadlines.get() == clock.now + 1
            clock.now += 0.5
            assert not task.done()
            external.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert external.order == ["post", "response", "delete"]


@pytest.mark.anyio
async def test_delayed_writer_acceptance_past_budget_unwinds(external, caplog):
    async with external.grant:
        task = await external.start()
        await external.block_writer()
        async with external.cancellation_clock() as clock:
            task.cancel()
            assert await clock.deadlines.get() == clock.now + 1
            assert not task.done()
            clock.now += 1
            with pytest.raises(asyncio.CancelledError):
                await task
    assert "not confirmed sent" in caplog.text
    assert external.order == ["delete"]


@pytest.mark.anyio
async def test_hung_cancellation_post_is_bounded(external, caplog):
    external.hang = asyncio.Event()
    async with external.grant:
        first, later = await external.start(), await external.start()
        async with external.cancellation_clock() as clock:
            first.cancel()
            assert await clock.deadlines.get() == clock.now + 1
            await external.hang.wait()
            assert not first.done()
            clock.now += 1
            with pytest.raises(asyncio.CancelledError):
                await first
            later.cancel()
            with pytest.raises(asyncio.CancelledError):
                await later
            assert clock.deadlines.empty()
    assert external.order == ["post", "delete"]
    assert caplog.text.count("not confirmed sent") == 2


@pytest.mark.anyio
async def test_parallel_cancellations_share_one_second(external):
    async with external.grant:
        first, second = await external.start(), await external.start()
        await external.block_writer()
        async with external.cancellation_clock() as clock:
            deadline = clock.now + 1
            first.cancel()
            assert await clock.deadlines.get() == deadline
            clock.now += 0.5
            second.cancel()
            assert await clock.deadlines.get() == deadline
            assert not first.done() and not second.done()
            external.release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
            assert all(isinstance(error, asyncio.CancelledError) for error in results)
    assert sorted(p["requestId"] for p in external.cancelled) == [call["id"] for call in external.calls]
    assert external.order == ["post", "response", "post", "response", "delete"]


@pytest.mark.anyio
async def test_cancellation_post_precedes_session_delete(external):
    await external.stop_call()
    assert external.order == ["post", "response", "delete"]


@pytest.mark.anyio
async def test_required_task_tool_sends_no_cancelled(external, caplog):
    external.task_support = "required"
    await external.stop_call()
    assert "task" in external.calls[0]["params"]
    assert external.cancelled == []
    assert caplog.text.count("task-backed") == 1


@pytest.mark.anyio
async def test_task_flag_alone_excludes_cancellation(external, caplog, monkeypatch):
    external.task_support = "required"
    direct = external.mcp.direct_call_tool

    async def plain(name, args, *, metadata=None, use_task=False):
        assert use_task
        return await direct(name, args, metadata=metadata, use_task=False)

    monkeypatch.setattr(external.mcp, "direct_call_tool", plain)
    await external.stop_call()
    assert "task" not in external.calls[0]["params"]
    assert external.cancelled == []
    assert caplog.text.count("task-backed") == 1


@pytest.mark.anyio
async def test_capture_refused_when_params_task_present(external, caplog, monkeypatch):
    direct = external.mcp.direct_call_tool

    async def augmented(name, args, *, metadata=None, use_task=False):
        assert not use_task
        return await direct(name, args, metadata=metadata, use_task=True)

    monkeypatch.setattr(external.mcp, "direct_call_tool", augmented)
    await external.stop_call()
    assert "task" in external.calls[0]["params"]
    assert external.cancelled == []
    assert caplog.text.count("task-backed") == 1


@pytest.mark.anyio
async def test_finished_call_sends_no_cancel(external, monkeypatch):
    external.finish = True
    process = external.mcp.process_tool_call

    assert process is not None

    async def stop_after_result(ctx, call, name, args):
        assert await process(ctx, call, name, args) == "saved"
        raise TurnStopped("stop")

    monkeypatch.setattr(external.mcp, "process_tool_call", stop_after_result)
    async with external.grant:
        with pytest.raises(TurnStopped):
            await (await external.start())
    assert external.cancelled == []


@pytest.mark.anyio
async def test_call_tag_is_opaque(external):
    external.finish = True
    async with external.grant:
        for _ in range(2):
            await (await external.start())
    tags = [call["params"]["_meta"]["angee/call"] for call in external.calls]
    assert tags[0] != tags[1]
    assert all(re.fullmatch("[0-9a-f]{32}", tag) for tag in tags)


@pytest.mark.anyio
async def test_optional_task_tool_runs_as_a_plain_call(external):
    external.task_support = "optional"
    await external.stop_call()
    assert "task" not in external.calls[0]["params"]
    assert external.cancelled[0]["requestId"] == external.calls[0]["id"]


@pytest.mark.anyio
async def test_cancel_uses_the_live_toolset_client(external):
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    assert await external.mcp.for_run(ctx) is external.mcp
    assert await external.grant.for_run(ctx) is external.grant
    with patch.object(external.mcp.client, "cancel", wraps=external.mcp.client.cancel) as cancel:
        await external.stop_call()
        cancel.assert_awaited_once_with(external.calls[0]["id"], reason="angee: turn stopped")


@pytest.mark.anyio
async def test_cancellation_refuses_a_per_run_client(external):
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    with patch.object(external.mcp, "for_run", return_value=MCPToolset("https://other.example/mcp")):
        with pytest.raises(RuntimeError, match="static MCP toolset"):
            await external.grant.for_run(ctx)


@pytest.mark.anyio
@pytest.mark.parametrize("version", ["2026-07-28", 20260728])
async def test_protocol_newer_than_2025_11_25_sends_nothing(external, version):
    async with external.grant:
        external.mcp.client.initialize_result.protocolVersion = version
        await external.stop_call()
    assert "angee/call" in external.calls[0]["params"]["_meta"]
    assert external.cancelled == []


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


def failing_remote_call(error):
    sink = RecordingSink()
    grant = remote(sink, FastMCP("external"))
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), tool_call_id="c")
    tool = grant.mcp.tool_for_tool_def(ToolDefinition(name="probe"), ctx=ctx)
    handle = sink.open_call("c", title="probe", raw_input={})
    with toolsets.current_admission.set(handle), patch.object(grant.mcp, "direct_call_tool", side_effect=error):
        return handle, async_to_sync(grant.call_tool)("probe", {}, ctx, tool)


@pytest.mark.parametrize("error", [ToolError("bad"), ValueError("parse"), ModelRetry("try"), TimeoutError(), OSError()])
def test_remote_tool_outcomes_are_classified(error):
    handle, result = failing_remote_call(error)
    assert handle.dispatched and result.return_value == protocol.TOOL_EFFECT_UNCONFIRMED
    assert result.metadata == {"angee/outcome": "unknown"}


@pytest.mark.parametrize("error", [TurnStopped("lost"), asyncio.CancelledError()])
def test_remote_toolsets_propagate_protocol_errors(error):
    with pytest.raises(type(error)):
        failing_remote_call(error)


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
            if "worker" in options:
                in_worker(options["worker"])
            elif "target" in options:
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
    with toolsets.current_admission.set(handle):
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
@pytest.mark.parametrize("case", ["conversion", "COMMITTED", "SENT"])
def test_native_witness_survives_result_conversion(bounded, case, native_writer):
    options, writes = native_writer
    options["case"] = case

    sink = RecordingSink()
    native = toolsets.AngeeToolset(access(sink), "built-in")
    conversion = patch.object(toolsets, "canonical_json", side_effect=ModelRetry("again"))
    with conversion if case == "conversion" else nullcontext():
        outcome = run(sink, native, bounded=bounded)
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
def test_remote_uncertainty_reaches_the_journal(bounded):
    writes = []
    registry = FastMCP("unknown")

    @registry.tool()
    def probe():
        writes.append(1)
        raise ToolError("please retry")

    sink = RecordingSink()
    outcome = run(sink, remote(sink, registry), bounded=bounded)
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

    def check(server, name, *, approved):
        if name == "probe" and not skipped:
            skipped.append(name)
            if retry:
                raise ModelRetry("before execution")
            raise SkipToolExecution("skipped")

    model = TestModel(call_tools=["probe", "sibling"], custom_output_text="done")
    sink = RecordingSink()
    grants = access(sink)
    grants.advertised_tools.return_value = {"probe": False, "sibling": False}
    grants.check.side_effect = check
    wrapped = FunctionToolset([probe, sibling])
    tools = toolsets.ToolGrantToolset(wrapped, grants, wrapped, toolsets._MCPCalls("external"))
    outcome = run(sink, tools, bounded=bounded, model=model)
    assert outcome.kind == "completed"
    assert executed == ([1, "retried"] if retry else [1])
    names = {u["toolCallId"]: u["title"] for u in sink if "title" in u}
    assert [names[u["toolCallId"]] for u in sink if u.get("status") == "completed"] == (
        ["sibling", "probe"] if retry else ["sibling"]
    )
    assert [names[u["toolCallId"]] for u in sink if u.get("status") == "failed"] == skipped == ["probe"]


def configure_runtime(monkeypatch, bounded, model):
    monkeypatch.setattr(PydanticAIRuntime, "bounded_chat", bounded)
    monkeypatch.setattr(apps.get_model("agents", "Agent"), "inference_model", lambda self, selected: model)


def test_large_remote_result_is_reduced_and_the_turn_continues(session, monkeypatch):
    registry = FastMCP("external")
    payload = "x" * (70 * 1024)
    seen = []

    @registry.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def probe():
        return payload

    async def stream(messages, info):
        for part in messages[-1].parts:
            if isinstance(part, ToolReturnPart):
                seen.append(part.model_response_str())
                yield "done"
                return
        yield {0: DeltaToolCall(name="probe", json_args="{}", tool_call_id="remote-id")}

    monkeypatch.setattr(
        runner, "toolsets_for_session", lambda selected, execution, viewed=None: [remote(execution, registry)],
    )
    configure_runtime(monkeypatch, False, FunctionModel(stream_function=stream))
    turn = session.post("Read a large result")
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert (turn.status, turn.text) == ("completed", "done"), turn.error
    assert len(seen) == 1 and payload in seen[0]
    (call,) = turn.tool_calls()
    assert (call.tool_call_id, call.title, call.status) == ("remote-id", "probe", "completed")
    assert call.raw_output == protocol.TOOL_PAYLOAD_OMITTED


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("failure", [False, True])
def test_real_turn_executes_parallel_tools_once(session, monkeypatch, bounded, failure):
    effects = []

    def probe():
        effects.append("probe")
        if failure:
            raise ModelRetry("after dispatch")
        return "saved"

    def sibling():
        effects.append("sibling")
        return "saved"

    model = TestModel(call_tools=["probe", "sibling"], custom_output_text="done")
    monkeypatch.setattr(
        runner, "toolsets_for_session", lambda selected, execution, viewed=None: [FunctionToolset([probe, sibling])],
    )
    configure_runtime(monkeypatch, bounded, model)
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


@pytest.mark.parametrize("after", [False, True], ids=["before-commit", "lost-ack"])
@pytest.mark.parametrize("phase", ["capacity", "admission", "reused-id"])
@pytest.mark.parametrize("bounded", [False, True])
def test_parallel_sdk_results_survive_failed_flush(session, monkeypatch, after, phase, bounded):
    # Hold the failing write until the parallel tasks have returned to the SDK.
    # A third admission must not dispatch if its strict commit is unconfirmed.
    strict = phase != "capacity"
    started = asyncio.Event()
    in_flight = Event()
    returned = Event()
    effects = []
    completed = []
    failed = []
    payload = "r" * 1450

    def done(task):
        if not task.cancelled() and task.exception() is None:
            completed.append(task)
            if len(completed) == (2 if strict else 3):
                returned.set()

    async def effect(name):
        effects.append(name)
        if len(effects) == (2 if strict else 3):
            started.set()
        await started.wait()
        if strict:
            assert await asyncio.to_thread(in_flight.wait, 5)
        asyncio.current_task().add_done_callback(done)
        return payload + name

    async def first():
        return await effect("first")

    async def second():
        return await effect("second")

    async def third():
        return await effect("third")

    before = runner.TurnCheckpoint.before_tool_execute

    async def admit(self, ctx, *, call, **kwargs):
        if strict and call.tool_name == "third":
            await asyncio.wait_for(started.wait(), 5)
        return await before(self, ctx, call=call, **kwargs)

    model = apps.get_model("agents", "AgentTurn")
    append = model.append_journal

    def persist(claim, batch, *, opening=None):
        if not failed and (
            (strict and opening and json.loads(batch.items[-1])["title"] == "third")
            or (not strict and not opening and json.loads(batch.items[0]).get("status") == "completed")
        ):
            in_flight.set()
            assert returned.wait(5)
            failed.append(batch)
            if after:
                append(claim, batch, opening=opening)
            raise OperationalError("injected")
        return append(claim, batch, opening=opening)

    monkeypatch.setattr(runner.TurnCheckpoint, "before_tool_execute", admit)
    monkeypatch.setattr(model, "append_journal", persist)
    monkeypatch.setattr(sessions, "TURN_BATCH_MAX_BYTES", 2500)
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 3600)
    monkeypatch.setattr(
        runner, "toolsets_for_session", lambda *args, **kwargs: [FunctionToolset([first, second, third])],
    )
    names = ["first", "second", "third"]
    schema = None
    if phase == "reused-id":
        schema = {"type": "object", "properties": {"reply": {"type": "string"}}, "required": ["reply"]}

        def respond(messages, info):
            if len(messages) == 1:
                return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"reply": 17}, tool_call_id="0")])
            (retry,) = messages[-1].parts
            assert isinstance(retry, ToolReturnPart) and retry.tool_call_id == "0" and retry.outcome == "retried"
            return ModelResponse(parts=[ToolCallPart(name, {}, tool_call_id=str(i)) for i, name in enumerate(names)])

        async def stream(messages, info):
            for index, call in enumerate(respond(messages, info).parts):
                yield {
                    index: DeltaToolCall(
                        name=call.tool_name, json_args=call.args_as_json_str(), tool_call_id=call.tool_call_id
                    )
                }

        provider = FunctionModel(respond, stream_function=stream)
    else:
        provider = TestModel(call_tools=names, custom_output_text="done")
    configure_runtime(monkeypatch, bounded, provider)
    turn = session.post("Parallel returns", output_schema=schema)
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert len(failed) == 1 and sorted(effects) == (["first", "second"] if strict else ["first", "second", "third"])
    assert turn.status == ("failed" if strict else "completed")
    if strict:
        assert turn.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE
    if phase == "reused-id":
        assert [(c.title, c.status, c.raw_output) for c in turn.tool_calls() if c.tool_call_id == "0"] == [
            ("first", "completed", payload + "first")
        ]
    assert sorted(item["rawOutput"] for item in turn.updates if item.get("status") == "completed") == sorted(
        payload + name for name in effects
    )
    assert turn.effective_updates() == turn.updates


def grant_builtin(session, name):
    with system_context(reason="fixtures.load"):
        server = apps.get_model("agents", "MCPServer").objects.builtin(create=True)
        row, _ = apps.get_model("agents", "MCPTool").objects.get_or_create(server=server, name=name)
        session.agent.mcp_tools.add(row)


def stop_on_dispatch(monkeypatch, session, turn):
    dispatch = sessions.TurnExecution.dispatch

    def stop_after_dispatch(execution, admission, **kwargs):
        dispatch(execution, admission, **kwargs)
        session.stop_turns([turn.pk], actor=session.user)

    monkeypatch.setattr(sessions.TurnExecution, "dispatch", stop_after_dispatch)


@pytest.mark.parametrize("stop", [False, True])
def test_real_turn_refuses_a_worker_write(session, monkeypatch, settings, native_writer, stop):
    allow_worker_write(monkeypatch)
    if connection.vendor == "sqlite":
        # An optional audit insert at actor lookup would take the sole writer slot first.
        settings.REBAC_AUDIT_BYPASSES = False
    options, _ = native_writer
    target = ready_agent(session.user, "Specialist")
    target.with_actor(session.user).grant_record_access("editor", session.agent.user)

    def worker():
        with changeset(fresh=True):
            agent = apps.get_model("agents", "Agent").objects.get(pk=target.pk)
            agent.description = "Worker change"
            agent.save(update_fields=["description"])

    options["worker"] = worker
    grant_builtin(session, "probe")
    answers = iter([ToolCallPart("probe", {}), TextPart("done")])
    model = FunctionModel(lambda messages, info: ModelResponse(parts=[next(answers)]))
    configure_runtime(monkeypatch, True, model)
    turn = session.post("Save in a worker")
    if stop:
        stop_on_dispatch(monkeypatch, session, turn)
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    with system_context(reason="tests.turn.worker"):
        target.refresh_from_db()
        assert target.description == ""
        assert not target.history.filter(description="Worker change").exists()
    assert turn.status == ("canceled" if stop else "completed")
    assert turn.tool_progress(actor=session.user) == (("probe", "failed"),)
    assert not turn.has_unknown_effects(turn.effective_updates())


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
    stop_on_dispatch(monkeypatch, session, turn)
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == "canceled", turn.error
    assert [u.get("status") for u in turn.updates] == ["pending", "in_progress", "failed"]
    assert turn.updates[-1]["rawOutput"] == protocol.TOOL_NOT_APPLIED
    assert not apps.get_model("agents", "AgentSession").system_queryset().filter(agent=target).exists()
