"""The MCP collaboration seam over native agent sessions and current actor grants."""

from typing import Any

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool, ToolResult
from rebac import actor_context, system_context

from angee.agents.mcp_tools import register
from angee.agents.models import AGENT_RESULT_TEXT_CHARS, AgentLifecycle, RuntimeStatus
from angee.agents.protocol import PUBLIC_SOURCES_META
from angee.agents.runners import TurnOutcome
from angee.agents.tasks import run_session
from angee.agents.testing.drivers import FakeRunner, tool_call_updates, update_chunk
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.iam.testing import create_user
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")


@pytest.fixture
def tools() -> dict[str, Tool]:
    server = FastMCP("agent collaboration tests")
    register(server)
    return {tool.name: tool for tool in async_to_sync(server.list_tools)()}


def call(tools: dict[str, Tool], user: Any, name: str, **arguments: Any) -> ToolResult:
    with actor_context(user):
        return async_to_sync(tools[name].run)(arguments)


def payload(result: ToolResult) -> dict[str, Any]:
    assert result.structured_content is not None
    return result.structured_content


def ready_agent(owner: Any, name: str, *, runtime_class: str = "pydantic", **values: Any) -> Any:
    with system_context(reason="tests.agent_tools.seed"):
        return Agent.objects.create(
            name=name, owner=owner, runtime_class=runtime_class, lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING, resource_reader=False, **values,
        )


def test_registered_agent_tools_declare_their_posture(tools: dict[str, Tool]) -> None:
    assert {name: tool.annotations.readOnlyHint for name, tool in tools.items()} == {
        "list_agents": True, "message_agent": False, "read_agent_result": True,
    }
    assert all(tool.tags == {ALWAYS_LOADED_TOOL_TAG} for tool in tools.values())
    assert set(tools["message_agent"].parameters["properties"]) == {
        "agent_id", "text", "idempotency_key", "session_id",
    }


def test_specialist_listing_is_paged_and_call_scoped(db: None, tools: dict[str, Tool]) -> None:
    owner = create_user("specialist-list-owner")
    home = ready_agent(owner, "Home")
    first = ready_agent(owner, "Tax", description="Internal description", instructions="Internal instructions")
    second = ready_agent(owner, "Payroll")
    hidden = ready_agent(owner, "Private agent")
    container = ready_agent(owner, "Container", runtime_class="claude_code", service="specialist")
    caller = home.user
    for granted in (home, first, second, container):
        granted.with_actor(owner).grant_record_access("caller", caller)

    page = payload(call(tools, caller, "list_agents", limit=1))
    assert page == {
        "agents": [{"agent_id": str(first.sqid), "name": "Tax"}], "total_count": 2, "next_offset": 1,
    }
    assert payload(call(tools, caller, "list_agents", offset=page["next_offset"], limit=1)) == {
        "agents": [{"agent_id": str(second.sqid), "name": "Payroll"}], "total_count": 2, "next_offset": None,
    }
    assert payload(call(tools, caller, "list_agents", offset=4)) == {
        "agents": [], "total_count": 2, "next_offset": None,
    }
    with pytest.raises(ToolError, match="offset"):
        call(tools, caller, "list_agents", offset=-1)
    for target in (home, hidden, container):
        with pytest.raises(ToolError, match="permission"):
            call(tools, caller, "message_agent", agent_id=str(target.sqid), text="Message", idempotency_key="denied")

    first.with_actor(owner).revoke_record_access("caller", caller)
    assert payload(call(tools, caller, "list_agents"))["total_count"] == 1
    with pytest.raises(ToolError, match="permission"):
        call(tools, caller, "message_agent", agent_id=str(first.sqid), text="Message", idempotency_key="revoked")


@pytest.mark.django_db(transaction=True)
def test_message_and_read_exact_turn_under_the_right_principals(
    tools: dict[str, Tool], runner: FakeRunner, capture_tasks: list[Any],
) -> None:
    owner = create_user("collaboration-owner")
    parent = ready_agent(owner, "Parent")
    target = ready_agent(owner, "Specialist")
    visible = ready_agent(owner, "Readable evidence")
    hidden = ready_agent(owner, "Private evidence")
    caller = parent.user
    target.with_actor(owner).grant_record_access("caller", caller)
    visible.with_actor(owner).grant_record_access("reader", caller)
    hidden.with_actor(owner).grant_record_access("reader", target.user)

    arguments = {"agent_id": str(target.sqid), "text": "Private prompt", "idempotency_key": "first"}
    receipt = payload(call(tools, caller, "message_agent", **arguments))
    assert receipt["status"] == "pending"
    assert payload(call(tools, caller, "message_agent", **arguments)) == receipt
    with pytest.raises(ToolError):
        call(tools, caller, "message_agent", **{**arguments, "text": "Different prompt"})
    with actor_context(caller):
        child = AgentSession.objects.from_public_id(receipt["session_id"])
        assert child is not None and child.user_id == caller.pk and child.agent_id == target.pk
        turn = child.turns.from_public_id(receipt["turn_id"])
        assert turn is not None and turn.created_by_id == caller.pk
        child.grant_record_access("reader", owner)
    assert [name for name, _options in capture_tasks] == ["agents.run_session"]

    handle = {key: receipt[key] for key in ("session_id", "turn_id")}
    assert payload(call(tools, caller, "read_agent_result", **handle))["status"] == "pending"
    with pytest.raises(ToolError, match="permission"):
        call(tools, owner, "read_agent_result", **handle)

    source_links = [
        {"model": "agents.Agent", "id": str(record.sqid), "label": record.name}
        for record in (visible, hidden)
    ]
    answer = "é" * (AGENT_RESULT_TEXT_CHARS + 2)
    runner.outcome = TurnOutcome(kind="completed", text=answer, replay_state=[{"secret": "Private replay"}])

    def publish(_session: Any, _turn: Any, emit: Any) -> None:
        updates = tool_call_updates("private_tool", "private_input", output="Private output")
        updates[-1]["_meta"] = {PUBLIC_SOURCES_META: {"references": source_links}}
        emit(update_chunk("Private thought", thought=True))
        for update in updates:
            emit(update)
        running = payload(call(tools, caller, "read_agent_result", **handle))
        assert running["status"] == "running"
        assert running["text"] is None

    runner.during_turn = publish
    run_session.run(child.pk)
    assert runner.prompts == ["Private prompt"]
    first_result = call(tools, caller, "read_agent_result", **handle)
    first = payload(first_result)
    assert first["status"] == "completed"
    assert first["text"] == answer[:AGENT_RESULT_TEXT_CHARS]
    assert first["next_offset"] == AGENT_RESULT_TEXT_CHARS
    assert first["text_total_chars"] == len(answer)
    session_link = {"model": "agents.AgentSession", "id": handle["session_id"], "label": "Specialist conversation"}
    assert first["references"] == [session_link, source_links[0]]
    assert first_result.meta == {PUBLIC_SOURCES_META: {"references": [session_link, source_links[0]]}}
    assert "private" not in str(first).lower()
    rest = payload(call(tools, caller, "read_agent_result", offset=first["next_offset"], **handle))
    assert first["text"] + rest["text"] == answer
    assert rest["next_offset"] is None
    visible.with_actor(owner).revoke_record_access("reader", caller)
    assert payload(call(tools, caller, "read_agent_result", **handle))["references"] == [session_link]

    continuation = payload(call(tools, caller, "message_agent", agent_id=str(target.sqid), text="Follow-up",
                                idempotency_key="next", session_id=receipt["session_id"]))
    assert continuation["session_id"] == receipt["session_id"]
    assert continuation["turn_id"] != receipt["turn_id"]
    other = payload(call(tools, caller, "message_agent", **{**arguments, "idempotency_key": "separate"}))
    with pytest.raises(ToolError, match="permission"):
        call(tools, caller, "read_agent_result", session_id=other["session_id"], turn_id=receipt["turn_id"])
    with pytest.raises(ToolError, match="permission"):
        call(tools, owner, "message_agent", **{**arguments, "session_id": receipt["session_id"]})

    target.with_actor(owner).revoke_record_access("caller", caller)
    with pytest.raises(ToolError, match="permission"):
        call(tools, caller, "message_agent", **{**arguments, "session_id": receipt["session_id"]})
    assert payload(call(tools, caller, "read_agent_result", **handle))["status"] == "completed"

    runner.during_turn = None
    runner.outcome = TurnOutcome(kind="failed", error="Private provider failure")
    run_session.run(child.pk)
    failed_handle = {key: continuation[key] for key in ("session_id", "turn_id")}
    failed = payload(call(tools, caller, "read_agent_result", **failed_handle))
    assert failed["status"] == "failed" and failed["text"] is None
    assert "Private provider failure" not in str(failed)
