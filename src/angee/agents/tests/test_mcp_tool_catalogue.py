"""The native tool catalogue picker filters through the existing console resource."""

import pytest
from django.apps import apps
from fastmcp import FastMCP
from fastmcp.tools import Tool
from rebac import system_context

from angee.agents import models as agent_models
from angee.agents.testing.schemas import console_schema
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin, create_user
from angee.mcp.graphql import ACTOR_EXECUTION_META
from mcp.types import ToolAnnotations

MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")


def test_native_read_eligible_filter_keeps_only_selectable_catalogue_rows(
    db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = create_platform_admin("mcp-catalogue-admin")
    reader = create_user("mcp-catalogue-reader")
    registry = FastMCP("catalogue fixtures")

    def probe() -> str:
        return "fixture"

    with system_context(reason="test.mcp.catalogue"):
        builtin = MCPServer.objects.builtin(create=True)
        external = MCPServer.objects.create(name="external catalogue")
        for name, read_only, enabled, approval in (
            ("read_probe", True, True, False),
            ("write_probe", False, True, False),
            ("disabled_probe", True, False, False),
            ("approval_probe", True, True, True),
        ):
            registry.add_tool(Tool.from_function(
                probe, name=name, annotations=ToolAnnotations(readOnlyHint=read_only), meta=ACTOR_EXECUTION_META,
            ))
            MCPTool.objects.create(server=builtin, name=name, enabled=enabled, requires_approval=approval)
        MCPTool.objects.create(server=builtin, name="unregistered_probe")
        MCPTool.objects.create(server=external, name="read_probe")

    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    schema = console_schema()
    query = """{ mcp_tools(where: {native_read_eligible: {_eq: true}}) { name } }"""
    assert result_data(execute_schema(schema, query, user=admin)) == {"mcp_tools": [{"name": "read_probe"}]}
    assert result_data(execute_schema(schema, query, user=reader)) == {"mcp_tools": []}
