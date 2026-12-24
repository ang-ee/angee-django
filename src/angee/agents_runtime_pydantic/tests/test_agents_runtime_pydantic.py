"""Focused contracts for the in-process pydantic-ai runtime adapter."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from anthropic import AsyncAnthropic
from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic_ai import Agent as NativeAgent
from pydantic_ai import DeferredToolRequests, DeferredToolResults, ModelRetry, RunContext, Tool, ToolOutput
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    InstructionBaselinePart,
    InstructionDeltaPart,
    InstructionPart,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    ModelResponsePart,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.output import OutputContext, OutputSpec
from pydantic_ai.toolsets import ApprovalRequiredToolset
from pydantic_ai.toolsets.function import FunctionToolset
from rebac import actor_context, current_actor, system_context

from angee.agents.backends import InferenceDiagnostic
from angee.agents.context import render_current_date, render_view_context
from angee.agents.models import AgentLifecycle, MCPPlacement, RuntimeStatus, SessionStatus, TurnStatus
from angee.agents.protocol import TURN_INTERRUPTED_MESSAGE
from angee.agents.runtimes import ANTHROPIC_OAUTH_CLIENT_HEADERS, ANTHROPIC_OAUTH_SYSTEM_PREAMBLE
from angee.agents.tasks import run_session
from angee.agents.testing.drivers import RecordingSink, freeze_current_date
from angee.agents.testing.drivers import session as session  # noqa: F401
from angee.agents.testing.providers import make_provider
from angee.agents_integrate_anthropic.backend import AnthropicInferenceBackend
from angee.agents_integrate_ollama.backend import OllamaInferenceBackend
from angee.agents_integrate_openai.backend import OpenAIInferenceBackend
from angee.agents_runtime_pydantic import runner as pydantic_runner
from angee.agents_runtime_pydantic.acp import ToolEvents
from angee.agents_runtime_pydantic.runner import PydanticAISessionRunner, SessionOutput, _usage_limits
from angee.agents_runtime_pydantic.tests.drivers import run_prepared
from angee.agents_runtime_pydantic.tests.test_restricted_chat import _chat as restricted_chat
from angee.agents_runtime_pydantic.toolsets import ToolRefused, _MCPCalls, _transport_for
from angee.iam.testing import create_platform_admin
from angee.integrate.credentials import CredentialKind

pytestmark = pytest.mark.django_db(transaction=True)

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
Credential = apps.get_model("integrate", "Credential")
MCPServer = apps.get_model("agents", "MCPServer")


class _Credential:
    """Minimal credential double exercising the public SDK backend seam."""

    def __init__(self, value: str, *, kind: Any = CredentialKind.STATIC_TOKEN) -> None:
        self.value = value
        self.kind = kind
        self.freshened = 0

    def ensure_fresh(self) -> None:
        self.freshened += 1

    def secret_value(self) -> str:
        return self.value


def test_anthropic_model_keeps_override_and_oauth_beta_header(monkeypatch: Any) -> None:
    """Model binding resolves the override before async execution and closes its transport."""

    provider_credential = _Credential("provider-key")
    override = _Credential("agent-oauth", kind=CredentialKind.OAUTH)
    provider = SimpleNamespace(credential=provider_credential, base_url="https://anthropic.example/", config={})
    captured: list[dict[str, Any]] = []
    clients: list[AsyncAnthropic] = []

    def client_class(**kwargs: Any) -> AsyncAnthropic:
        captured.append(kwargs)
        client = AsyncAnthropic(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(AnthropicInferenceBackend, "async_client_class", staticmethod(client_class))
    binding = AnthropicInferenceBackend(provider).model("claude-sonnet-4-6", credential=override)
    assert override.freshened == 1
    assert provider_credential.freshened == 0

    async def inspect_model():
        async with binding as model:
            assert isinstance(model, AnthropicModel)
            http_client = captured[0]["http_client"]
            request = http_client.build_request(
                "POST",
                "https://anthropic.example/v1/messages",
                json={"system": "Follow the user's instructions.", "messages": []},
            )
            for hook in http_client.event_hooks["request"]:
                await hook(request)
            content = b"".join([chunk async for chunk in request.stream])
            assert json.loads(content)["system"] == [
                {"type": "text", "text": ANTHROPIC_OAUTH_SYSTEM_PREAMBLE},
                {"type": "text", "text": "Follow the user's instructions."},
            ]
            assert request.headers["content-length"] == str(len(content))

    async_to_sync(inspect_model)()
    assert len(captured) == 1
    http_client = captured[0].pop("http_client")
    assert http_client.is_closed
    assert clients[0].is_closed()
    assert captured == [
        {
            "auth_token": "agent-oauth",
            "base_url": "https://anthropic.example",
            "default_headers": dict(ANTHROPIC_OAUTH_CLIENT_HEADERS),
        }
    ]


def test_openai_model_keeps_per_agent_static_credential(monkeypatch: Any) -> None:
    """Model binding forwards the explicit agent credential and closes the SDK client."""

    provider_credential = _Credential("provider-key")
    override = _Credential("agent-key")
    provider = SimpleNamespace(credential=provider_credential, base_url="", config={"timeout_seconds": 12})
    captured: list[dict[str, Any]] = []
    clients: list[AsyncOpenAI] = []

    def client_class(**kwargs: Any) -> AsyncOpenAI:
        captured.append(kwargs)
        client = AsyncOpenAI(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(OpenAIInferenceBackend, "async_client_class", staticmethod(client_class))
    binding = OpenAIInferenceBackend(provider).model("gpt-4.1", credential=override)
    assert override.freshened == 1
    assert provider_credential.freshened == 0

    async def inspect_model():
        async with binding as model:
            assert isinstance(model, OpenAIChatModel)

    async_to_sync(inspect_model)()
    assert captured == [{"api_key": "agent-key", "timeout": 12}]
    assert clients[0].is_closed()


def test_backend_binds_ollama_without_a_credential(monkeypatch: Any) -> None:
    """The declared OpenAI protocol builds Ollama with its no-auth endpoint defaults."""

    captured: list[dict[str, Any]] = []
    clients: list[AsyncOpenAI] = []

    def client_class(**kwargs: Any) -> AsyncOpenAI:
        captured.append(kwargs)
        client = AsyncOpenAI(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(OllamaInferenceBackend, "async_client_class", staticmethod(client_class))
    provider = SimpleNamespace(credential=None, base_url="", config={})
    provider.backend = OllamaInferenceBackend(provider)

    async def inspect_model():
        async with provider.backend.model("llama3.2:latest") as model:
            assert isinstance(model, OpenAIChatModel)

    async_to_sync(inspect_model)()

    assert len(captured) == 1
    http_client = captured[0].pop("http_client")
    assert isinstance(http_client, DefaultAsyncHttpxClient)
    assert http_client.trust_env is False
    assert http_client.follow_redirects is False
    assert http_client.is_closed
    assert clients[0].is_closed()
    assert captured == [
        {
            "api_key": "not-required",
            "base_url": "http://localhost:11434/v1",
            "max_retries": 0,
        }
    ]


def test_acp_events_emit_reducer_shapes_and_one_tool_call() -> None:
    """Pydantic stream events map to exactly the shapes reduced by agents/web."""

    call = ToolCallPart(tool_name="read_note", args='{"id":"nte_1"}', tool_call_id="call-1")
    events = [
        PartStartEvent(index=0, part=TextPart("Hello")),
        PartDeltaEvent(index=0, delta=TextPartDelta(" world")),
        PartStartEvent(index=1, part=call),
        FunctionToolCallEvent(call, args_valid=True),
        FunctionToolResultEvent(
            ToolReturnPart(tool_name="read_note", content={"title": "Note"}, tool_call_id="call-1")
        ),
    ]

    project = ToolEvents(None)
    updates = [update for event in events for update in project(event)]

    assert updates == [
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Hello"}},
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": " world"}},
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-1",
            "title": "read_note",
            "status": "pending",
            "rawInput": {"id": "nte_1"},
        },
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-1",
            "status": "completed",
            "rawOutput": {"title": "Note"},
        },
    ]
    assert sum(update["sessionUpdate"] == "tool_call" for update in updates) == 1


@pytest.mark.parametrize("outcome", ["retried", "failed", "denied", "interrupted"])
def test_acp_unsuccessful_tool_results_are_saved_failed(outcome: Any) -> None:
    """Every tool return outcome but success settles the saved call as failed."""

    result = ToolReturnPart(tool_name="read_note", content="Note missing.", tool_call_id="call-1", outcome=outcome)

    assert list(ToolEvents(None)(FunctionToolResultEvent(result))) == [
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-1",
            "status": "failed",
            "rawOutput": "Note missing.",
        }
    ]


def test_acp_unsuccessful_result_keeps_an_explicit_unknown_marker():
    marker = {"angee/outcome": "unknown"}
    result = ToolReturnPart(
        tool_name="change",
        content="Unconfirmed",
        tool_call_id="call",
        outcome="failed",
        metadata=marker,
    )
    (update,) = ToolEvents(None)(FunctionToolResultEvent(result))
    assert update["status"] == "failed" and update["_meta"] == marker


REPLY_SCHEMA = {"type": "object", "properties": {"reply": {"type": "string"}}, "required": ["reply"]}


@pytest.mark.parametrize("schema", [None, REPLY_SCHEMA], ids=["text", "schema"])
def test_runner_subclass_adds_a_capability_and_a_callable_output(
    session: Any,
    monkeypatch: pytest.MonkeyPatch,
    schema: dict[str, Any] | None,
) -> None:
    events: list[str] = []

    class ObserveRequest(AbstractCapability[None]):
        async def prepare_model_request(
            self,
            ctx: RunContext[None],
            request_context: ModelRequestContext,
        ) -> ModelRequestContext:
            events.append("capability")
            return request_context

    def fixed_reply() -> str:
        events.append("output")
        return "Fixed reply"

    class CustomRunner(PydanticAISessionRunner):
        def agent_capabilities(self) -> tuple[AbstractCapability[Any], ...]:
            return (*super().agent_capabilities(), ObserveRequest())

        def agent_output_type(self) -> tuple[OutputSpec[SessionOutput], ...]:
            return (*super().agent_output_type(), ToolOutput(fixed_reply, name="fixed_reply", description="Reply."))

    class Sink(RecordingSink):
        def checkpoint(self) -> None:
            events.append("checkpoint")

    async def choose(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[dict[int, DeltaToolCall]]:
        events.append("model")
        assert info.allow_text_output is (schema is None)
        assert "fixed_reply" in {tool.name for tool in info.output_tools}
        assert len(info.output_tools) == (1 if schema is None else 2)
        yield {0: DeltaToolCall(name="fixed_reply", json_args="{}")}

    turn = session.post("Answer.", output_schema=schema)
    monkeypatch.setattr(session.agent, "inference_model", lambda model: FunctionModel(stream_function=choose))
    monkeypatch.setattr(pydantic_runner, "toolsets_for_session", lambda selected, execution, viewed=None: [])
    saved = Sink()
    outcome = CustomRunner().run_turn(session, turn, deferred_results=[], emit=saved, deadline=monotonic() + 30)

    assert (outcome.kind, outcome.text) == ("completed", "Fixed reply")
    assert events == ["capability", "checkpoint", "model", "output"]
    assert not any("toolCallId" in update for update in saved)


class _RejectDraft(AbstractCapability[None]):
    async def before_output_process(
        self,
        ctx: RunContext[None],
        *,
        output_context: OutputContext,
        output: Any,
    ) -> Any:
        if output == "Unverified draft":
            raise ModelRetry("Choose an acceptable answer.")
        return output


class _ReplyRunner(PydanticAISessionRunner):
    def agent_capabilities(self) -> tuple[AbstractCapability[Any], ...]:
        return (_RejectDraft(),)

    def agent_output_type(self) -> tuple[OutputSpec[SessionOutput], ...]:
        def render_reply() -> str:
            """Render the accepted answer."""
            return "Rendered answer"

        return (*super().agent_output_type(), ToolOutput(render_reply, name="render_reply"))


@pytest.mark.parametrize("schema", [None, REPLY_SCHEMA], ids=["callable", "schema"])
@pytest.mark.parametrize("output_first", [False, True])
def test_buffered_run_publishes_accepted_output_after_function_tools(
    output_first: bool,
    schema: dict[str, Any] | None,
) -> None:
    """Drafts, thoughts and output tools stay private while real function tools report progress."""

    def read_note(id: str) -> dict[str, str]:
        """Read a synthetic note."""

        return {"id": id, "title": "Note"}

    function_call = ToolCallPart("read_note", {"id": "nte_1"}, tool_call_id="read-1")
    answer = {"reply": "Rendered answer"}
    draft: list[ModelResponsePart] = [ThinkingPart("Private draft thought"), TextPart("Unverified draft")]
    if schema is None:
        output_call = ToolCallPart("render_reply", {}, tool_call_id="output-1")
    else:
        draft.append(ToolCallPart("final_result", {"reply": 17}, tool_call_id="draft"))
        output_call = ToolCallPart("final_result", answer, tool_call_id="output-1")
    calls = [output_call, function_call] if output_first else [function_call, output_call]
    responses = iter((ModelResponse(parts=draft), ModelResponse(parts=[TextPart("Intermediate text"), *calls])))
    saved = RecordingSink()
    outcome = async_to_sync(run_prepared)(
        runner_class=_ReplyRunner if schema is None else PydanticAISessionRunner,
        prompt="Read the note.",
        history=[],
        deferred=None,
        instructions="",
        output_schema=schema,
        inference_model=FunctionModel(lambda _messages, _info: next(responses)),
        toolsets=[FunctionToolset([read_note])],
        limits=_usage_limits(bounded=True),
        emit=saved,
        deadline=monotonic() + 30,
        bounded=True,
    )

    assert outcome.kind == "completed"
    if schema is None:
        assert outcome.text == "Rendered answer"
    else:
        assert outcome.output == answer
        assert json.loads(outcome.text) == answer
    assert [item["sessionUpdate"] for item in saved] == [
        "tool_call",
        "tool_call_update",
        "tool_call_update",
        "agent_message_chunk",
    ]
    assert [item["status"] for item in saved[:3]] == ["pending", "in_progress", "completed"]
    assert all(item["toolCallId"] == "read-1" for item in saved[:3])
    assert saved[2]["rawOutput"] == {"id": "nte_1", "title": "Note"}
    assert saved[3]["content"] == {"type": "text", "text": outcome.text}
    retained = ModelMessagesTypeAdapter.validate_python(outcome.replay_state)
    assert any(isinstance(message, ModelResponse) and message.text == "Unverified draft" for message in retained)


@pytest.mark.parametrize(("failure", "error"), [("cleanup", TimeoutError), ("serialization", ValueError)])
def test_buffered_final_waits_for_provider_cleanup_and_serialization(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    error: type[Exception],
) -> None:
    """Tool progress stays live even if completing the turn later fails."""

    def read_note() -> str:
        """Read a synthetic note."""

        return "Note"

    @asynccontextmanager
    async def model():
        yield TestModel(call_tools=["read_note"], custom_output_text="Accepted answer")
        if failure == "cleanup":
            raise error(failure)

    def fail_serialization(_value: Any, **_kwargs: Any) -> Any:
        raise error(failure)

    if failure == "serialization":
        monkeypatch.setattr(ModelMessagesTypeAdapter, "dump_python", fail_serialization)

    saved = RecordingSink()
    with pytest.raises(error, match=failure):
        async_to_sync(run_prepared)(
            prompt="Read the note.",
            history=[],
            deferred=None,
            instructions="",
            inference_model=model(),
            toolsets=[FunctionToolset([read_note])],
            limits=_usage_limits(bounded=True),
            emit=saved,
            deadline=monotonic() + 30,
            bounded=True,
        )

    assert [item["status"] for item in saved] == ["pending", "in_progress", "completed"]


@pytest.mark.parametrize("bounded", [False, True])
def test_output_with_a_skipped_function_never_completes_it(bounded: bool) -> None:
    """Native skipped calls are hidden, and genuine approval requests and decisions remain visible."""

    executed = []

    def read_note() -> str:
        """Read a synthetic note after approval."""

        executed.append("read")
        return "Note"

    saved = RecordingSink()
    run = async_to_sync(run_prepared)

    def turn(
        parts: list[ToolCallPart] | list[TextPart],
        *,
        runner_class: type[PydanticAISessionRunner] = PydanticAISessionRunner,
        prompt: str = "Read the note.",
        output_schema: dict[str, Any] | None = None,
        history: list[ModelMessage] | None = None,
        deferred: DeferredToolResults | None = None,
    ) -> Any:
        saved.clear()

        async def stream(messages, info):
            for index, part in enumerate(parts):
                if isinstance(part, TextPart):
                    yield part.content
                else:
                    yield {
                        index: DeltaToolCall(
                            name=part.tool_name,
                            json_args=part.args_as_json_str(),
                            tool_call_id=part.tool_call_id,
                        )
                    }

        return run(
            runner_class=runner_class,
            prompt=None if deferred is not None else prompt,
            output_schema=output_schema,
            history=history or [],
            deferred=deferred,
            instructions="",
            inference_model=FunctionModel(lambda _messages, _info: ModelResponse(parts=parts), stream_function=stream),
            toolsets=[FunctionToolset([Tool(read_note, requires_approval=True)])],
            limits=_usage_limits(bounded=bounded),
            emit=saved,
            deadline=monotonic() + 30,
            bounded=bounded,
        )

    read = ToolCallPart("read_note", {}, tool_call_id="read-1")
    answer = {"reply": "Rendered answer"}
    complete = turn([ToolCallPart("final_result", answer, tool_call_id="output-1"), read], output_schema=REPLY_SCHEMA)
    assert (complete.kind, complete.output) == ("completed", answer)
    assert not any("toolCallId" in item for item in saved)
    assert executed == []

    rendered = turn([ToolCallPart("render_reply", {}, tool_call_id="output-1"), read], runner_class=_ReplyRunner)
    assert (rendered.kind, rendered.text) == ("completed", "Rendered answer")
    assert not any("toolCallId" in item for item in saved)
    assert executed == []

    pending = turn([read])
    assert pending.kind == "needs_approval"
    assert [request["tool_call_id"] for request in pending.approval_requests] == ["read-1"]
    assert [item["status"] for item in saved] == ["pending"]
    history = ModelMessagesTypeAdapter.validate_python(pending.replay_state)

    if bounded:
        oversized = turn([read], prompt="x" * pydantic_runner.MAX_RESTRICTED_HISTORY_BYTES)
        assert oversized.kind == "failed"
        assert oversized.error == "Deferred tools exceed the replay budget."
        assert not oversized.approval_requests
        assert not oversized.replay_state

    for approved, expected in (
        (False, ["pending", "failed"]),
        (True, ["pending", "in_progress", "completed"]),
    ):
        resumed = turn(
            [TextPart("Resolved")],
            history=history,
            deferred=DeferredToolResults(approvals={"read-1": approved}),
        )
        assert resumed.kind == "completed"
        assert [item["status"] for item in saved[:-1]] == expected
        assert saved[-1]["content"] == {"type": "text", "text": "Resolved"}
        assert executed == (["read"] if approved else [])


def test_buffered_runner_rejects_an_output_outside_its_text_contract() -> None:
    """An extension violating the output type cannot publish a mismatched turn."""

    def render_number() -> int:
        return 17

    class InvalidRunner(PydanticAISessionRunner):
        def agent_output_type(self) -> tuple[OutputSpec[SessionOutput], ...]:
            unsupported = ToolOutput(render_number, name="render_number")
            return (*super().agent_output_type(), cast(OutputSpec[SessionOutput], unsupported))

    saved = RecordingSink()
    with pytest.raises(TypeError, match="session output must be text, an object or a deferred tool request"):
        async_to_sync(run_prepared)(
            runner_class=InvalidRunner,
            prompt="Answer.",
            history=[],
            deferred=None,
            instructions="",
            inference_model=FunctionModel(
                lambda _messages, _info: ModelResponse(parts=[ToolCallPart("render_number", {})])
            ),
            toolsets=[],
            limits=_usage_limits(bounded=True),
            emit=saved,
            deadline=monotonic() + 30,
            bounded=True,
        )
    assert saved == []


def test_buffered_runner_rejects_an_answer_outside_its_schema() -> None:
    """An invalid structured answer can never become a published reply."""

    saved = RecordingSink()
    outcome = async_to_sync(run_prepared)(
        prompt="Answer.",
        history=[],
        deferred=None,
        instructions="",
        output_schema=REPLY_SCHEMA,
        inference_model=FunctionModel(
            lambda _messages, _info: ModelResponse(parts=[ToolCallPart("final_result", {"reply": 17})])
        ),
        toolsets=[],
        limits=_usage_limits(bounded=True),
        emit=saved,
        deadline=monotonic() + 30,
        bounded=True,
    )
    assert outcome.kind == "failed"
    assert saved == []


@pytest.mark.parametrize("protected", [False, True])
def test_retried_tool_call_of_a_real_turn_is_saved_failed(db: Any, protected: bool) -> None:
    """A tool raising ``ToolRefused`` is saved failed and its successful retry completed."""

    del db
    attempts: list[str] = []

    async def retry_probe(value: str = "a") -> str:
        attempts.append(value)
        if len(attempts) == 1:
            raise ToolRefused("Probe temporarily unavailable.")
        return "Retry succeeded."

    async def companion_probe(value: str = "a") -> str:
        return "Companion succeeded."

    saved = RecordingSink()
    outcome = async_to_sync(run_prepared)(
        prompt="Run both probes.",
        history=[],
        deferred=None,
        instructions="",
        inference_model=TestModel(call_tools=["retry_probe", "companion_probe"], custom_output_text="done"),
        toolsets=[FunctionToolset([retry_probe, companion_probe])],
        limits=_usage_limits(),
        emit=saved,
        deadline=monotonic() + 30,
        bounded=protected,
    )

    assert (outcome.kind, len(attempts)) == ("completed", 2)
    assert [(call.title, call.status) for call in AgentTurn(updates=saved).tool_calls()] == [
        ("retry_probe", "failed"),
        ("companion_probe", "completed"),
        ("retry_probe", "completed"),
    ]


@pytest.mark.parametrize("protected", [False, True])
def test_exhausted_tool_retry_settles_the_final_call_failed(db: Any, protected: bool) -> None:
    """The retry-limit exception cannot leave its last persisted call in progress."""

    del db
    attempts = 0

    async def retry_probe() -> str:
        nonlocal attempts
        attempts += 1
        raise ToolRefused("Public probe refusal.")

    saved = RecordingSink()
    outcome = async_to_sync(run_prepared)(
        prompt="Run the probe.",
        history=[],
        deferred=None,
        instructions="",
        inference_model=TestModel(call_tools=["retry_probe"], custom_output_text="unreachable"),
        toolsets=[FunctionToolset([retry_probe])],
        limits=_usage_limits(),
        emit=saved,
        deadline=monotonic() + 30,
        bounded=protected,
    )

    assert (outcome.kind, attempts) == ("failed", 2)
    assert [(call.title, call.status, call.raw_output) for call in AgentTurn(updates=saved).tool_calls()] == [
        ("retry_probe", "failed", "Public probe refusal."),
        ("retry_probe", "failed", "Public probe refusal."),
    ]


@pytest.mark.parametrize(
    ("kind", "material", "authorization"),
    [
        pytest.param(CredentialKind.STATIC_TOKEN, {"api_key": "agent-bearer"}, "Bearer agent-bearer", id="bearer"),
        pytest.param(
            CredentialKind.BASIC_AUTH,
            {"username": "agent", "password": "pass"},
            f"Basic {base64.b64encode(b'agent:pass').decode()}",
            id="basic-auth",
        ),
    ],
)
def test_external_mcp_transport_sends_the_same_authorization_as_the_provisioned_config(
    kind: str,
    material: dict[str, str],
    authorization: str,
) -> None:
    """The in-process transport and the provisioned ``.mcp.json`` send one server-owned header."""

    owner = create_platform_admin(f"mcp-transport-{kind}")
    with system_context(reason="test.mcp.transport"):
        credential = Credential.objects.create_local_credential(owner, kind=kind, name="mcp", material=material)
        server = MCPServer.objects.create(name="external", url="http://angee.test/mcp", credential=credential)
        agent = Agent.objects.create(name="MCP transport agent", owner=owner)
        agent.mcp_servers.add(server)
        provisioned = agent.mcp_secrets()[agent.mcp_secret_name(server)]
        rendered = agent.mcp_config()["mcpServers"]["external"]["headers"]
        transport = _transport_for(server, agent, _MCPCalls(str(server.sqid)))

    assert transport.url == "http://angee.test/mcp"
    assert transport.headers == {"Authorization": authorization}
    assert provisioned == authorization
    assert rendered == {"Authorization": f"${{{agent.mcp_authorization_env(server)}}}"}


def test_internal_mcp_transport_sends_the_per_agent_bearer() -> None:
    """A non-builtin internal server receives the agent's derived bearer in process, never the raw key."""

    owner = create_platform_admin("mcp-transport-internal")
    key = "k" * 40
    with system_context(reason="test.mcp.transport.internal"):
        credential = Credential.objects.create_local_credential(
            owner, kind=CredentialKind.STATIC_TOKEN, name="internal-key", material={"api_key": key}
        )
        server = MCPServer(
            name="internal", url="http://internal.test/mcp", credential=credential, placement=MCPPlacement.INTERNAL
        )
        server.full_clean()
        server.save()
        agent = Agent.objects.create(name="Internal transport agent", owner=owner)
        agent.mcp_servers.add(server)
        transport = _transport_for(server, agent, _MCPCalls(str(server.sqid)))
        provisioned = agent.mcp_secrets()[agent.mcp_secret_name(server)]
        bearer = server.bearer_for(agent)

    assert server.builtin == ""
    assert transport.headers == {"Authorization": f"Bearer {bearer}"}
    assert provisioned == transport.headers["Authorization"]
    assert bearer.startswith(f"{agent.sqid}.") and key not in bearer


def test_usage_limits_allow_a_multi_request_tool_turn(db: Any) -> None:
    """A tool turn may make multiple model requests without per-turn token limits."""

    del db
    calls: list[int] = []

    async def lookup(value: int = 1) -> dict[str, int]:
        calls.append(value)
        return {"value": value}

    limits = _usage_limits()
    outcome = async_to_sync(run_prepared)(
        prompt="Use the lookup tool.",
        history=[],
        deferred=None,
        instructions="",
        inference_model=TestModel(call_tools=["lookup"], custom_output_text="done"),
        toolsets=[FunctionToolset([lookup])],
        limits=limits,
        emit=RecordingSink(),
        deadline=monotonic() + 30,
    )

    assert limits.request_limit == 50
    assert limits.input_tokens_limit is None
    assert limits.output_tokens_limit is None
    assert limits.total_tokens_limit is None
    assert calls == [1]
    assert outcome.kind == "completed"
    assert outcome.text == "done"
    assert outcome.usage["requests"] == 2
    assert not isinstance(outcome.replay_state, DeferredToolRequests)


def test_view_context_persists_in_native_history_at_its_turn(
    capture_tasks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A consumed view attachment remains in history; a later view follows it."""

    del capture_tasks
    owner = get_user_model().objects.create_user(username="context-history-owner")
    with system_context(reason="test context history agent"):
        agent = Agent.objects.create(
            name="Context history agent",
            owner=owner,
            runtime_class="pydantic",
            instructions="Answer the user's question.",
            lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING,
        )
        principal = agent.principal_subject()
    with actor_context(principal):
        assert not Agent.objects.filter(pk=agent.pk).exists()
    requests: list[list[ModelMessage]] = []
    request_stream = TestModel.request_stream

    @asynccontextmanager
    async def inspect_request(
        model: TestModel,
        messages: list[ModelMessage],
        *args: Any,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        assert current_actor() == principal
        requests.append(deepcopy(messages))
        async with request_stream(model, messages, *args, **kwargs) as response:
            yield response

    monkeypatch.setattr(TestModel, "request_stream", inspect_request)
    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: TestModel(custom_output_text="Reply"))
    monkeypatch.setattr(pydantic_runner, "toolsets_for_session", lambda selected, execution, viewed=None: [])
    freeze_current_date(datetime(2026, 12, 24, 9, 30, tzinfo=UTC), monkeypatch)
    today = render_current_date()
    contexts = [
        {"kind": "record", "type": "agents/agent", "sqid": str(agent.sqid)},
        {},
        {"kind": "list", "type": "agents/agent", "params": {"search": "Another view"}},
    ]
    prompts = ["First question", "Follow up", "Another question"]
    with actor_context(owner):
        session = AgentSession.objects.start(
            agent,
            user=owner,
            context={"kind": "list", "type": "agents/agent", "params": {"search": "Session origin"}},
        )
        expected: list[str | list[str]] = []
        for index, (prompt, context) in enumerate(zip(prompts, contexts, strict=True)):
            block = render_view_context(None, context)
            if block:
                assert agent.name not in block
            expected.append([block, prompt] if block else prompt)
            turn = session.post(prompt, context=context)
            run_session.run(session.pk)
            turn.refresh_from_db()
            session.refresh_from_db()

            assert turn.status == TurnStatus.COMPLETED
            assert turn.prompt == prompt
            assert session.title == prompts[0]
            assert len(requests) == index + 1
            sent = [message for message in requests[index] if isinstance(message, ModelRequest)]
            assert [
                part.content for message in sent for part in message.parts if isinstance(part, UserPromptPart)
            ] == expected
            assert all(
                message.instructions is not None
                and message.instructions.startswith(f"{agent.instructions}\n\n")
                and today in message.instructions
                and "<system_context>" not in message.instructions
                for message in sent
            )
            retained = ModelMessagesTypeAdapter.validate_python(session.replay_state)
            assert [
                part.content
                for message in retained
                if isinstance(message, ModelRequest)
                for part in message.parts
                if isinstance(part, UserPromptPart)
            ] == expected


def test_each_run_states_its_current_date_as_an_instruction_only(
    capture_tasks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    """Every run states today's date, in the active zone or the project's, without changing the prefix.

    The first request records the date in an instruction baseline and a new date in an
    instruction delta; no user prompt part holds it.
    """

    del capture_tasks
    settings.TIME_ZONE = "Europe/Brussels"
    owner = get_user_model().objects.create_user(username="current-date-owner")
    with system_context(reason="test current date agent"):
        agent = Agent.objects.create(
            name="Current date agent",
            owner=owner,
            runtime_class="pydantic",
            instructions="Answer the user's question.",
            lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING,
        )
    sent: list[tuple[str | None, list[Any]]] = []

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        sent.append((info.instructions, list(messages[-1].parts)))
        yield "Reply"

    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: FunctionModel(stream_function=respond))
    monkeypatch.setattr(pydantic_runner, "toolsets_for_session", lambda selected, execution, viewed=None: [])
    prompts = ["Which tasks are due this month?", "And which are overdue?", "What is due this week?"]
    with actor_context(owner):
        session = AgentSession.objects.start(agent, user=owner, context={})
        # New Year's Eve in UTC is already January in the project's zone.
        freeze_current_date(datetime(2026, 12, 31, 23, 30, tzinfo=UTC), monkeypatch)
        turns = [session.post(prompts[0])]
        run_session.run(session.pk)
        freeze_current_date(datetime(2027, 1, 1, 18, 0, tzinfo=UTC), monkeypatch)
        turns.append(session.post(prompts[1]))
        run_session.run(session.pk)
        # A zone the caller activated wins over the project's.
        freeze_current_date(datetime(2027, 1, 4, 8, 15, tzinfo=UTC), monkeypatch)
        with timezone.override("America/New_York"):
            turns.append(session.post(prompts[2]))
            run_session.run(session.pk)
        for turn in turns:
            turn.refresh_from_db()
        session.refresh_from_db()

    relative = "Resolve relative dates such as today, this month or overdue from it."
    friday = f"Current date: Friday, 2027-01-01, Europe/Brussels (UTC+01:00). {relative}"
    monday = f"Current date: Monday, 2027-01-04, America/New_York (UTC-05:00). {relative}"
    assert [turn.status for turn in turns] == [TurnStatus.COMPLETED] * 3
    assert [turn.prompt for turn in turns] == prompts
    # Every request is sent one prefix: the day the conversation began on.
    prefixes = {instructions for instructions, _parts in sent}
    assert len(sent) == 3 and len(prefixes) == 1
    [prefix] = prefixes
    assert prefix is not None and prefix.startswith("Answer the user's question.") and friday in prefix
    # Only the request on the new day carries the new date, after its prompt.
    assert [monday in str(parts) for _instructions, parts in sent] == [False, False, True]
    retained = [
        message for message in ModelMessagesTypeAdapter.validate_python(session.replay_state)
        if isinstance(message, ModelRequest)
    ]
    parts = [part for message in retained for part in message.parts]
    # The stored user prompts are exactly what was posted.
    assert [part.content for part in parts if isinstance(part, UserPromptPart)] == prompts
    baselines = [part for part in parts if isinstance(part, InstructionBaselinePart)]
    assert [
        [block.content for block in baseline.instructions if isinstance(block, InstructionPart)]
        for baseline in baselines
    ] == [[friday]]
    deltas = [part for part in parts if isinstance(part, InstructionDeltaPart)]
    assert [(str(delta.id), delta.content) for delta in deltas] == [("agent:current_date", monday)]


@pytest.mark.parametrize(
    ("poster_kind", "poster_can_read"),
    [("owner", True), ("owner", False), ("admin", True), ("deleted_contributor", True)],
)
def test_view_identity_and_agent_tool_access_are_independent(
    capture_tasks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    poster_kind: str,
    poster_can_read: bool,
) -> None:
    """View context discloses identity only and tools use the service principal."""

    del capture_tasks
    owner = get_user_model().objects.create_user(username="render-owner")
    stranger = get_user_model().objects.create_user(username="record-owner")
    poster = owner
    if poster_kind == "admin":
        poster = create_platform_admin("render-admin")
    elif poster_kind == "deleted_contributor":
        poster = get_user_model().objects.create_user(username="render-contributor")
    with system_context(reason="test view context actors"):
        agent = Agent.objects.create(
            name="Rendering agent",
            owner=owner,
            runtime_class="pydantic",
            lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING,
        )
        principal = agent.principal_subject()
        record = Agent.objects.create(
            name="Attached record contents",
            owner=poster if poster_kind != "admin" and poster_can_read else stranger,
        )
        if not poster_can_read:
            record.system_grant_record_access("viewer", principal)
    with actor_context(poster):
        assert Agent.objects.filter(pk=record.pk).exists() == poster_can_read
    with actor_context(owner):
        if poster_kind == "admin":
            assert not Agent.objects.filter(pk=record.pk).exists()
        session = AgentSession.objects.start(agent, user=owner, context={})
        if poster_kind == "deleted_contributor":
            session.grant_record_access("commenter", poster)
        turn = session.post(
            "Read the attached record.",
            context={"kind": "record", "type": "agents/agent", "sqid": str(record.sqid)},
            actor=poster,
        )
    assert turn.created_by_id == poster.pk
    if poster_kind == "deleted_contributor":
        with system_context(reason="test contributor leaves attributed history"):
            poster.delete()
    calls: list[tuple[Any, list[str]]] = []

    def read_record() -> list[str]:
        rows = list(Agent.objects.filter(pk=record.pk).values_list("name", flat=True))
        calls.append((current_actor(), rows))
        return rows

    async def read_attached_record() -> list[str]:
        """Read the attached record with the tool caller's permissions."""
        return await sync_to_async(read_record, thread_sensitive=True)()

    def inference_model(_agent: Any, _model: Any) -> TestModel:
        assert current_actor() == principal
        return TestModel(call_tools=["read_attached_record"], custom_output_text="Reply")

    def toolsets(selected: Any, execution: Any, viewed: Any = None) -> list[FunctionToolset]:
        assert current_actor() == principal
        return [FunctionToolset([read_attached_record])]

    monkeypatch.setattr(Agent, "inference_model", inference_model)
    monkeypatch.setattr(pydantic_runner, "toolsets_for_session", toolsets)
    prior_actor = current_actor()
    run_session.run(session.pk)
    assert current_actor() == prior_actor
    turn = AgentTurn.objects.with_actor(principal).get(pk=turn.pk)
    session = AgentSession.objects.with_actor(principal).get(pk=session.pk)
    assert turn.status == TurnStatus.COMPLETED
    assert turn.created_by_id == (None if poster_kind == "deleted_contributor" else poster.pk)
    assert calls == [(principal, [] if poster_can_read else [record.name])]
    retained = ModelMessagesTypeAdapter.validate_python(session.replay_state)
    prompts = [
        part.content
        for message in retained
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart)
    ]
    assert len(prompts) == 1
    block, text = prompts[0]
    assert text == turn.prompt
    assert str(record.sqid) in block
    assert record.name not in block


def test_stream_sink_can_stop_the_native_model_loop() -> None:
    """The orchestration sink's stop exception reaches its caller unchanged."""

    stopped = RuntimeError("Stop requested.")

    class Stop(RecordingSink):
        def __call__(self, update: dict[str, Any]) -> None:
            raise stopped

    with pytest.raises(RuntimeError) as raised:
        async_to_sync(run_prepared)(
            prompt="Return a streamed reply.",
            history=[],
            deferred=None,
            instructions="",
            inference_model=TestModel(custom_output_text="A streamed reply."),
            toolsets=[],
            limits=_usage_limits(),
            emit=Stop(),
            deadline=monotonic() + 30,
        )

    assert raised.value is stopped


@pytest.mark.parametrize("bounded", [False, True])
def test_native_tool_timeout_reaches_the_turn_owner(bounded: bool) -> None:
    provider = apps.get_model("agents", "InferenceProvider")(backend_class="manual")
    catalogue_model = apps.get_model("agents", "InferenceModel")(provider=provider, name="tool-timeout")
    timeout = TimeoutError("Tool deadline elapsed.")

    async def read_note() -> str:
        """Read a note from a tool."""

        raise timeout

    with pytest.raises(TimeoutError) as raised:
        async_to_sync(run_prepared)(
            prompt="Read the note.",
            history=[],
            deferred=None,
            instructions="",
            inference_model=TestModel(call_tools=["read_note"]),
            catalogue_model=catalogue_model,
            toolsets=[FunctionToolset([read_note])],
            limits=_usage_limits(),
            emit=RecordingSink(),
            deadline=monotonic() + 30,
            bounded=bounded,
        )
    assert raised.value is timeout


def test_unsupported_approval_does_not_poison_native_model_history(
    capture_tasks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del capture_tasks
    owner = get_user_model().objects.create_user(username="native-session-owner")
    with system_context(reason="test native agent session seed"):
        agent = Agent.objects.create(
            name="Native session agent",
            owner=owner,
            runtime_class="pydantic",
            lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING,
        )
    calls: list[str] = []

    def read_document() -> str:
        """Read a document after approval."""
        calls.append("read")
        return "Document"

    monkeypatch.setattr(
        pydantic_runner,
        "toolsets_for_session",
        lambda selected, execution, viewed=None: [ApprovalRequiredToolset(FunctionToolset([read_document]))],
    )
    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: TestModel(call_tools=["read_document"]))
    with actor_context(owner):
        session = AgentSession.objects.start(agent, user=owner, context={})
        prior_replay = session.replay_state
        approval = session.post("Read the document")
        run_session.run(session.pk)
        approval.refresh_from_db()
        session.refresh_from_db()
        assert approval.error == "Tool approvals are not available yet."
        assert session.replay_state == prior_replay
        assert calls == []

        monkeypatch.setattr(
            Agent,
            "inference_model",
            lambda _agent, _model: TestModel(call_tools=[], custom_output_text="After"),
        )
        continued = session.post("Continue without the tool")
        run_session.run(session.pk)
        continued.refresh_from_db()
        session.refresh_from_db()
        assert continued.status == TurnStatus.COMPLETED
        assert continued.text == "After"
        assert session.status == SessionStatus.IDLE


@pytest.mark.parametrize("bounded", [False, True])
def test_native_thinking_only_output_limit_uses_safe_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
    bounded: bool,
) -> None:
    """A length finish with only reasoning settles once with the shared diagnostic."""

    provider = make_provider("output-limit", backend_class="openai", material={"api_key": "private key"})
    catalogue_model = apps.get_model("agents", "InferenceModel")(provider=provider, name="gpt-4.1")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        response = {"id": "completion", "created": 0, "model": "gpt-4.1"}
        reasoning = {"role": "assistant", "reasoning_content": "Private provider reasoning"}
        if bounded:
            return httpx.Response(
                200,
                json={
                    **response,
                    "object": "chat.completion",
                    "choices": [{"index": 0, "finish_reason": "length", "message": reasoning}],
                },
            )
        chunks = [
            {
                **response,
                "object": "chat.completion.chunk",
                "choices": [
                    {"index": 0, "delta": reasoning, "finish_reason": None},
                ],
            },
            {
                **response,
                "object": "chat.completion.chunk",
                "choices": [
                    {"index": 0, "delta": {}, "finish_reason": "length"},
                ],
            },
        ]
        events = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return httpx.Response(200, text=f"{events}data: [DONE]\n\n")

    def client_class(**kwargs: Any) -> AsyncOpenAI:
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(OpenAIInferenceBackend, "async_client_class", staticmethod(client_class))
    with system_context(reason="test selected inference deployment output limit"):
        inference_model = catalogue_model.bind()
    outcome = async_to_sync(run_prepared)(
        prompt="Answer.",
        history=[],
        deferred=None,
        instructions="",
        inference_model=inference_model,
        catalogue_model=catalogue_model,
        toolsets=[],
        limits=_usage_limits(),
        emit=RecordingSink(),
        deadline=monotonic() + 30,
        bounded=bounded,
    )
    assert outcome.kind == "failed"
    assert outcome.error == InferenceDiagnostic.OUTPUT_LIMIT.message
    assert not outcome.replay_state and not outcome.text
    assert len(requests) == 1


@pytest.mark.parametrize("expires", [False, True])
def test_stream_cancellation_and_deadline_close_sdk_client(monkeypatch: Any, expires: bool) -> None:
    """Cancellation and the task deadline close a waiting native SDK transport."""

    clients: list[AsyncOpenAI] = []

    async def cancel_request() -> None:
        request_started = asyncio.Event()
        pending = asyncio.Event()

        async def respond(request: httpx.Request) -> httpx.Response:
            assert request.url.path.endswith("/chat/completions")
            request_started.set()
            await pending.wait()
            raise AssertionError("The test must cancel the pending model request.")

        def client_class(**kwargs: Any) -> AsyncOpenAI:
            client = AsyncOpenAI(
                **kwargs,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
                max_retries=0,
            )
            clients.append(client)
            return client

        monkeypatch.setattr(OpenAIInferenceBackend, "async_client_class", staticmethod(client_class))
        provider = SimpleNamespace(
            credential=_Credential("test-key"), base_url="https://provider.invalid/v1", config={}
        )
        task = asyncio.create_task(
            run_prepared(
                prompt="Keep the request pending.",
                history=[],
                deferred=None,
                instructions="",
                inference_model=OpenAIInferenceBackend(provider).model("gpt-4.1"),
                toolsets=[],
                limits=_usage_limits(),
                emit=RecordingSink(),
                deadline=monotonic() + (0.2 if expires else 30),
            )
        )
        try:
            await asyncio.wait_for(request_started.wait(), timeout=5)
            if expires:
                with pytest.raises(TimeoutError):
                    await task
        finally:
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert len(clients) == 1 and clients[0].is_closed()

    async_to_sync(cancel_request)()


def test_a_turn_posted_with_an_output_schema_ends_with_a_matching_object(
    capture_tasks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-matching answer is asked again with the reason; the turn keeps the object and shows it as JSON."""

    del capture_tasks
    owner = get_user_model().objects.create_user(username="structured-turn-owner")
    with system_context(reason="test structured turn agent"):
        agent = Agent.objects.create(
            name="Structured agent",
            owner=owner,
            runtime_class="pydantic",
            instructions="Answer.",
            lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING,
        )
    schema = {
        "type": "object",
        "properties": {"markdown": {"type": "string"}},
        "required": ["markdown"],
        "additionalProperties": False,
    }
    answers = iter([{"text": "chatter"}, {"markdown": "# Page"}])
    asked: list[list[str]] = []

    async def answer(messages: list[ModelMessage], info: Any) -> AsyncIterator[dict[int, DeltaToolCall]]:
        asked.append([tool.name for tool in info.output_tools])
        yield {0: DeltaToolCall(name=info.output_tools[0].name, json_args=json.dumps(next(answers)))}

    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: FunctionModel(stream_function=answer))
    monkeypatch.setattr(pydantic_runner, "toolsets_for_session", lambda selected, execution, viewed=None: [])
    with actor_context(owner):
        session = AgentSession.objects.start(agent, user=owner, context={})
        turn = session.post("Write the page.", output_schema=schema)
        run_session.run(session.pk)
        turn.refresh_from_db()

    assert turn.status == TurnStatus.COMPLETED
    assert len(asked) == 2  # the first answer missed `markdown` and was asked again
    assert turn.output_schema == schema
    assert turn.output == {"markdown": "# Page"}
    assert json.loads(turn.text) == {"markdown": "# Page"}


def test_a_post_refuses_an_output_schema_that_is_not_an_object(capture_tasks: list[Any]) -> None:
    del capture_tasks
    owner = get_user_model().objects.create_user(username="structured-refusal-owner")
    with system_context(reason="test structured refusal agent"):
        agent = Agent.objects.create(
            name="Refusing agent",
            owner=owner,
            runtime_class="pydantic",
            instructions="Answer.",
            lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING,
        )
    with actor_context(owner):
        session = AgentSession.objects.start(agent, user=owner, context={})
        with pytest.raises(ValidationError):
            session.post("Write.", output_schema={"type": "string"})


@pytest.mark.parametrize("bounded", [False, True], ids=["streaming", "buffered"])
def test_usage_survives_cancellation_at_iterator_exit(
    bounded: bool,
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    capture_tasks: list[Any],
) -> None:
    """Cancel the native context after its final result, before the runner returns."""
    method = "iter" if bounded else "run_stream_events"
    native = getattr(NativeAgent, method)

    @asynccontextmanager
    async def interrupted(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async with native(*args, **kwargs) as stream:
            yield stream
            raise asyncio.CancelledError

    async def answer(messages: list[ModelMessage], info: Any) -> AsyncIterator[str]:
        yield "Ready"

    model = FunctionModel(lambda *_: ModelResponse(parts=[TextPart("Ready")]), stream_function=answer)
    monkeypatch.setattr(NativeAgent, method, interrupted)
    sink = RecordingSink()
    with pytest.raises(asyncio.CancelledError):
        async_to_sync(run_prepared)(
            prompt="Reply",
            history=[],
            deferred=None,
            instructions="",
            inference_model=model,
            toolsets=[],
            limits=_usage_limits(bounded=bounded),
            emit=sink,
            bounded=bounded,
            deadline=monotonic() + 30,
        )
    assert sink.usage["requests"] == 1
    owner = get_user_model().objects.create_user(username="interrupted-owner")
    if bounded:
        agent, _ = restricted_chat(settings, owner=owner)
    else:
        with system_context(reason="fixtures.load"):
            agent = Agent.objects.create(
                name="Interrupted agent",
                owner=owner,
                runtime_class="pydantic",
                instructions="Answer.",
                lifecycle=AgentLifecycle.READY,
                runtime_status=RuntimeStatus.RUNNING,
            )
    monkeypatch.setattr(Agent, "inference_model", lambda *_: model)
    monkeypatch.setattr(pydantic_runner, "toolsets_for_session", lambda selected, execution, viewed=None: [])
    with actor_context(owner):
        session = AgentSession.objects.start(agent, user=owner, context={})
        turn = session.post("Reply")
        run_session.run(session.pk, turn_id=turn.pk)
        turn.refresh_from_db()
        session.refresh_from_db()
    assert turn.status == TurnStatus.FAILED and turn.error == TURN_INTERRUPTED_MESSAGE
    assert session.usage == turn.usage
    assert turn.usage["requests"] == sink.usage["requests"]
