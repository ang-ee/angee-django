"""The native tool catalogue picker filters through the existing console resource."""

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from fastmcp import FastMCP
from fastmcp.tools import Tool
from mcp.types import ToolAnnotations
from rebac import system_context

from angee.agents import models as agent_models
from angee.agents.testing.drivers import compiled_writer
from angee.agents.testing.schemas import console_schema
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin, create_user
from angee.mcp.graphql import ACTOR_EXECUTION_META

MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")

NATIVE_READ_TOOLS = """{ mcp_tools(where: {native_read_eligible: {_eq: true}}) { name } }"""


def test_native_read_eligible_filter_keeps_only_selectable_catalogue_rows(
    db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = create_platform_admin("mcp-catalogue-admin")
    reader = create_user("mcp-catalogue-reader")
    registry = FastMCP("catalogue fixtures")

    def probe() -> str:
        return "fixture"

    with system_context(reason="fixtures.load"):
        builtin = MCPServer.objects.builtin(create=True)
        external = MCPServer.objects.create(name="external catalogue")
        for name, read_only, open_world, enabled, approval in (
            ("read_probe", True, False, True, False),
            ("open_world_probe", True, True, True, False),
            ("write_probe", False, False, True, False),
            ("disabled_probe", True, False, False, False),
            ("approval_probe", True, False, True, True),
        ):
            tool = (
                compiled_writer(name)
                if not read_only
                else Tool.from_function(
                    probe,
                    name=name,
                    annotations=ToolAnnotations(readOnlyHint=read_only, openWorldHint=open_world),
                    meta=ACTOR_EXECUTION_META,
                )
            )
            registry.add_tool(tool)
            MCPTool.objects.create(server=builtin, name=name, enabled=enabled, requires_approval=approval)
        MCPTool.objects.create(server=builtin, name="unregistered_probe")
        MCPTool.objects.create(server=external, name="read_probe")

    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    assert async_to_sync(MCPTool.objects.registered_native_tool)("open_world_probe", restricted=True) is None
    assert async_to_sync(MCPTool.objects.registered_native_tool)("open_world_probe", restricted=False) is not None
    schema = console_schema()
    assert result_data(execute_schema(schema, NATIVE_READ_TOOLS, user=admin)) == {"mcp_tools": [{"name": "read_probe"}]}
    assert result_data(execute_schema(schema, NATIVE_READ_TOOLS, user=reader)) == {"mcp_tools": []}


def test_native_read_eligible_filter_is_empty_before_builtin_provisioning(db: None) -> None:
    admin = create_platform_admin("mcp-catalogue-empty-admin")
    with system_context(reason="fixtures.load"):
        external = MCPServer.objects.create(name="external catalogue")
        MCPTool.objects.create(server=external, name="read_probe")

    result = execute_schema(console_schema(), NATIVE_READ_TOOLS, user=admin)
    assert result_data(result) == {"mcp_tools": []}
    assert list(MCPServer.objects.with_actor(admin).values_list("name", flat=True)) == ["external catalogue"]
