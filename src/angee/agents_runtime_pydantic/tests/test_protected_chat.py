"""Protected chat keeps one human actor, native reads, and a private transcript."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest
from asgiref.sync import sync_to_async
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from fastmcp import FastMCP
from fastmcp.tools import Tool
from mcp.types import ToolAnnotations
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.test import TestModel
from rebac import (
    RelationshipTuple,
    actor_context,
    current_actor,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)

from angee.agents.context import render_view_context
from angee.agents.models import AgentLifecycle, RuntimeStatus, TurnStatus
from angee.agents.tasks import run_session
from angee.agents.testing.providers import make_provider
from angee.agents.testing.schemas import console_schema
from angee.agents_runtime_pydantic import toolsets as toolsets_module
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin, create_user
from angee.mcp.graphql import ACTOR_EXECUTION_META

pytestmark = pytest.mark.django_db(transaction=True)

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
InferenceModel = apps.get_model("agents", "InferenceModel")
MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")


def _chat(settings: Any, *, owner: Any) -> tuple[Any, Any]:
    provider = make_provider("protected-local", backend_class="ollama", name="Protected local", credential=None)
    with system_context(reason="tests.protected_chat.configuration"):
        model = InferenceModel.objects.create(provider=provider, name="synthetic-local", model_use="chat")
        agent = Agent.objects.create(
            owner=owner, name="Protected test agent", model=model, runtime_class="pydantic_user",
            lifecycle=AgentLifecycle.READY, runtime_status=RuntimeStatus.RUNNING, resource_reader=False,
        )
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [model.deployment_identity()]}
    return agent, model


def _chat_grant(agent: Any, user: Any) -> RelationshipTuple:
    return RelationshipTuple(resource=to_object_ref(agent), relation="caller", subject=to_subject_ref(user))


def test_native_read_executes_as_the_caller_and_retains_structured_output(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    del capture_tasks
    owner = create_platform_admin("protected-admin")
    caller = create_user("protected-caller")
    agent, _model = _chat(settings, owner=owner)
    evidence = {"references": [{"model": "agents/agent", "id": str(agent.sqid), "label": "Invented evidence"}]}

    async def read_probe() -> dict[str, Any]:
        assert current_actor() == to_subject_ref(caller)
        visible = await sync_to_async(
            lambda: list(AgentSession.objects.values_list("user_id", flat=True)), thread_sensitive=True,
        )()
        assert visible == [caller.pk]
        return evidence

    async def write_probe() -> dict[str, Any]:
        pytest.fail("A write tool reached the protected runtime.")

    async def unselected_probe() -> dict[str, Any]:
        pytest.fail("An unselected tool reached the protected runtime.")

    registry = FastMCP("protected chat tests")
    with system_context(reason="tests.protected_chat.tools"):
        server = MCPServer.objects.builtin(create=True)
        for body, read_only, selected in (
            (read_probe, True, True),
            (write_probe, False, True),
            (unselected_probe, True, False),
        ):
            registry.add_tool(Tool.from_function(
                body, annotations=ToolAnnotations(readOnlyHint=read_only), meta=ACTOR_EXECUTION_META,
            ))
            row = MCPTool.objects.create(server=server, name=body.__name__)
            if selected:
                agent.mcp_tools.add(row)
        write_relationships([
            _chat_grant(agent, caller),
            RelationshipTuple(
                resource=to_object_ref(row), relation="grantee", subject=agent.principal_subject(),
            ),
        ])
    monkeypatch.setattr(toolsets_module, "mcp_server", lambda: registry)
    requests: list[list[ModelMessage]] = []
    native_request = TestModel.request

    async def check_request(model: TestModel, messages: list[ModelMessage], *args: Any, **kwargs: Any) -> Any:
        assert current_actor() == to_subject_ref(caller)
        parameters = args[-1]
        assert {tool.name for tool in parameters.function_tools} == {"read_probe"}
        requests.append(deepcopy(messages))
        return await native_request(model, messages, *args, **kwargs)

    monkeypatch.setattr(TestModel, "request", check_request)
    monkeypatch.setattr(Agent, "inference_model", lambda row: TestModel(custom_output_text="Invented answer"))

    AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    session = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    with pytest.raises(PermissionDenied):
        AgentSession.objects.start(agent, actor=owner, user=caller, context={})
    with pytest.raises(PermissionDenied):
        session.post("A different person's turn", actor=owner)
    with pytest.raises(ValidationError, match="cannot use an MCP bearer"):
        server.bearer_for(agent)

    turn = session.post("Read the test evidence", actor=caller)
    run_session.run(session.pk)
    with system_context(reason="tests.protected_chat.inspect"):
        turn.refresh_from_db()
        assert turn.status == TurnStatus.COMPLETED, turn.error
        raw_outputs = [update["rawOutput"] for update in turn.updates if update.get("status") == "completed"]
        assert raw_outputs == [evidence]
    assert len(requests) == 2

    query = "{ agent_sessions { title context } agent_turns { prompt text updates } }"
    schema = console_schema()
    mine = result_data(execute_schema(schema, query, user=caller))
    assert mine["agent_turns"][0]["text"] == "Invented answer"
    assert result_data(execute_schema(schema, query, user=owner))["agent_turns"] == []

    next_turn = session.post("Queued before revocation", actor=caller)
    grant = _chat_grant(agent, caller)
    with system_context(reason="tests.protected_chat.revoke"):
        delete_relationship(grant)
    run_session.run(session.pk)
    with system_context(reason="tests.protected_chat.inspect"):
        next_turn.refresh_from_db()
        assert next_turn.status == TurnStatus.FAILED
    assert len(requests) == 2
    assert result_data(execute_schema(schema, query, user=caller)) == {"agent_sessions": [], "agent_turns": []}


def test_protected_view_fails_before_resolution_and_history_cannot_cross_postures(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    del capture_tasks
    caller = create_user("protected-context-owner")
    agent, model = _chat(settings, owner=caller)
    with system_context(reason="tests.protected_chat.legacy"):
        legacy = Agent.objects.create(
            owner=caller, name="Legacy test agent", model=model, runtime_class="pydantic",
            lifecycle=AgentLifecycle.READY, runtime_status=RuntimeStatus.RUNNING,
        )
    protected = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    ordinary = AgentSession.objects.start(legacy, actor=caller, user=caller, context={})
    settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES = ["agents/agent"]
    envelope = {"kind": "record", "type": "agents/agent", "sqid": str(agent.sqid), "params": {"secret": "invented"}}
    schema = console_schema()
    roster_query = "{ chat_agents { agent_name status runs_in_process session_id } }"
    assert result_data(execute_schema(schema, roster_query, user=caller)) == {
        "chat_agents": [
            {
                "agent_name": "Legacy test agent",
                "status": "running",
                "runs_in_process": True,
                "session_id": str(ordinary.sqid),
            },
            {
                "agent_name": "Protected test agent",
                "status": "running",
                "runs_in_process": True,
                "session_id": str(protected.sqid),
            },
        ],
    }
    with actor_context(caller):
        assert "invented" in render_view_context(agent, envelope)

    def refused_lookup(*args: Any) -> Any:
        pytest.fail("A protected envelope reached row selection.")

    monkeypatch.setattr("angee.agents.context.model_for_resource_type", refused_lookup)
    with actor_context(caller):
        assert render_view_context(legacy, envelope) == ""
        assert ordinary.post("Legacy prompt", context=envelope).context == {}
        settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
        assert render_view_context(agent, envelope) == ""
        with pytest.raises(ValidationError, match="approved"):
            protected.post("Unapproved model")
        settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [model.deployment_identity()]}

    with system_context(reason="tests.protected_chat.switch_runtime"):
        agent.runtime_class = "pydantic"
        agent.save(update_fields=["runtime_class"])
        legacy.runtime_class = "pydantic_user"
        legacy.save(update_fields=["runtime_class"])
    with actor_context(caller):
        with pytest.raises(PermissionDenied, match="requires its protected"):
            protected.post("Legacy cannot replay private history")
        with pytest.raises(PermissionDenied, match="Start a new session"):
            ordinary.post("Protected cannot replay a service user's history")
    after_switch = result_data(execute_schema(schema, roster_query, user=caller))
    assert [row["session_id"] for row in after_switch["chat_agents"]] == [None, None]


def test_roster_selects_current_binding_and_leaves_other_history_readable(settings: Any) -> None:
    caller = create_user("protected-roster-owner")
    agent, first_model = _chat(settings, owner=caller)
    previous = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    schema = console_schema()
    query = "{ chat_agents { session_id } agent_sessions { id } }"

    def roster() -> dict[str, Any]:
        return result_data(execute_schema(schema, query, user=caller))

    hosted = make_provider(
        "unapproved-hosted", backend_class="ollama", credential=None, base_url="https://models.example.invalid/v1",
    )
    with system_context(reason="tests.protected_roster.change_model"):
        hosted_model = InferenceModel.objects.create(provider=hosted, name="invented-hosted", model_use="chat")
        second_model = InferenceModel.objects.create(
            provider=first_model.provider, name="second-invented-local", model_use="chat",
        )
        agent.model = hosted_model
        agent.save(update_fields=["model"])
    assert roster() == {"chat_agents": [], "agent_sessions": [{"id": str(previous.sqid)}]}
    with pytest.raises(ValidationError, match="not approved"):
        AgentSession.objects.start(agent, actor=caller, user=caller, context={})

    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {
        "protected_chat": [first_model.deployment_identity(), second_model.deployment_identity()],
    }
    with system_context(reason="tests.protected_roster.bind_approved_model"):
        agent.model = second_model
        agent.save(update_fields=["model"])
    assert roster() == {"chat_agents": [{"session_id": None}], "agent_sessions": [{"id": str(previous.sqid)}]}

    current = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    closed = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    closed.close(actor=caller)
    results = roster()
    assert results["chat_agents"] == [{"session_id": str(current.sqid)}]
    assert {row["id"] for row in results["agent_sessions"]} == {str(row.sqid) for row in (previous, current, closed)}


def test_default_chat_inherits_the_callable_roster_admission(settings: Any) -> None:
    caller = create_user("default-chat-person")
    service = get_user_model().objects.ensure_service_user(
        username="default-chat-service", name="Default chat service",
    )
    _chat(settings, owner=service)
    with system_context(reason="tests.default_chat.operator"):
        Agent.objects.create(
            owner=caller, name="Operator test agent", runtime_class="claude_code", service="test-agent",
            lifecycle=AgentLifecycle.READY, runtime_status=RuntimeStatus.RUNNING,
        )
    schema = console_schema()
    query = "{ chat_agents { agent_id } resolve_session_for_view(view: {}) { agent_id } }"
    for actor in (caller, service):
        assert result_data(execute_schema(schema, query, user=actor)) == {
            "chat_agents": [], "resolve_session_for_view": None,
        }
