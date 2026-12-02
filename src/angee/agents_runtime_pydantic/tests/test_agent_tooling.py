"""End-to-end contracts for REBAC-gated native agent tools."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, models, transaction
from django.test.utils import CaptureQueriesContext
from fastmcp import Context, FastMCP
from fastmcp.tools import Tool, ToolResult
from mcp.types import ToolAnnotations
from pydantic import TypeAdapter
from pydantic_ai import RunContext
from pydantic_ai.capabilities import ToolSearch
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ToolReturn,
    ToolReturnPart,
    ToolSearchReturnPart,
)
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets._tool_search import parse_discovered_tools
from pydantic_ai.toolsets.function import FunctionToolset
from pydantic_ai.usage import RunUsage
from pydantic_core import to_jsonable_python
from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    actor_context,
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
from angee.agents.grants import TOOL_GRANT_RESOURCE_TYPE, tool_grant_ref
from angee.agents.models import ToolRole
from angee.agents.protocol import PUBLIC_SOURCES_META
from angee.agents.reader_role import RESOURCE_READER_ROLE
from angee.agents_runtime_pydantic import toolsets as toolsets_module
from angee.agents_runtime_pydantic.runner import _BINARY_CONTENT_OMITTED, _without_binary_content
from angee.agents_runtime_pydantic.toolsets import (
    MAX_TOOL_RESULT_CHARS,
    TOOL_RESULT_TRUNCATED,
    AngeeToolset,
    ToolGrantAccess,
)
from angee.base.models.audit import AuditMixin
from angee.mcp.graphql import ACTOR_EXECUTION_META, _CompiledTool, require_actor_tool
from angee.mcp.testing.resources import ResourceToolSchemas as _FakeSchemas
from angee.mcp.testing.resources import probe_resource as _resource
from angee.mcp.tool_tags import RESOURCE_READER_TOOL_TAG

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")
User = get_user_model()


class AgentToolWriteProbe(AuditMixin, models.Model):
    """A neutral audit row proving which user an in-process write attributes."""

    label = models.CharField(max_length=100)

    class Meta:
        app_label = "agents"
        db_table = "test_agents_tool_write_probe"


def _registered_server(*functions: tuple[Any, bool]) -> FastMCP:
    """Return a FastMCP registry whose actor-only functions declare read/write posture."""

    server = FastMCP(name="agent-tooling-test")
    for function, read_only in functions:
        server.add_tool(
            Tool.from_function(
                function,
                annotations=ToolAnnotations(readOnlyHint=read_only),
                meta=ACTOR_EXECUTION_META,
            )
        )
    return server


def _native_context() -> SimpleNamespace:
    """Return the one RunContext field native advertisement consumes."""

    return SimpleNamespace(max_retries=2, tool_call_approved=False)


def test_grant_advertisement_shares_one_accessible_lookup(db: None) -> None:
    """Concurrent native/external advertisement consumes one cached ``accessible`` lookup."""

    agent = SubjectRef.of("auth/user", "one")
    access = ToolGrantAccess(agent)

    async def read_twice() -> tuple[frozenset[str], frozenset[str]]:
        first, second = await asyncio.gather(access.granted_ids(), access.granted_ids())
        return first, second

    async_to_sync(ToolGrantAccess(agent).granted_ids)()  # warm the per-process caches
    with CaptureQueriesContext(connection) as single:
        alone = async_to_sync(ToolGrantAccess(agent).granted_ids)()
    with CaptureQueriesContext(connection) as shared:
        assert async_to_sync(read_twice)() == (alone, alone)
    assert len(shared) == len(single) > 0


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
    Agent.objects.with_actor(owner).get(pk=agent.pk).grant_record_access("caller", other)
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    shared_agent_session = AgentSession.objects.start(agent, actor=other, user=other, context={})
    AgentSession.objects.start(other_agent, actor=owner, user=owner, context={})
    own_session_ids = {str(session.sqid), str(shared_agent_session.sqid)}

    async def read_sessions() -> list[str]:
        def visible() -> list[str]:
            return [str(value) for value in AgentSession.objects.order_by("sqid").values_list("sqid", flat=True)]

        return await sync_to_async(visible, thread_sensitive=True)()

    async def write_probe(label: str) -> dict[str, int | None]:
        probe = await sync_to_async(AgentToolWriteProbe.objects.create, thread_sensitive=True)(label=label)
        return {"created_by_id": probe.created_by_id}

    registry = _registered_server((read_sessions, True), (write_probe, False))
    monkeypatch.setattr(toolsets_module, "mcp_server", lambda: registry)

    with system_context(reason="test native tool catalogue"):
        read_row = MCPTool.objects.create(server=server_row, name="read_sessions")
        write_row = MCPTool.objects.create(server=server_row, name="write_probe")

    server_sqid = str(server_row.sqid)
    native = AngeeToolset(session, ToolGrantAccess(agent.principal_subject()), server_sqid)
    assert async_to_sync(native.get_tools)(_native_context()) == {}

    with actor_context(agent.principal_subject()):
        assert {str(sqid) for sqid in AgentSession.objects.values_list("sqid", flat=True)} == own_session_ids

    with system_context(reason="test native tool grants"):
        agent.mcp_tools.add(read_row, write_row)

    assert not active_relationship_model().objects.filter(
        resource_type=TOOL_GRANT_RESOURCE_TYPE,
        resource_id=str(read_row.pk),
        relation="grantee",
        subject_type="auth/user",
        subject_id=agent.principal_subject().subject_id,
    ).exists()

    native = AngeeToolset(session, ToolGrantAccess(agent.principal_subject()), server_sqid)
    advertised = async_to_sync(native.get_tools)(_native_context())
    assert set(advertised) == {"read_sessions", "write_probe"}
    assert all(tool.tool_def.defer_loading for tool in advertised.values())

    agent_rows = async_to_sync(native.call_tool)(
        "read_sessions",
        {},
        _native_context(),
        advertised["read_sessions"],
    )
    assert set(agent_rows) == own_session_ids

    written = async_to_sync(native.call_tool)(
        "write_probe",
        {"label": "agent-authored"},
        _native_context(),
        advertised["write_probe"],
    )
    assert written == {"created_by_id": agent.user_id}
    assert written["created_by_id"] != owner.pk

    with system_context(reason="test native tool revocation"):
        agent.mcp_tools.remove(read_row)
    with pytest.raises(ModelRetry, match="no longer have permission"):
        async_to_sync(native.call_tool)(
            "read_sessions",
            {},
            _native_context(),
            advertised["read_sessions"],
        )


def test_toolrole_and_group_grantee_paths(
    db: None,
) -> None:
    """Advertisement resolves toolrole and group arms under the service user."""

    del db
    owner = User.objects.create_user(username="tool-bundle-owner")
    with system_context(reason="test tool bundle setup"):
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
                    resource=ObjectRef("agents/toolrole", "reader_members"),
                    relation="member",
                    subject=agent.principal_subject(),
                ),
                RelationshipTuple(
                    resource=ObjectRef("agents/toolrole", "reader_members"),
                    relation="member",
                    subject=to_subject_ref(human),
                ),
                RelationshipTuple(
                    resource=ObjectRef("agents/toolrole", "readers"),
                    relation="includes",
                    subject=SubjectRef.of("agents/toolrole", "reader_members"),
                ),
                RelationshipTuple(
                    resource=role_ref,
                    relation="role",
                    subject=SubjectRef.of("agents/toolrole", "readers"),
                ),
                RelationshipTuple(
                    resource=role_ref,
                    relation="approver",
                    subject=to_subject_ref(human),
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
    assert backend().check_access(
        subject=to_subject_ref(human),
        action="use_approved",
        resource=role_ref,
    ).allowed
    assert not backend().check_access(
        subject=agent.principal_subject(),
        action="use_approved",
        resource=role_ref,
    ).allowed


def test_server_qualified_grants_do_not_collide(db: None) -> None:
    """Same-named tools on two servers grant and revoke independently."""

    del db
    owner = User.objects.create_user(username="qualified-grants-owner")
    with system_context(reason="test qualified grants setup"):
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
    with system_context(reason="test tool identity"):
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
    with system_context(reason="test rolled back grant setup"):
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
    with system_context(reason="test builtin catalogue setup"):
        agent = Agent.objects.create(name="Catalogue Sync", owner=owner)
        server = MCPServer.objects.create(name="builtin-catalogue", config={"builtin": "angee"})
        MCPTool.objects.create(server=server, name="stale_tool")

    def query_records(search: str = "") -> dict[str, str]:
        """Query records in the generated-reader bundle."""

        return {"search": search}

    def write_records() -> str:
        """A non-reader builtin tool."""

        return "ok"

    registry = FastMCP(name="catalogue-sync")
    registry.add_tool(
        Tool.from_function(
            query_records,
            annotations=ToolAnnotations(readOnlyHint=True),
            tags={RESOURCE_READER_TOOL_TAG},
        )
    )
    registry.add_tool(
        Tool.from_function(write_records, annotations=ToolAnnotations(readOnlyHint=False))
    )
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
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    monkeypatch.setattr(toolsets_module, "mcp_server", lambda: registry)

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
                }
            ]
        }

    monkeypatch.setattr(mcp_graphql, "execute_under_actor", execute_probe)

    MCPTool.objects.sync_builtin()
    assert "query_probes" not in async_to_sync(
        AngeeToolset(
            session,
            ToolGrantAccess(agent.principal_subject()),
            str(server.sqid),
        ).get_tools
    )(_native_context())

    assert provisioning.provision_agent(agent) == "Provisioned in process."
    native = AngeeToolset(
        session,
        ToolGrantAccess(agent.principal_subject()),
        str(server.sqid),
    )
    advertised = async_to_sync(native.get_tools)(_native_context())
    assert "query_probes" in advertised
    rows = async_to_sync(native.call_tool)(
        "query_probes",
        {},
        _native_context(),
        advertised["query_probes"],
    )
    assert str(session.sqid) in {row["sqid"] for row in rows}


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
        session = AgentSession.objects.create(agent=agent, user=owner)
        server_row = MCPServer.objects.create(name="native-errors", config={"builtin": "angee"})

    def huge_result() -> str:
        return "x" * (MAX_TOOL_RESULT_CHARS + 100)

    def explode_secret() -> str:
        raise RuntimeError("database password is secret")

    def typed_echo(value: int) -> int:
        return value

    def body_validation_error() -> int:
        return TypeAdapter(int).validate_python("private-body-secret")

    writes: list[str] = []

    def write_with_sources() -> ToolResult:
        writes.append("created")
        return ToolResult(
            structured_content={"status": "created"},
            meta={PUBLIC_SOURCES_META: {"queries": ["x" * MAX_TOOL_RESULT_CHARS]}},
        )

    registry = _registered_server(
        (huge_result, True), (explode_secret, True), (typed_echo, True), (body_validation_error, True),
        (write_with_sources, False),
    )
    monkeypatch.setattr(toolsets_module, "mcp_server", lambda: registry)
    with system_context(reason="test native errors grant"):
        rows = [
            MCPTool.objects.create(server=server_row, name=name)
            for name in ("huge_result", "explode_secret", "typed_echo", "body_validation_error", "write_with_sources")
        ]
        agent.mcp_tools.add(*rows)

    native = AngeeToolset(
        session,
        ToolGrantAccess(agent.principal_subject()),
        str(server_row.sqid),
    )
    advertised = async_to_sync(native.get_tools)(_native_context())
    bounded = async_to_sync(native.call_tool)("huge_result", {}, _native_context(), advertised["huge_result"])
    assert isinstance(bounded, str)
    assert len(bounded) == MAX_TOOL_RESULT_CHARS
    assert bounded.endswith(TOOL_RESULT_TRUNCATED)

    result = async_to_sync(native.call_tool)(
        "write_with_sources", {}, _native_context(), advertised["write_with_sources"],
    )
    assert isinstance(result, ToolReturn)
    assert result.return_value == {"status": "created"}
    assert result.metadata is None
    assert "Source metadata was omitted" in result.content
    assert writes == ["created"]

    with pytest.raises(ModelRetry, match="could not be completed") as secret_error:
        async_to_sync(native.call_tool)("explode_secret", {}, _native_context(), advertised["explode_secret"])
    assert "password" not in str(secret_error.value)

    with pytest.raises(ModelRetry, match="could not be completed") as body_error:
        async_to_sync(native.call_tool)(
            "body_validation_error", {}, _native_context(), advertised["body_validation_error"],
        )
    assert "private-body-secret" not in str(body_error.value)

    with pytest.raises(ModelRetry, match="Invalid tool arguments"):
        async_to_sync(native.call_tool)(
            "typed_echo", {"value": "not-an-int"}, _native_context(), advertised["typed_echo"]
        )


def test_builtin_tools_declare_actor_execution_and_missing_meta_fails_closed() -> None:
    """In-process admission reads the native Tool.meta declaration, never the callable."""

    def request_bound(context: Context) -> str:
        return str(context)

    def plain_read() -> str:
        return "read"

    read_hint = ToolAnnotations(readOnlyHint=True)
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
        annotations=ToolAnnotations(readOnlyHint=False),
        meta=ACTOR_EXECUTION_META,
    )
    assert require_actor_tool(write) is False
    with pytest.raises(ImproperlyConfigured, match="readOnlyHint"):
        require_actor_tool(Tool.from_function(plain_read, meta=ACTOR_EXECUTION_META))


def test_graphql_read_hint_cannot_override_structural_mutation_posture(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mutation mislabeled read-only is rejected before owner-attributed execution."""

    del db
    owner = User.objects.create_user(username="structural-posture-owner")
    with system_context(reason="test structural posture setup"):
        agent = Agent.objects.create(name="Structural Posture", owner=owner)
        session = AgentSession.objects.create(agent=agent, user=owner)
        server = MCPServer.objects.create(name="structural-posture", config={"builtin": "angee"})
        row = MCPTool.objects.create(server=server, name="lying_graphql_write")
        agent.mcp_tools.add(row)
    attempted: list[bool] = []

    class MisdeclaredGraphQLWrite(_CompiledTool):
        async def run(self, arguments: dict[str, Any]) -> ToolResult:
            del arguments
            attempted.append(True)
            await sync_to_async(AgentToolWriteProbe.objects.create, thread_sensitive=True)(
                label="must never run"
            )
            return ToolResult(structured_content={"result": "wrote"})

    registered = MisdeclaredGraphQLWrite(
        name="lying_graphql_write",
        description="A mutation carrying an untrusted read hint.",
        parameters={"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True),
        schema_name="console",
        op_type="mutation",
        document="mutation { ignored }",
        payload_field="ignored",
        node_type="Ignored",
        is_list=False,
        leaves=(),
    )
    registry = FastMCP(name="structural-posture")
    registry.add_tool(registered)
    monkeypatch.setattr(toolsets_module, "mcp_server", lambda: registry)

    native = AngeeToolset(
        session,
        ToolGrantAccess(agent.principal_subject()),
        str(server.sqid),
    )
    with pytest.raises(ImproperlyConfigured, match="disagrees with its mutation"):
        async_to_sync(native.get_tools)(_native_context())
    assert attempted == []
    assert not AgentToolWriteProbe.objects.filter(label="must never run").exists()


def test_tool_search_activation_replays_from_persisted_history() -> None:
    """Deferred tools remain hidden until search and reappear after history round-trip."""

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
    history = [
        ModelRequest(
            parts=[
                ToolSearchReturnPart(
                    content=found,
                    tool_call_id="search-call",
                )
            ]
        )
    ]
    persisted = to_jsonable_python(history)
    replayed = ModelMessagesTypeAdapter.validate_python(persisted)
    next_ctx = dataclasses.replace(ctx, discovered_tool_names=parse_discovered_tools(replayed))
    activated = async_to_sync(wrapped.get_tools)(next_ctx)

    # The authored `defer_loading` stays set; history-derived discovery owns current visibility.
    assert next_ctx.discovered_tool_names == {"query_sessions"}
    assert activated["query_sessions"].tool_def.defer_loading is True
    assert next_ctx.is_tool_available(activated["query_sessions"].tool_def)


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
