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
from angee.agents.models import AGENT_RESULT_REFERENCE_LIMIT, AGENT_RESULT_TEXT_CHARS, AgentLifecycle, RuntimeStatus
from angee.agents.protocol import PUBLIC_SOURCES_META
from angee.agents.runners import TurnOutcome
from angee.agents.tasks import run_session
from angee.agents.testing import drivers
from angee.agents.testing.drivers import FakeRunner, tool_call_updates, update_chunk
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.iam.testing import create_user
from angee.jobs.testing import capture_task_sends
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


@pytest.mark.django_db(transaction=True)
def test_specialist_listing_is_paged_and_call_scoped(tools: dict[str, Tool]) -> None:
    owner = create_user("specialist-list-owner")
    home = ready_agent(owner, "Home")
    first = ready_agent(owner, "Tax", description="Internal description", instructions="Internal instructions")
    second = ready_agent(owner, "Payroll")
    hidden = ready_agent(owner, "Private agent")
    container = ready_agent(owner, "Container", runtime_class="claude_code", service="specialist")
    caller = home.user
    for granted in (home, first, second, container):
        granted.with_actor(owner).grant_record_access("commenter", caller)

    page = payload(call(tools, caller, "list_agents", limit=1))
    assert page == {
        "agents": [{"agent_id": str(first.sqid), "name": "Tax"}], "next_offset": 1,
    }
    assert payload(call(tools, caller, "list_agents", offset=page["next_offset"], limit=1)) == {
        "agents": [{"agent_id": str(second.sqid), "name": "Payroll"}], "next_offset": None,
    }
    assert payload(call(tools, caller, "list_agents", offset=4)) == {
        "agents": [], "next_offset": None,
    }
    with pytest.raises(ToolError, match="offset"):
        call(tools, caller, "list_agents", offset=-1)
    for target in (home, hidden, container):
        with pytest.raises(ToolError, match="permission"):
            call(tools, caller, "message_agent", agent_id=str(target.sqid), text="Message", idempotency_key="denied")

    first.with_actor(owner).revoke_record_access("commenter", caller)
    assert payload(call(tools, caller, "list_agents")) == {
        "agents": [{"agent_id": str(second.sqid), "name": "Payroll"}], "next_offset": None,
    }
    with pytest.raises(ToolError, match="permission"):
        call(tools, caller, "message_agent", agent_id=str(first.sqid), text="Message", idempotency_key="revoked")


@pytest.mark.django_db(transaction=True)
def test_exact_retry_leaves_failed_delivery_to_repair(
    tools: dict[str, Tool], runner: FakeRunner, capture_tasks: list[Any],
) -> None:
    owner = create_user("specialist-broker-owner")
    caller = ready_agent(owner, "Caller").user
    target = ready_agent(owner, "Specialist")
    target.with_actor(owner).grant_record_access("commenter", caller)
    arguments = {"agent_id": str(target.sqid), "text": "Committed prompt", "idempotency_key": "retry-message"}

    with capture_task_sends(error=RuntimeError("Broker unavailable")) as failed:
        original = payload(call(tools, caller, "message_agent", **arguments))
    with actor_context(caller):
        session = AgentSession.objects.get(agent_id=target.pk)
        pending = session.turns.get()
        assert pending.status == "pending"

    receipt = payload(call(tools, caller, "message_agent", **arguments))
    assert receipt == {"session_id": str(session.sqid), "turn_id": str(pending.sqid), "status": "pending"}
    assert payload(call(tools, caller, "message_agent", **arguments)) == receipt
    assert original == receipt and capture_tasks == []
    drivers.age_dispatch(pending)
    assert drivers.sweep()["sent"] == 1
    assert [(name, options["kwargs"]) for name, options in [*failed, *capture_tasks]] == [
        ("agents.run_session", {"session_id": session.pk, "turn_id": pending.pk}),
    ] * 2
    for _name, options in capture_tasks:
        run_session.run(**options["kwargs"])
    assert runner.prompts == ["Committed prompt"]
    with actor_context(caller):
        assert AgentSession.objects.filter(agent_id=target.pk).count() == 1
        assert session.turns.count() == 1
    completed = payload(call(tools, caller, "message_agent", **arguments))
    assert completed == {**receipt, "status": "completed"}
    assert len(capture_tasks) == 1


@pytest.mark.django_db(transaction=True)
def test_message_and_read_exact_turn_under_the_right_principals(
    tools: dict[str, Tool], runner: FakeRunner, capture_tasks: list[Any],
) -> None:
    owner = create_user("collaboration-owner")
    parent = ready_agent(owner, "Parent")
    target = ready_agent(owner, "Specialist")
    visible = [
        ready_agent(owner, f"Readable evidence {index}") for index in range(AGENT_RESULT_REFERENCE_LIMIT + 1)
    ]
    hidden = ready_agent(owner, "Private evidence")
    caller = parent.user
    target.with_actor(owner).grant_record_access("commenter", caller)
    for record in visible:
        record.with_actor(owner).grant_record_access("viewer", caller)
    hidden.with_actor(owner).grant_record_access("viewer", target.user)

    arguments = {"agent_id": str(target.sqid), "text": "Private prompt", "idempotency_key": "first"}
    receipt = payload(call(tools, caller, "message_agent", **arguments))
    assert receipt["status"] == "pending"
    with pytest.raises(ToolError):
        call(tools, caller, "message_agent", **{**arguments, "text": "Different prompt"})
    with actor_context(caller):
        child = AgentSession.objects.from_public_id(receipt["session_id"])
        assert child is not None and child.user_id == caller.pk and child.agent_id == target.pk
        turn = child.turns.from_public_id(receipt["turn_id"])
        assert turn is not None and turn.created_by_id == caller.pk
        child.grant_record_access("viewer", owner)
    assert [name for name, _options in capture_tasks] == ["agents.run_session"]

    handle = {key: receipt[key] for key in ("session_id", "turn_id")}
    assert payload(call(tools, caller, "read_agent_result", **handle))["status"] == "pending"
    with pytest.raises(ToolError, match="permission"):
        call(tools, owner, "read_agent_result", **handle)

    source_links = [
        {"model": "agents.Agent", "id": str(record.sqid), "label": record.name}
        for record in (*visible, hidden)
    ]
    answer = "é" * (AGENT_RESULT_TEXT_CHARS + 2)
    runner.outcome = TurnOutcome(kind="completed", text=answer, replay_state=[{"secret": "Private replay"}])

    def publish(_session: Any, _turn: Any, emit: Any) -> None:
        updates = tool_call_updates("private_tool", "private_input", output="Private output")
        query_link = {
            "resource": "agents.Agent", "label": "A query", "filter": {"name": "private"},
            "requires_read": [{key: source_links[0][key] for key in ("model", "id")}],
        }
        updates[-1]["_meta"] = {PUBLIC_SOURCES_META: {"references": source_links, "queries": [query_link]}}
        duplicate = tool_call_updates("private_tool", "duplicate", output="Other output")
        duplicate[-1]["_meta"] = {PUBLIC_SOURCES_META: {"references": [{**source_links[0], "label": "Duplicate"}]}}
        emit(update_chunk("Private thought", thought=True))
        for update in (*updates, *duplicate):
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
    first_links = [session_link, *source_links[:AGENT_RESULT_REFERENCE_LIMIT]]
    assert first["references"] == first_links
    assert first["next_reference_offset"] == AGENT_RESULT_REFERENCE_LIMIT
    assert first_result.meta == {PUBLIC_SOURCES_META: {"references": first_links}}
    assert "private" not in str(first).lower()
    rest = payload(call(
        tools, caller, "read_agent_result", offset=first["next_offset"],
        reference_offset=first["next_reference_offset"], **handle,
    ))
    assert first["text"] + rest["text"] == answer
    assert rest["next_offset"] is None
    assert rest["references"] == [session_link, source_links[AGENT_RESULT_REFERENCE_LIMIT]]
    assert rest["next_reference_offset"] is None
    visible[0].with_actor(owner).revoke_record_access("viewer", caller)
    refreshed = payload(call(tools, caller, "read_agent_result", **handle))
    assert refreshed["references"] == [session_link, *source_links[1:-1]]
    assert refreshed["next_reference_offset"] is None

    continuation = payload(call(tools, caller, "message_agent", agent_id=str(target.sqid), text="Follow-up",
                                idempotency_key="next", session_id=receipt["session_id"]))
    assert continuation["session_id"] == receipt["session_id"]
    assert continuation["turn_id"] != receipt["turn_id"]
    other = payload(call(tools, caller, "message_agent", **{**arguments, "idempotency_key": "separate"}))
    with pytest.raises(ToolError, match="permission"):
        call(tools, caller, "read_agent_result", session_id=other["session_id"], turn_id=receipt["turn_id"])
    with pytest.raises(ToolError, match="permission"):
        call(tools, owner, "message_agent", **{**arguments, "session_id": receipt["session_id"]})

    target.with_actor(owner).revoke_record_access("commenter", caller)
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
