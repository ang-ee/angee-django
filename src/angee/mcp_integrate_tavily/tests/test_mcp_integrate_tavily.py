"""Tavily search stays registered, bounded, and behind the shared HTTP owner."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.tools import Tool
from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.profiles import ModelProfile
from rebac import system_context

from angee.agents import models as agent_models
from angee.agents.models import AgentLifecycle, RuntimeStatus, TurnStatus
from angee.agents.tasks import run_session
from angee.integrate.testing.http import mock_transport, request_fields
from angee.mcp.graphql import ACTOR_EXECUTION_META, require_actor_tool
from angee.mcp.server import tool_registrar
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG
from angee.mcp_integrate_tavily.mcp_tools import (
    EXTRACT_MAX_LENGTH,
    QUERY_MAX_LENGTH,
    REQUEST_TIMEOUT_SECONDS,
    RESPONSE_MAX_BYTES,
    RESULT_COUNT,
    TAVILY_SEARCH_ENDPOINT,
    TITLE_MAX_LENGTH,
    URL_MAX_LENGTH,
    register,
    web_search,
)
from angee.workflows_agents.steps import GroundingPolicy

API_KEY = "tavily-test-secret"
Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")
User = get_user_model()


def _tool(server: FastMCP) -> Tool:
    tools = asyncio.run(server.list_tools(run_middleware=False))
    return next(tool for tool in tools if tool.name == "web_search")


def _registry() -> FastMCP:
    server = FastMCP(name="tavily-search-test")
    register(server)
    return server


def test_registrar_declares_actor_safe_open_world_search() -> None:
    """Discovery keeps the tool present and marks only its intended shortcut tag."""

    assert tool_registrar(apps.get_app_config("mcp_integrate_tavily")) is register
    tool = _tool(_registry())

    assert tool.name == "web_search"
    assert tool.parameters["properties"]["query"]["maxLength"] == QUERY_MAX_LENGTH
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.openWorldHint is True
    assert tool.meta == ACTOR_EXECUTION_META
    assert tool.tags == {ALWAYS_LOADED_TOOL_TAG}
    assert require_actor_tool(tool) is True
    assert "untrusted third-party text" in tool.description


def test_search_projects_bounded_results_and_sends_only_the_fixed_request(settings: Any) -> None:
    """Provider extras and invalid URLs never cross the tool boundary."""

    settings.ANGEE_TAVILY_API_KEY = API_KEY
    long_extract = "x" * (EXTRACT_MAX_LENGTH + 20)
    provider_results = [
        {
            "title": "Drop me",
            "url": "javascript:alert(1)",
            "content": "unsafe",
            "raw_content": "private raw page",
            "favicon": "https://bad.example/icon.png",
        },
        {"title": None, "url": "https://example.com/no-title", "content": "drop"},
        {"title": "No content", "url": "https://example.com/no-content", "content": None},
        {"title": "Long URL", "url": "https://example.com/" + "x" * URL_MAX_LENGTH, "content": "drop"},
        *(
            {
                "title": "T" * (TITLE_MAX_LENGTH + 20) if index == 0 else f"Result\0 {index}",
                "url": "HTTPS://example.com/0" if index == 0 else f"https://example.com/{index}",
                "content": long_extract if index == 0 else f"Extract\0 {index}",
                "score": 0.9,
                "raw_content": "must not pass",
                "images": ["must not pass"],
            }
            for index in range(RESULT_COUNT + 1)
        ),
    ]
    answer = {
        "query": "provider echo",
        "answer": "must not pass",
        "images": ["must not pass"],
        "follow_up_questions": ["must not pass"],
        "response_time": 0.1,
        "request_id": "must not pass",
        "results": provider_results,
    }

    with mock_transport(lambda request: httpx2.Response(200, json=answer)) as requests:
        results = web_search("bounded search")

    assert len(results) == RESULT_COUNT
    assert results[0].title == "T" * TITLE_MAX_LENGTH
    assert results[0].url == "https://example.com/0"
    assert results[0].extract == long_extract[:EXTRACT_MAX_LENGTH]
    assert results[1].title == "Result 1"
    assert results[1].extract == "Extract 1"
    assert all("\0" not in field for result in results for field in result.model_dump().values())
    assert all(set(result.model_dump()) == {"title", "url", "extract"} for result in results)
    assert len(requests) == 1
    request = requests[0]
    assert (request.method, str(request.url)) == ("POST", TAVILY_SEARCH_ENDPOINT)
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["accept-encoding"] == "identity"
    assert request.extensions["allow_private"] is False
    assert request.extensions["timeout"] == dict.fromkeys(
        ("connect", "read", "write", "pool"), REQUEST_TIMEOUT_SECONDS,
    )
    assert request_fields(request) == {
        "query": "bounded search",
        "search_depth": "basic",
        "topic": "general",
        "max_results": RESULT_COUNT,
        "auto_parameters": False,
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
        "include_image_descriptions": False,
        "include_favicon": False,
        "include_published_date": False,
        "include_usage": False,
        "include_domains": [],
        "exclude_domains": [],
    }


def test_missing_key_refuses_without_hiding_the_registered_tool(settings: Any) -> None:
    settings.ANGEE_TAVILY_API_KEY = ""

    with mock_transport(lambda request: pytest.fail(f"unexpected request: {request.url}")) as requests:
        with pytest.raises(ToolError, match="not configured"):
            web_search("anything")

    assert requests == []
    assert _tool(_registry()).name == "web_search"


def test_provider_failure_uses_only_public_http_facts(settings: Any) -> None:
    settings.ANGEE_TAVILY_API_KEY = API_KEY
    provider_text = f"provider detail containing {API_KEY}"

    with mock_transport(lambda request: httpx2.Response(401, json={"detail": provider_text})):
        with pytest.raises(ToolError) as raised:
            web_search("anything")

    message = str(raised.value)
    assert message == "Web search refused the request (HTTP 401)."
    assert API_KEY not in message
    assert provider_text not in message


def test_oversized_provider_response_is_refused_at_the_http_boundary(settings: Any) -> None:
    settings.ANGEE_TAVILY_API_KEY = API_KEY

    with mock_transport(lambda request: httpx2.Response(200, content=b" " * (RESPONSE_MAX_BYTES + 1))):
        with pytest.raises(ToolError, match="oversized response") as raised:
            web_search("anything")

    assert API_KEY not in str(raised.value)


def test_empty_or_unusable_results_refuse_grounding(settings: Any) -> None:
    settings.ANGEE_TAVILY_API_KEY = API_KEY

    for results in ([], [{"title": "Bad", "url": "file:///etc/passwd", "content": "no"}]):
        with mock_transport(lambda request, results=results: httpx2.Response(200, json={"results": results})):
            with pytest.raises(ToolError, match="no usable results"):
                web_search("anything")


def test_query_schema_and_url_guard_refuse_before_network(settings: Any) -> None:
    settings.ANGEE_TAVILY_API_KEY = API_KEY
    tool = _tool(_registry())

    with mock_transport(lambda request: pytest.fail(f"unexpected request: {request.url}")) as requests:
        with pytest.raises(FastMCPValidationError):
            asyncio.run(tool.run({"query": "x" * (QUERY_MAX_LENGTH + 1)}))
        with pytest.raises(ToolError, match="must not contain URLs"):
            web_search("search https://example.com")

    assert requests == []


def test_general_selected_search_is_saved_and_meets_grounding(
    transactional_db: None,
    capture_tasks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    """A selected general-runtime call persists the exact grounded tool outcome."""

    del transactional_db, capture_tasks
    settings.ANGEE_TAVILY_API_KEY = API_KEY
    owner = User.objects.create_user(username="tavily-agent-owner")
    registry = _registry()
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    with system_context(reason="test Tavily agent setup"):
        agent = Agent.objects.create(
            name="Tavily agent",
            owner=owner,
            runtime_class="pydantic",
            resource_reader=False,
            lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING,
        )
        server = MCPServer.objects.builtin(create=True)
        assert MCPTool.objects.sync_builtin() == 1
        agent.mcp_tools.add(MCPTool.objects.get(server=server, name="web_search"))

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        latest = messages[-1]
        assert isinstance(latest, ModelRequest)
        returned = [part for part in latest.parts if isinstance(part, ToolReturnPart)]
        if not returned:
            assert "web_search" in {tool.name for tool in info.function_tools}
            yield {0: DeltaToolCall(name="web_search", json_args='{"query":"current topic"}')}
        else:
            assert any(part.tool_name == "web_search" and part.outcome == "success" for part in returned)
            yield "Grounded answer."

    model = FunctionModel(stream_function=respond, profile=ModelProfile(supported_native_tools=frozenset()))
    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: model)
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    turn = session.post("Search before answering.", actor=owner)

    answer = {
        "results": [
            {"title": "Evidence", "url": "https://example.com/evidence", "content": "Grounded extract."}
        ]
    }
    with mock_transport(lambda request: httpx2.Response(200, json=answer)) as requests:
        run_session.run(session.pk)

    with system_context(reason="test Tavily agent outcome"):
        turn.refresh_from_db()
    assert (turn.status, turn.text) == (TurnStatus.COMPLETED, "Grounded answer."), turn.error
    (call,) = turn.tool_calls("web_search")
    assert (call.title, call.status, call.raw_input, call.raw_output) == (
        "web_search",
        "completed",
        {"query": "current topic"},
        [{"title": "Evidence", "url": "https://example.com/evidence", "extract": "Grounded extract."}],
    )
    assert GroundingPolicy(search=("web_search",)).unmet(((call.title, call.status),)) is None
    assert len(requests) == 1
