"""System checks for the process-wide MCP tool registry."""

from __future__ import annotations

from typing import Any

from asgiref.sync import async_to_sync
from django.core import checks
from django.core.exceptions import ImproperlyConfigured

from angee.mcp.graphql import require_actor_tool
from angee.mcp.server import mcp_server


def check_actor_tool_contracts(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Fail startup checks before an invalid built-in tool can break registry listing."""

    del app_configs, kwargs
    try:
        tools = async_to_sync(mcp_server().list_tools)(run_middleware=False)
    except Exception as error:  # noqa: BLE001 - checks report registry construction failures instead of aborting.
        return [
            checks.Error(
                f"The built-in MCP tool registry could not be validated: {error}",
                hint="Fix the tool registrar or its compiled GraphQL declaration.",
                id="angee.mcp.E002",
            )
        ]

    errors: list[checks.CheckMessage] = []
    for tool in sorted(tools, key=lambda candidate: candidate.name):
        try:
            require_actor_tool(tool)
        except ImproperlyConfigured as error:
            errors.append(checks.Error(
                str(error),
                hint="Declare both tool posture hints and actor-only execution metadata.",
                id="angee.mcp.E002",
            ))
    return errors
