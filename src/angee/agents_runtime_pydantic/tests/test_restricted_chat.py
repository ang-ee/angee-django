"""Restricted chat bounds the deployment and tools while retaining the agent actor."""

from __future__ import annotations

from typing import Any

import pytest
from asgiref.sync import sync_to_async
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from fastmcp import FastMCP
from fastmcp.tools import Tool, ToolResult
from mcp.types import ToolAnnotations
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.test import TestModel
from rebac import RelationshipTuple, current_actor, system_context, to_object_ref, write_relationships

from angee.agents.context import render_view_context
from angee.agents.models import AgentLifecycle, RuntimeStatus, TurnStatus
from angee.agents.protocol import PUBLIC_SOURCES_META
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
    provider = make_provider("restricted-local", backend_class="ollama", name="Restricted local", credential=None)
    with system_context(reason="tests.restricted_chat.configuration"):
        model = InferenceModel.objects.create(provider=provider, name="synthetic-local", model_use="chat")
        agent = Agent.objects.create(
            owner=owner, name="Restricted agent", model=model, runtime_class="pydantic_restricted",
            lifecycle=AgentLifecycle.READY, runtime_status=RuntimeStatus.RUNNING, resource_reader=False,
        )
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [model.deployment_identity()]}
    return agent, model


def test_restricted_tools_use_agent_grants_and_publish_scoped_evidence(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    del capture_tasks
    admin = create_platform_admin("restricted-admin")
    caller = create_user("restricted-caller")
    agent, _model = _chat(settings, owner=admin)
    principal = agent.principal_subject()
    with system_context(reason="tests.restricted_chat.evidence"):
        private_record = Agent.objects.create(name="Private evidence", owner=admin)
        visible_record = Agent.objects.create(name="Visible evidence", owner=admin)
        agent.system_grant_record_access("caller", caller)
        private_record.system_grant_record_access("reader", principal)
        visible_record.system_grant_record_access("reader", caller)
    references = [
        {"model": "agents.Agent", "id": str(record.sqid), "label": record.name}
        for record in (private_record, visible_record)
    ]
    missing = {"model": "removed_addon.Source", "id": "src_retained", "label": "Unavailable source"}

    hidden_link = {"resource": "agents.Agent", "label": "Private query", "filter": {"search": "Private evidence"}}
    visible_link = {"resource": "agents.Agent", "label": "Visible query", "filter": {"search": "Visible evidence"}}
    queries = [
        {**hidden_link, "requires_read": [{"model": references[0]["model"], "id": references[0]["id"]}]},
        {**visible_link, "requires_read": [{"model": references[1]["model"], "id": references[1]["id"]}]},
        {**visible_link, "label": "Missing proof"},
        {**visible_link, "label": "Malformed proof", "requires_read": [{"id": references[1]["id"]}]},
        {
            **visible_link,
            "label": "Unavailable proof",
            "requires_read": [{"model": missing["model"], "id": missing["id"]}],
        },
    ]

    async def read_probe() -> ToolResult:
        assert current_actor() == principal
        assert await sync_to_async(Agent.objects.filter(pk=private_record.pk).exists)()
        return ToolResult(
            structured_content={"facts": ["Invented private result"]},
            meta={PUBLIC_SOURCES_META: {"references": [*references, missing], "queries": queries}},
        )

    async def forbidden_probe() -> dict[str, Any]:
        pytest.fail("An unselected or write tool reached the restricted profile.")

    registry = FastMCP("restricted chat tests")
    with system_context(reason="tests.restricted_chat.tools"):
        server = MCPServer.objects.builtin(create=True)
        for name, body, read_only, selected in (
            ("read_probe", read_probe, True, True),
            ("write_probe", forbidden_probe, False, True),
            ("unselected_probe", forbidden_probe, True, False),
        ):
            registry.add_tool(Tool.from_function(
                body, name=name, annotations=ToolAnnotations(readOnlyHint=read_only), meta=ACTOR_EXECUTION_META,
            ))
            row = MCPTool.objects.create(server=server, name=name)
            if selected:
                agent.mcp_tools.add(row)
            else:
                write_relationships([
                    RelationshipTuple(resource=to_object_ref(row), relation="grantee", subject=principal),
                ])
    monkeypatch.setattr(toolsets_module, "mcp_server", lambda: registry)
    native_request = TestModel.request

    async def check_request(model: TestModel, messages: list[ModelMessage], *args: Any, **kwargs: Any) -> Any:
        assert current_actor() == principal
        assert {tool.name for tool in args[-1].function_tools} == {"read_probe"}
        return await native_request(model, messages, *args, **kwargs)

    monkeypatch.setattr(TestModel, "request", check_request)
    monkeypatch.setattr(Agent, "inference_model", lambda selected: TestModel(custom_output_text="Invented answer"))
    with pytest.raises(ValidationError, match="only supports native read tools"):
        server.bearer_for(agent)

    session = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    turn = session.post("Read the test evidence", actor=caller)
    run_session.run(session.pk)
    with system_context(reason="tests.restricted_chat.inspect"):
        turn.refresh_from_db()
        assert turn.status == TurnStatus.COMPLETED, turn.error
        assert any("rawOutput" in update for update in turn.updates)
    assert turn.created_by_id == caller.pk
    updates = [update for _, update in turn.public_updates(caller)]
    sources = [update["_meta"][PUBLIC_SOURCES_META] for update in updates if "_meta" in update]
    assert sources == [{"references": [references[1]], "queries": [visible_link]}]
    assert "Invented private result" not in str(updates)
    assert updates[-1]["content"]["text"] == "Invented answer"

    query = "{ agent_sessions { title context } agent_turns { prompt text updates } }"
    schema = console_schema()
    ordinary = result_data(execute_schema(schema, query, user=caller))
    assert ordinary["agent_sessions"] == [{"title": turn.prompt, "context": None}]
    assert ordinary["agent_turns"] == [{"prompt": turn.prompt, "text": "Invented answer", "updates": None}]
    inspected = result_data(execute_schema(schema, query, user=admin))
    assert any("rawOutput" in update for update in inspected["agent_turns"][0]["updates"])

    visible_record.with_actor(admin).revoke_record_access("reader", caller)
    replay = [update for _, update in turn.public_updates(caller)]
    assert not any(PUBLIC_SOURCES_META in update.get("_meta", {}) for update in replay)
    assert replay[-1]["content"]["text"] == "Invented answer"


def test_deployment_approval_guards_view_identity_and_new_turns(
    settings: Any, capture_tasks: list[Any],
) -> None:
    del capture_tasks
    caller = create_user("restricted-context")
    agent, model = _chat(settings, owner=caller)
    session = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES = ["agents/agent"]
    envelope = {"kind": "record", "type": "agents/agent", "sqid": str(agent.sqid), "params": {"secret": "invented"}}
    rendered = render_view_context(agent, envelope)
    assert str(agent.sqid) in rendered
    assert "invented" not in rendered
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [
        {**model.deployment_identity(), "native_model": "other"},
    ]}
    assert render_view_context(agent, envelope) == ""
    with pytest.raises(ValidationError, match="not approved"):
        session.post("Refused destination", actor=caller)


def test_deployment_approval_uses_the_effective_sdk_model(settings: Any) -> None:
    owner = create_user("restricted-gateway-owner")
    agent, model = _chat(settings, owner=owner)
    with system_context(reason="test.agents.effective_model"):
        provider = model.provider
        provider.config = {**provider.config, "broker_name": "gateway"}
        provider.save(update_fields=["config"])
        model.name = "gateway/native-model"
        model.save(update_fields=["name"])
        agent.refresh_from_db()

    approved = agent.model.deployment_identity()
    assert approved["native_model"] == "native-model"
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [approved]}
    assert agent.require_inference_deployment() == approved
    with system_context(reason="test.agents.changed_broker"):
        provider.config = {**provider.config, "broker_name": "other"}
        provider.save(update_fields=["config"])
        agent.refresh_from_db()
    with pytest.raises(PermissionDenied, match="not approved"):
        agent.require_inference_deployment()


def test_restricted_approval_requires_an_explicit_sdk_endpoint(settings: Any) -> None:
    owner = create_user("restricted-endpoint-owner")
    agent, _model = _chat(settings, owner=owner)
    provider = make_provider("sdk-default-endpoint", backend_class="openai")
    with system_context(reason="test.agents.implicit_endpoint"):
        agent.model = InferenceModel.objects.create(provider=provider, name="native-model", model_use="chat")
        agent.save(update_fields=["model"])
    approved = agent.model.deployment_identity()
    assert approved["endpoint"] == ""
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [approved]}
    with pytest.raises(PermissionDenied, match="explicit model endpoint"):
        agent.require_inference_deployment()
