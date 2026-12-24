"""End-to-end contracts for REBAC-gated native agent tools."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from fastmcp import Context, FastMCP
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool, ToolResult
from mcp.types import ToolAnnotations
from pydantic import TypeAdapter
from pydantic_ai import Agent as PydanticAgent
from pydantic_ai import DeferredToolRequests, DeferredToolResults, RunContext
from pydantic_ai.capabilities import ToolSearch
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturn,
    ToolReturnPart,
    ToolSearchCallPart,
    ToolSearchReturnPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.toolsets._tool_search import parse_discovered_tools
from pydantic_ai.toolsets.function import FunctionToolset
from pydantic_ai.usage import RunUsage
from pydantic_core import to_jsonable_python
from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    current_actor,
    system_context,
    to_object_ref,
    to_subject_ref,
)
from rebac.backends import backend
from rebac.models import active_relationship_model
from rebac.relationships import write_relationships

from angee.agents import grants as agent_grants
from angee.agents import models as agent_models
from angee.agents import provisioning
from angee.agents.context import ViewedRecord
from angee.agents.grants import TOOL_GRANT_RESOURCE_TYPE, tool_grant_ref
from angee.agents.models import AgentLifecycle, RuntimeStatus, ToolRole, TurnStatus
from angee.agents.protocol import PUBLIC_SOURCES_META, TOOL_EFFECT_UNCONFIRMED
from angee.agents.reader_role import RESOURCE_READER_ROLE
from angee.agents.tasks import run_session
from angee.agents.testing.drivers import RecordingSink, compiled_writer
from angee.agents_runtime_pydantic import toolsets as toolsets_module
from angee.agents_runtime_pydantic.acp import ToolEvidence, TrackedToolUpdates, TurnCheckpoint
from angee.agents_runtime_pydantic.runner import (
    _BINARY_CONTENT_OMITTED,
    _TOOL_RESULT_OMITTED,
    _bounded_history,
    _without_binary_content,
)
from angee.agents_runtime_pydantic.toolsets import (
    MAX_TOOL_RESULT_CHARS,
    TOOL_RESULT_TRUNCATED,
    AngeeToolset,
    ToolGrantAccess,
)
from angee.mcp.graphql import ACTOR_EXECUTION_META, require_actor_tool
from angee.mcp.protocol import VIEW_DEFAULTS_META
from angee.mcp.testing.resources import ResourceToolSchemas as _FakeSchemas
from angee.mcp.testing.resources import probe_resource as _resource
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG, RESOURCE_READER_TOOL_TAG

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")
User = get_user_model()


def _registered_server(*functions: Any) -> FastMCP:
    """Register actor-only reader functions."""

    server = FastMCP(name="agent-tooling-test")
    for function in functions:
        tool = Tool.from_function(
            function,
            annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
            meta=ACTOR_EXECUTION_META,
        )
        server.add_tool(tool)
    return server


def _native_context() -> SimpleNamespace:
    return SimpleNamespace(max_retries=2, tool_call_approved=False, tool_call_id="native")


def _call_native(native, name, args, ctx, tool):
    admission = native.access.execution.open_call(ctx.tool_call_id, title=name, raw_input=args)
    with toolsets_module.current_admission.set(admission):
        return async_to_sync(native.call_tool)(name, args, ctx, tool)


def test_grant_advertisement_shares_one_accessible_lookup(db: None) -> None:
    """Concurrent native/external advertisement consumes one cached ``accessible`` lookup."""

    agent = SubjectRef.of("auth/user", "one")
    access = ToolGrantAccess(agent, execution=RecordingSink())

    async def read_twice() -> tuple[frozenset[str], frozenset[str]]:
        first, second = await asyncio.gather(access.granted_ids(), access.granted_ids())
        return first, second

    async_to_sync(ToolGrantAccess(agent, execution=RecordingSink()).granted_ids)()  # warm the per-process caches
    with CaptureQueriesContext(connection) as single:
        alone = async_to_sync(ToolGrantAccess(agent, execution=RecordingSink()).granted_ids)()
    with CaptureQueriesContext(connection) as shared:
        assert async_to_sync(read_twice)() == (alone, alone)
    assert len(shared) == len(single) > 0


def test_session_tool_mask_blocks_stale_execution_and_scopes_discovery(
    db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = User.objects.create_user(username="session-tool-mask-owner")
    with system_context(reason="fixtures.load"):
        agent = Agent.objects.create(
            name="Session tools", owner=owner, runtime_class="pydantic", runtime_status="running",
        )
        server = MCPServer.objects.builtin(create=True)
        tool = MCPTool.objects.create(server=server, name="lookup")
        unselected = MCPTool.objects.create(server=server, name="unselected")
        write_tool = MCPTool.objects.create(server=server, name="write_probe")
        agent.mcp_tools.add(tool, write_tool)
        other_agent = Agent.objects.create(name="Also selects lookup", owner=owner)
        other_agent.mcp_tools.add(tool)
    first = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    second = AgentSession.objects.start(agent, actor=owner, user=owner, context={})

    def lookup() -> str:
        return "Tool result"

    def unselected_tool() -> str:
        pytest.fail("Unselected tool ran")

    registry = _registered_server(lookup)
    registry.add_tool(compiled_writer("write_probe"))
    registry.add_tool(Tool.from_function(
        unselected_tool, name="unselected",
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False), meta=ACTOR_EXECUTION_META,
    ))
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    assert [(row.pk, enabled) for row, enabled in first.tool_choices(owner)] == [
        (tool.pk, True), (write_tool.pk, True),
    ]
    principal = agent.principal_subject()
    with actor_context(principal):
        native = toolsets_module.toolsets_for_session(first, RecordingSink())[0]
    context = _native_context()
    advertised = async_to_sync(native.get_tools)(context)
    assert set(advertised) == {"lookup", "write_probe"}

    first.set_tool_enabled(str(tool.sqid), False, actor=owner)
    assert [(row.pk, enabled) for row, enabled in first.tool_choices(owner)] == [
        (tool.pk, False), (write_tool.pk, True),
    ]
    with actor_context(principal):
        assert set(async_to_sync(native.get_tools)(context)) == {"write_probe"}
        with pytest.raises(ModelRetry, match="no longer have permission"):
            _call_native(native, "lookup", {}, context, advertised["lookup"])
        other_native = toolsets_module.toolsets_for_session(second, RecordingSink())[0]
        assert set(async_to_sync(other_native.get_tools)(context)) == {"lookup", "write_probe"}

    with pytest.raises(ValidationError, match="eligible tool"):
        first.set_tool_enabled(str(unselected.sqid), True, actor=owner)
    first.set_tool_enabled(str(tool.sqid), True, actor=owner)
    with actor_context(principal):
        assert set(async_to_sync(native.get_tools)(context)) == {"lookup", "write_probe"}
        assert _call_native(native, "lookup", {}, context, advertised["lookup"]) == "Tool result"
    with system_context(reason="test runtime posture changes after tool advertisement"):
        Agent.objects.filter(pk=agent.pk).update(runtime_class="pydantic_restricted")
    with actor_context(principal), pytest.raises(ModelRetry, match="no longer have permission"):
        _call_native(native, "write_probe", {}, context, advertised["write_probe"])


def test_native_tool_grants_run_as_agent_service_user_and_regate(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2M grants advertise live tools and every call runs as the agent's user."""

    del db
    owner = User.objects.create_user(username="native-tool-owner")
    other = User.objects.create_user(username="native-tool-other")
    with system_context(reason="test native tool setup"):
        agent = Agent.objects.create(
            name="Native Tool Agent", owner=owner, runtime_class="pydantic", runtime_status="running",
        )
        other_agent = Agent.objects.create(
            name="Separate Tool Agent", owner=owner, runtime_class="pydantic", runtime_status="running",
        )
        server_row = MCPServer.objects.create(name="native", config={"builtin": "angee"})
    Agent.objects.with_actor(owner).get(pk=agent.pk).grant_record_access("commenter", other)
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    shared_agent_session = AgentSession.objects.start(agent, actor=other, user=other, context={})
    AgentSession.objects.start(other_agent, actor=owner, user=owner, context={})
    own_session_ids = {str(session.sqid), str(shared_agent_session.sqid)}

    async def read_sessions() -> list[str]:
        def visible() -> list[str]:
            return [str(value) for value in AgentSession.objects.order_by("sqid").values_list("sqid", flat=True)]

        return await sync_to_async(visible, thread_sensitive=True)()

    registry = _registered_server(read_sessions)
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)

    with system_context(reason="fixtures.load"):
        read_row = MCPTool.objects.create(server=server_row, name="read_sessions")

    server_sqid = str(server_row.sqid)
    native = AngeeToolset(ToolGrantAccess(agent.principal_subject(), execution=RecordingSink()), server_sqid)
    assert async_to_sync(native.get_tools)(_native_context()) == {}

    with actor_context(agent.principal_subject()):
        assert {str(sqid) for sqid in AgentSession.objects.values_list("sqid", flat=True)} == own_session_ids

    with system_context(reason="test native tool grants"):
        agent.mcp_tools.add(read_row)

    assert not active_relationship_model().objects.filter(
        resource_type=TOOL_GRANT_RESOURCE_TYPE,
        resource_id=str(read_row.pk),
        relation="grantee",
        subject_type="auth/user",
        subject_id=agent.principal_subject().subject_id,
    ).exists()

    native = AngeeToolset(ToolGrantAccess(agent.principal_subject(), execution=RecordingSink()), server_sqid)
    advertised = async_to_sync(native.get_tools)(_native_context())
    assert set(advertised) == {"read_sessions"}
    assert all(tool.tool_def.defer_loading for tool in advertised.values())

    agent_rows = _call_native(
        native,
        "read_sessions",
        {},
        _native_context(),
        advertised["read_sessions"],
    )
    assert set(agent_rows) == own_session_ids

    with system_context(reason="test native tool revocation"):
        agent.mcp_tools.remove(read_row)
    with pytest.raises(ModelRetry, match="no longer have permission"):
        _call_native(
            native,
            "read_sessions",
            {},
            _native_context(),
            advertised["read_sessions"],
        )


@pytest.mark.parametrize("remote_error", [False, True])
def test_general_turn_discovers_granted_tools_without_the_reader_bundle(
    remote_error: bool,
    transactional_db: None, capture_tasks: list[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tool discovery respects native grants and remote selection independently of reader grants."""

    del transactional_db, capture_tasks
    owner = User.objects.create_user(username="tool-search-owner")
    with system_context(reason="fixtures.load"):
        agent = Agent.objects.create(
            name="Tool Search Agent", owner=owner, runtime_class="pydantic", resource_reader=False,
            lifecycle=AgentLifecycle.READY, runtime_status=RuntimeStatus.RUNNING,
        )
        builtin = MCPServer.objects.builtin(create=True)
        external = MCPServer.objects.create(name="remote-search", url="https://remote.example/mcp")
        agent.mcp_servers.add(external)
        for server, name, granted in (
            (builtin, "native_shortcut", True),
            (builtin, "native_lookup", True),
            (builtin, "native_forbidden", False),
            (builtin, "forbidden_shortcut", False),
            (external, "remote_lookup", True),
            (external, "remote_forbidden", False),
        ):
            row = MCPTool.objects.create(server=server, name=name)
            if granted:
                agent.mcp_tools.add(row)
    principal = agent.principal_subject()
    called: list[str] = []

    def native_shortcut() -> str:
        assert current_actor() == principal
        called.append("native_shortcut")
        return "Shortcut"

    def native_lookup() -> str:
        """Look up native probe data."""
        assert current_actor() == principal
        called.append("native_lookup")
        return "Native"

    def forbidden() -> str:
        """Look up restricted probe data."""
        pytest.fail("An ungranted tool ran.")

    registry = _registered_server(native_lookup)
    for name, body, tags in (
        ("native_shortcut", native_shortcut, {ALWAYS_LOADED_TOOL_TAG}),
        ("native_forbidden", forbidden, set()),
        ("forbidden_shortcut", forbidden, {ALWAYS_LOADED_TOOL_TAG}),
    ):
        registry.add_tool(Tool.from_function(
            body, name=name, tags=tags,
            annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False), meta=ACTOR_EXECUTION_META,
        ))
    remote = FastMCP(name="remote-search-test")

    @remote.tool
    def remote_lookup() -> str:
        """Look up remote probe data."""
        called.append("remote_lookup")
        if remote_error:
            raise ToolError("Remote refused to report a result.")
        return "Remote"

    remote.tool(forbidden, name="remote_forbidden")
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    monkeypatch.setattr(
        toolsets_module,
        "StreamableHttpTransport",
        lambda _url, **kwargs: FastMCPTransport(remote),
    )

    visible_requests: list[set[str]] = []
    core = {"native_shortcut", "search_tools"}
    discovered = {"native_lookup", "remote_lookup"}

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        visible = {tool.name for tool in info.function_tools}
        visible_requests.append(visible)
        latest = messages[-1]
        assert isinstance(latest, ModelRequest)
        if len(visible_requests) == 1:
            assert visible == core
            yield {
                0: DeltaToolCall(name="native_shortcut", json_args="{}"),
                1: DeltaToolCall(
                    name="search_tools",
                    json_args='{"queries":["native_lookup","remote_lookup","native_forbidden","remote_forbidden"]}',
                ),
            }
        elif len(visible_requests) == 2:
            assert visible == core | discovered
            found = next(part for part in latest.parts if isinstance(part, ToolSearchReturnPart))
            assert {match["name"] for match in found.discovered_tools} == discovered
            yield {0: DeltaToolCall(name="native_forbidden", json_args="{}")}
        elif len(visible_requests) == 3:
            assert any(
                isinstance(part, ToolReturnPart) and part.tool_name == "native_forbidden"
                and part.retry is not None and part.retry.cause == "unknown_tool"
                for part in latest.parts
            )
            yield {
                0: DeltaToolCall(name="native_lookup", json_args="{}"),
                1: DeltaToolCall(name="remote_lookup", json_args="{}"),
            }
        else:
            assert {
                part.tool_name for part in latest.parts
                if isinstance(part, ToolReturnPart) and part.outcome == "success"
            } == discovered
            if remote_error:
                remote_part = next(part for part in latest.parts if part.tool_name == "remote_lookup")
                assert remote_part.content == TOOL_EFFECT_UNCONFIRMED
            yield "Done."

    model = FunctionModel(stream_function=respond, profile=ModelProfile(supported_native_tools=frozenset()))
    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: model)
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    turn = session.post("Use the available probe tools.", actor=owner)
    run_session.run(session.pk)
    with system_context(reason="test tool search outcome"):
        turn.refresh_from_db()
    assert (turn.status, turn.text) == (TurnStatus.COMPLETED, "Done."), turn.error
    assert visible_requests == [core, core | discovered, core | discovered, core | discovered]
    assert sorted(called) == ["native_lookup", "native_shortcut", "remote_lookup"]
    assert turn.has_unknown_effects(turn.effective_updates(turn.updates)) == remote_error


def test_discovered_tools_use_catalogue_approval_for_direct_and_selected_grants(
    db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approval follows the granted catalogue row through discovery and native resumption."""

    del db
    owner = User.objects.create_user(username="tool-approval-owner")
    calls: list[str] = []

    def probe() -> str:
        """Run after approval."""
        calls.append("ran")
        return "Approved."

    registry = FastMCP(name="native-approval-test")
    remote = FastMCP(name="remote-approval-test")
    with system_context(reason="fixtures.load"):
        agent = Agent.objects.create(
            name="Tool Approval Agent", owner=owner, runtime_class="pydantic", resource_reader=False,
            lifecycle=AgentLifecycle.READY, runtime_status=RuntimeStatus.RUNNING,
        )
        builtin = MCPServer.objects.builtin(create=True)
        external = MCPServer.objects.create(name="remote-approval", url="https://remote.example/mcp")
        agent.mcp_servers.add(external)
        for server, name, selected in (
            (builtin, "direct_approval", False),
            (builtin, "selected_approval", True),
            (external, "remote_approval", True),
            (external, "unselected_approval", False),
        ):
            row = MCPTool.objects.create(server=server, name=name, requires_approval=True)
            if selected:
                agent.mcp_tools.add(row)
            else:
                write_relationships([
                    RelationshipTuple(
                        resource=to_object_ref(row), relation="grantee", subject=agent.principal_subject(),
                    ),
                ])
            if server == builtin:
                registry.add_tool(Tool.from_function(
                    probe, name=name,
                    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False), meta=ACTOR_EXECUTION_META,
                ))
            else:
                remote.tool(probe, name=name)

    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    monkeypatch.setattr(
        toolsets_module,
        "StreamableHttpTransport",
        lambda _url, **kwargs: FastMCPTransport(remote),
    )
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    expected = {"direct_approval", "selected_approval", "remote_approval"}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        latest = messages[-1]
        assert isinstance(latest, ModelRequest)
        if len(messages) == 1:
            assert {tool.name for tool in info.function_tools} == {"search_tools"}
            return ModelResponse(parts=[ToolCallPart("search_tools", {"queries": ["approval"]})])
        discovered = next((part for part in latest.parts if isinstance(part, ToolSearchReturnPart)), None)
        if discovered is not None:
            assert {match["name"] for match in discovered.discovered_tools} == expected
            assert {tool.name for tool in info.function_tools if tool.kind == "unapproved"} == expected
            return ModelResponse(parts=[ToolCallPart(name, {}) for name in sorted(expected)])
        assert {
            part.tool_name for part in latest.parts if isinstance(part, ToolReturnPart) and part.outcome == "success"
        } == expected
        return ModelResponse(parts=[TextPart("Done.")])

    def native_agent():
        sink = RecordingSink()
        return PydanticAgent(
            FunctionModel(respond, profile=ModelProfile(supported_native_tools=frozenset())),
            toolsets=toolsets_module.toolsets_for_session(session, sink),
            capabilities=[ToolEvidence(TrackedToolUpdates(sink)), TurnCheckpoint(sink)],
            output_type=(str, DeferredToolRequests),
        )

    with actor_context(agent.principal_subject()):
        assert not agent_grants.http_tool_names(agent.principal_subject(), ("direct_approval", "selected_approval"))
        pending = async_to_sync(native_agent().run)("Discover and run the approval tools.")
        assert isinstance(pending.output, DeferredToolRequests)
        assert {call.tool_name for call in pending.output.approvals} == expected
        assert calls == []

        approved = DeferredToolResults(approvals={call.tool_call_id: True for call in pending.output.approvals})
        outcome = async_to_sync(native_agent().run)(
            None, message_history=pending.all_messages(), deferred_tool_results=approved,
        )
    assert outcome.output == "Done."
    assert calls == ["ran"] * len(expected)


def test_toolrole_and_group_grantee_paths(
    db: None,
) -> None:
    """Advertisement resolves toolrole and group arms under the service user."""

    del db
    owner = User.objects.create_user(username="tool-bundle-owner")
    with system_context(reason="fixtures.load"):
        agent = Agent.objects.create(name="Tool Bundle Agent", owner=owner)
        human = User.objects.create_user(username="tool-bundle-human", kind="person")
        group = apps.get_model("iam", "Group").objects.create(name="research")
        server = MCPServer.objects.create(name="bundle-server")
        MCPTool.objects.create(server=server, name="role_reader")
        MCPTool.objects.create(server=server, name="group_reader")
        role_ref = tool_grant_ref(str(server.sqid), "role_reader")
        group_ref = tool_grant_ref(str(server.sqid), "group_reader")
        write_relationships(
            [
                RelationshipTuple(
                    resource=ObjectRef("agents/toolrole", "readers"),
                    relation="member",
                    subject=agent.principal_subject(),
                ),
                RelationshipTuple(
                    resource=ObjectRef("agents/toolrole", "readers"),
                    relation="member",
                    subject=to_subject_ref(human),
                ),
                RelationshipTuple(
                    resource=role_ref,
                    relation="role",
                    subject=SubjectRef.of("agents/toolrole", "readers"),
                ),
                RelationshipTuple(
                    resource=to_object_ref(group),
                    relation="member",
                    subject=agent.principal_subject(),
                ),
                RelationshipTuple(
                    resource=group_ref,
                    relation="grantee",
                    subject=to_subject_ref(group),
                ),
            ]
        )

    advertised = frozenset(
        backend().accessible(
            subject=agent.principal_subject(),
            action="use",
            resource_type=TOOL_GRANT_RESOURCE_TYPE,
        )
    )
    assert advertised == {role_ref.resource_id, group_ref.resource_id}
    assert backend().check_access(subject=to_subject_ref(human), action="use", resource=role_ref).allowed


def test_server_qualified_grants_do_not_collide(db: None) -> None:
    """Same-named tools on two servers grant and revoke independently."""

    del db
    owner = User.objects.create_user(username="qualified-grants-owner")
    with system_context(reason="fixtures.load"):
        agent = Agent.objects.create(name="Qualified Grants", owner=owner)
        first = MCPServer.objects.create(name="qualified-first")
        second = MCPServer.objects.create(name="qualified-second")
        first_tool = MCPTool.objects.create(server=first, name="search")
        second_tool = MCPTool.objects.create(server=second, name="search")
        agent.mcp_tools.add(first_tool, second_tool)

    first_ref = tool_grant_ref(str(first.sqid), "search")
    second_ref = tool_grant_ref(str(second.sqid), "search")
    assert frozenset(
        backend().accessible(
            subject=agent.principal_subject(),
            action="use",
            resource_type=TOOL_GRANT_RESOURCE_TYPE,
        )
    ) == {first_ref.resource_id, second_ref.resource_id}

    with system_context(reason="test qualified grant revoke"):
        agent.mcp_tools.remove(first_tool)
    assert not backend().check_access(
        subject=agent.principal_subject(), action="use", resource=first_ref
    ).allowed
    assert backend().check_access(
        subject=agent.principal_subject(), action="use", resource=second_ref
    ).allowed


def test_tool_grant_identity_is_the_catalogue_primary_key(db: None) -> None:
    """Renaming catalogue metadata preserves the PK-backed authorization identity."""

    del db
    with system_context(reason="fixtures.load"):
        server = MCPServer.objects.create(name="identity-server")
        tool = MCPTool.objects.create(server=server, name="search")
        assert tool_grant_ref(str(server.sqid), "search").resource_id == str(tool.pk)
        tool.name = "renamed"
        tool.save(update_fields=("name",))
        assert tool_grant_ref(str(server.sqid), "renamed").resource_id == str(tool.pk)

        bulk_tool = MCPTool(server=server, name="bulk-search")
        MCPTool.objects.bulk_create((bulk_tool,))
        assert tool_grant_ref(str(server.sqid), "bulk-search").resource_id == str(bulk_tool.pk)


def test_builtin_server_manager_adopts_refuses_and_requires_one_row(db: None) -> None:
    """The manager adopts an authored builtin, refuses a foreign name, and never picks among two."""

    del db
    with system_context(reason="test builtin server manager"):
        with pytest.raises(ImproperlyConfigured, match="found 0"):
            MCPServer.objects.builtin()
        external = MCPServer.objects.create(name="angee", config={})
        with pytest.raises(ImproperlyConfigured, match="external server"):
            MCPServer.objects.builtin(create=True)
        assert MCPServer.system_queryset().count() == 1

        external.delete()
        authored = MCPServer.objects.create(name="Authored builtin", config={"builtin": "angee"})
        assert MCPServer.objects.builtin(create=True).pk == authored.pk
        assert MCPServer.system_queryset().count() == 1

        MCPServer.objects.create(name="Second builtin", config={"builtin": "angee"})
        with pytest.raises(ImproperlyConfigured, match="found 2"):
            MCPServer.objects.builtin(create=True)


def test_m2m_grant_write_is_discarded_with_rolled_back_edit(db: None) -> None:
    """The on-commit mirror cannot outlive a rolled-back Agent.mcp_tools edit."""

    del db
    owner = User.objects.create_user(username="rolled-back-grant-owner")
    with system_context(reason="fixtures.load"):
        agent = Agent.objects.create(name="Rolled Back Grant", owner=owner)
        server = MCPServer.objects.create(name="rolled-back-server")
        tool = MCPTool.objects.create(server=server, name="rolled_back_tool")

    with system_context(reason="test rolled back grant edit"), transaction.atomic():
        agent.mcp_tools.add(tool)
        transaction.set_rollback(True)

    assert not backend().check_access(
        subject=agent.principal_subject(),
        action="use",
        resource=tool_grant_ref(str(server.sqid), tool.name),
    ).allowed


def test_tool_grants_enumerate_the_canonical_catalogue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Advertisement uses the model-backed catalogue for every subject."""

    class CatalogueBackend:
        def grants_all(self, **kwargs: Any) -> bool:
            del kwargs
            raise AssertionError("model-backed grants do not need a universal sentinel")

        def accessible(self, **kwargs: Any) -> Any:
            assert kwargs == {
                "subject": SubjectRef.of("auth/user", "admin-agent"),
                "action": "use",
                "resource_type": TOOL_GRANT_RESOURCE_TYPE,
            }
            return ("mcp_one.search", "mcp_two.fetch")

    monkeypatch.setattr(agent_grants, "backend", lambda: CatalogueBackend())
    assert agent_grants.accessible_tool_grant_ids(SubjectRef.of("auth/user", "admin-agent")) == frozenset(
        {"mcp_one.search", "mcp_two.fetch"}
    )


def test_builtin_catalogue_sync_is_deterministic_and_seeds_reader_bundle(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live code projects to MCPTool rows and one sync-owned reader role grant set."""

    del db
    owner = User.objects.create_user(username="catalogue-sync-owner")
    with system_context(reason="fixtures.load"):
        agent = Agent.objects.create(name="Catalogue Sync", owner=owner)
        server = MCPServer.objects.create(name="builtin-catalogue", config={"builtin": "angee"})
        MCPTool.objects.create(server=server, name="stale_tool")

    def query_records(search: str = "") -> dict[str, str]:
        """Query records in the generated-reader bundle."""

        return {"search": search}

    registry = FastMCP(name="catalogue-sync")
    registry.add_tool(
        Tool.from_function(
            query_records,
            annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
            tags={RESOURCE_READER_TOOL_TAG},
        )
    )
    registry.add_tool(compiled_writer("write_records"))
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)

    assert MCPTool.objects.sync_builtin() == 2
    assert MCPTool.objects.sync_builtin() == 2
    with system_context(reason="test builtin catalogue verify"):
        rows = list(MCPTool.objects.filter(server=server).order_by("name"))
    assert [row.name for row in rows] == ["query_records", "write_records"]
    assert rows[0].description == query_records.__doc__
    assert rows[0].input_schema["properties"]["search"]["type"] == "string"

    reader_grant = active_relationship_model().objects.get(
        resource_type=TOOL_GRANT_RESOURCE_TYPE,
        resource_id=tool_grant_ref(str(server.sqid), "query_records").resource_id,
        subject_type=RESOURCE_READER_ROLE.resource_type,
        subject_id=RESOURCE_READER_ROLE.resource_id,
    )
    assert reader_grant.relation == "role"
    assert reader_grant.optional_subject_relation == ""

    with system_context(reason="test builtin reader membership"):
        write_relationships(
            [
                RelationshipTuple(
                    resource=RESOURCE_READER_ROLE,
                    relation="member",
                    subject=agent.principal_subject(),
                )
            ]
        )
    assert frozenset(
        backend().accessible(
            subject=agent.principal_subject(),
            action="use",
            resource_type=TOOL_GRANT_RESOURCE_TYPE,
        )
    ) == {tool_grant_ref(str(server.sqid), "query_records").resource_id}


def test_production_reader_grant_path_advertises_and_executes_generated_tool(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sync + successful in-process provision grants, advertises, and runs a reader."""

    del db
    owner = User.objects.create_user(username="generated-reader-owner")
    with system_context(reason="test generated reader setup"):
        agent = Agent.objects.create(
            name="Generated Reader",
            owner=owner,
            runtime_class="pydantic",
        )
        session = AgentSession.objects.create(agent=agent, user=owner, title="reader session")
        server = MCPServer.objects.create(name="builtin-reader", config={"builtin": "angee"})

    from angee.graphql.schema import GraphQLSchemas
    from angee.mcp import graphql as mcp_graphql
    from angee.mcp.resource_tools import register_resource_tools

    schemas = _FakeSchemas((_resource("probes"),))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    registry = FastMCP(name="production-reader-path")
    register_resource_tools(registry)

    def open_world_probe() -> str:
        pytest.fail("An unselected open-world shortcut reached the default reader bundle.")

    registry.add_tool(Tool.from_function(
        open_world_probe,
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
        meta=ACTOR_EXECUTION_META,
        tags={ALWAYS_LOADED_TOOL_TAG},
    ))
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)

    async def execute_probe(
        schema: str,
        document: str,
        variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        assert schema == "console" and document.startswith("query ")
        assert variables == {"limit": 25}
        return {
            "probes": [
                {
                    "id": str(session.sqid),
                    "title": "owner-visible",
                    "body": "detail",
                    "optional_secret": None,
                    "status": "OPEN",
                }
            ]
        }

    monkeypatch.setattr(mcp_graphql, "execute_under_actor", execute_probe)

    MCPTool.objects.sync_builtin()
    before = AngeeToolset(
        ToolGrantAccess(agent.principal_subject(), execution=RecordingSink()),
        str(server.sqid),
    )
    before_provision = async_to_sync(before.get_tools)(_native_context())
    assert "query_probes" not in before_provision
    assert "open_world_probe" not in before_provision

    assert provisioning.provision_agent(agent) == "Provisioned in process."
    native = AngeeToolset(
        ToolGrantAccess(agent.principal_subject(), execution=RecordingSink()),
        str(server.sqid),
    )
    advertised = async_to_sync(native.get_tools)(_native_context())
    assert "query_probes" in advertised
    assert "open_world_probe" not in advertised
    result = _call_native(
        native,
        "query_probes",
        {},
        _native_context(),
        advertised["query_probes"],
    )
    assert isinstance(result, ToolReturn)
    assert [row["sqid"] for row in result.return_value] == [str(session.sqid)]
    # The reader links its returned row; the probe's title is no Django field, so the public id labels it.
    assert result.metadata == {PUBLIC_SOURCES_META: {"references": [
        {"model": "agents.ResourceToolProbe", "id": str(session.sqid), "label": str(session.sqid)},
    ]}}


def test_tool_role_anchor_is_tableless() -> None:
    """The role namespace remains abstract and cannot emit a table."""

    assert ToolRole._meta.abstract and not ToolRole._meta.managed


def test_native_tool_error_mapping_and_ceiling(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct Tool.run calls retry safely and bound their output."""

    del db
    owner = User.objects.create_user(username="native-errors-owner")
    with system_context(reason="test native errors setup"):
        agent = Agent.objects.create(name="Native Errors Agent", owner=owner)
        server_row = MCPServer.objects.create(name="native-errors", config={"builtin": "angee"})

    def huge_result() -> str:
        return "x" * (MAX_TOOL_RESULT_CHARS + 100)

    def explode_secret() -> str:
        raise RuntimeError("database password is secret")

    def typed_echo(value: int) -> int:
        return value

    def body_validation_error() -> int:
        return TypeAdapter(int).validate_python("private-body-secret")

    def read_with_sources() -> ToolResult:
        return ToolResult(
            structured_content={"status": "created"},
            meta={PUBLIC_SOURCES_META: {"queries": ["x" * MAX_TOOL_RESULT_CHARS]}},
        )

    registry = _registered_server(
        huge_result,
        explode_secret,
        typed_echo,
        body_validation_error,
        read_with_sources,
    )
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    with system_context(reason="fixtures.load"):
        rows = [
            MCPTool.objects.create(server=server_row, name=name)
            for name in ("huge_result", "explode_secret", "typed_echo", "body_validation_error", "read_with_sources")
        ]
        agent.mcp_tools.add(*rows)

    native = AngeeToolset(
        ToolGrantAccess(agent.principal_subject(), execution=RecordingSink()),
        str(server_row.sqid),
    )
    advertised = async_to_sync(native.get_tools)(_native_context())
    bounded = _call_native(native, "huge_result", {}, _native_context(), advertised["huge_result"])
    assert isinstance(bounded, str)
    assert len(bounded) == MAX_TOOL_RESULT_CHARS
    assert bounded.endswith(TOOL_RESULT_TRUNCATED)

    result = _call_native(
        native,
        "read_with_sources",
        {},
        _native_context(),
        advertised["read_with_sources"],
    )
    assert isinstance(result, ToolReturn)
    assert result.return_value == {"status": "created"}
    assert result.metadata is None
    assert "Source metadata was omitted" in result.content

    with pytest.raises(ModelRetry, match="could not be completed") as secret_error:
        _call_native(native, "explode_secret", {}, _native_context(), advertised["explode_secret"])
    assert "password" not in str(secret_error.value)

    with pytest.raises(ModelRetry, match="could not be completed") as body_error:
        _call_native(
            native,
            "body_validation_error", {}, _native_context(), advertised["body_validation_error"],
        )
    assert "private-body-secret" not in str(body_error.value)

    with pytest.raises(ModelRetry, match="Invalid tool arguments"):
        _call_native(
            native,
            "typed_echo", {"value": "not-an-int"}, _native_context(), advertised["typed_echo"]
        )


def test_native_tools_fill_view_bound_arguments_before_admission(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A view-bound argument the model omits takes the viewed record as the arguments validate.

    Validation precedes the journal's admission, so the admitted and dispatched call carry the filled value.
    """

    del db
    owner = User.objects.create_user(username="view-defaults-owner")
    with system_context(reason="test view defaults setup"):
        agent = Agent.objects.create(name="View Defaults Agent", owner=owner)
        server_row = MCPServer.objects.create(name="view-defaults", config={"builtin": "angee"})

    def search_vault(query: str, vault: str | None = None) -> dict[str, Any]:
        return {"query": query, "vault": vault}

    registry = FastMCP(name="view-defaults-test")
    registry.add_tool(Tool.from_function(
        search_vault,
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
        meta={"angee": {**ACTOR_EXECUTION_META["angee"], VIEW_DEFAULTS_META: {"vault": "knowledge/vault"}}},
    ))
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    with system_context(reason="fixtures.load"):
        agent.mcp_tools.add(MCPTool.objects.create(server=server_row, name="search_vault"))

    def advertised(viewed: ViewedRecord | None) -> tuple[AngeeToolset, Any]:
        native = AngeeToolset(
            ToolGrantAccess(agent.principal_subject(), execution=RecordingSink()), str(server_row.sqid), viewed=viewed,
        )
        return native, async_to_sync(native.get_tools)(_native_context())["search_vault"]

    native, tool = advertised(ViewedRecord(resource_type="knowledge/vault", public_id="vlt_viewed"))
    args = tool.args_validator.validate_python({"query": "q"})
    assert args == {"query": "q", "vault": "vlt_viewed"}
    assert tool.args_validator.validate_python({"query": "q", "vault": "vlt_named"})["vault"] == "vlt_named"
    # An explicit null keeps the unbound search across readable vaults.
    assert tool.args_validator.validate_python({"query": "q", "vault": None}) == {"query": "q", "vault": None}
    assert _call_native(native, "search_vault", args, _native_context(), tool) == args
    assert native.access.execution[0]["rawInput"] == args

    # No readable record (the runtime passes None) or a record of another type binds nothing.
    for other in (None, ViewedRecord(resource_type="knowledge/page", public_id="pg_open")):
        _native, unbound = advertised(other)
        assert unbound.args_validator.validate_python({"query": "q"}) == {"query": "q"}


def test_builtin_tools_declare_actor_execution_and_missing_meta_fails_closed() -> None:
    """In-process admission reads the native Tool.meta declaration, never the callable."""

    def request_bound(context: Context) -> str:
        return str(context)

    def plain_read() -> str:
        return "read"

    read_hint = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    for undeclared in (
        Tool.from_function(request_bound, annotations=read_hint),
        Tool.from_function(plain_read, annotations=read_hint),
        Tool.from_function(plain_read, annotations=read_hint, meta={"angee": {"execution_context": "request"}}),
    ):
        with pytest.raises(ImproperlyConfigured, match="actor-only execution"):
            require_actor_tool(undeclared)

    assert require_actor_tool(Tool.from_function(plain_read, annotations=read_hint, meta=ACTOR_EXECUTION_META))
    write = Tool.from_function(
        plain_read,
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False),
        meta=ACTOR_EXECUTION_META,
    )
    with pytest.raises(ImproperlyConfigured, match="compiled GraphQL mutation"):
        require_actor_tool(write)
    with pytest.raises(ImproperlyConfigured, match="readOnlyHint"):
        require_actor_tool(Tool.from_function(plain_read, meta=ACTOR_EXECUTION_META))
    with pytest.raises(ImproperlyConfigured, match="openWorldHint"):
        require_actor_tool(Tool.from_function(
            plain_read, annotations=ToolAnnotations(readOnlyHint=True), meta=ACTOR_EXECUTION_META,
        ))


def test_graphql_read_hint_cannot_override_structural_mutation_posture(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mutation mislabeled read-only is rejected before owner-attributed execution."""

    del db
    owner = User.objects.create_user(username="structural-posture-owner")
    with system_context(reason="fixtures.load"):
        agent = Agent.objects.create(name="Structural Posture", owner=owner)
        server = MCPServer.objects.create(name="structural-posture", config={"builtin": "angee"})
        row = MCPTool.objects.create(server=server, name="lying_graphql_write")
        agent.mcp_tools.add(row)
    registered = compiled_writer("lying_graphql_write")
    registered.annotations = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    registry = FastMCP(name="structural-posture")
    registry.add_tool(registered)
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)

    native = AngeeToolset(
        ToolGrantAccess(agent.principal_subject(), execution=RecordingSink()),
        str(server.sqid),
    )
    with patch("angee.mcp.graphql.execute_under_actor") as execute:
        with pytest.raises(ImproperlyConfigured, match="disagrees with its mutation"):
            async_to_sync(native.get_tools)(_native_context())
        execute.assert_not_called()


def test_tool_search_activation_replays_from_compacted_history() -> None:
    """Replay preserves a typed search result or drops its whole exchange if it exceeds the budget."""

    async def query_sessions() -> str:
        """Query persisted agent sessions."""

        return "sessions"

    wrapped = ToolSearch().get_wrapper_toolset(FunctionToolset([query_sessions], defer_loading=True))
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), max_retries=1)
    initial = async_to_sync(wrapped.get_tools)(ctx)
    assert initial["query_sessions"].tool_def.defer_loading is True
    assert not ctx.is_tool_available(initial["query_sessions"].tool_def)
    assert "search_tools" in initial

    found = async_to_sync(wrapped.call_tool)(
        "search_tools",
        {"queries": ["sessions"]},
        ctx,
        initial["search_tools"],
    )
    history: list[ModelMessage] = [
        ModelRequest.user_text_prompt("Look up sessions."),
        ModelResponse(parts=[ToolSearchCallPart(args={"queries": ["sessions"]}, tool_call_id="search-call")]),
        ModelRequest(parts=[ToolSearchReturnPart(content=found, tool_call_id="search-call")]),
        ModelResponse(parts=[ToolCallPart("query_sessions", {}, tool_call_id="query-call")]),
        ModelRequest(parts=[ToolReturnPart("query_sessions", "x" * 5_000, tool_call_id="query-call")]),
        ModelResponse(parts=[TextPart("Found the sessions.")]),
    ]
    persisted = ModelMessagesTypeAdapter.dump_json(_bounded_history(history, budget=4_000, compact_latest=True))
    assert _TOOL_RESULT_OMITTED.encode() in persisted
    assert len(persisted) <= 4_000
    replayed = ModelMessagesTypeAdapter.validate_json(persisted)
    next_ctx = dataclasses.replace(ctx, discovered_tool_names=parse_discovered_tools(replayed))
    activated = async_to_sync(wrapped.get_tools)(next_ctx)

    # The authored `defer_loading` stays set; history-derived discovery owns current visibility.
    assert next_ctx.discovered_tool_names == {"query_sessions"}
    assert activated["query_sessions"].tool_def.defer_loading is True
    assert next_ctx.is_tool_available(activated["query_sessions"].tool_def)

    dialogue = _bounded_history(history, budget=1_800, compact_latest=True)
    assert len(dialogue) == 2
    assert len(ModelMessagesTypeAdapter.dump_json(dialogue)) <= 1_800
    assert isinstance(dialogue[-1], ModelResponse) and "Found the sessions." in dialogue[-1].text
    assert not any(isinstance(part, ToolCallPart | ToolReturnPart) for message in dialogue for part in message.parts)


def test_binary_tool_content_is_removed_before_replay_persistence() -> None:
    """Raw tool bytes never survive the runner's replay-state projection."""

    messages = [
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="binary_probe",
                    content=BinaryContent(b"raw-secret-bytes", media_type="application/octet-stream"),
                    tool_call_id="binary-call",
                )
            ]
        )
    ]

    persisted = to_jsonable_python(_without_binary_content(messages))
    assert _BINARY_CONTENT_OMITTED in str(persisted)
    assert "raw-secret-bytes" not in str(persisted)
    ModelMessagesTypeAdapter.validate_python(persisted)
