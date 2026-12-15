"""System checks for the process-wide MCP tool registry."""

from __future__ import annotations

from typing import Any

from django.core import checks

from angee.mcp.server import mcp_server, validate_registrations


def check_actor_tool_contracts(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Fail startup checks before an invalid built-in tool can break registry listing."""

    del app_configs, kwargs
    try:
        validate_registrations(mcp_server())
    except Exception as error:  # noqa: BLE001 - checks report registry construction failures instead of aborting.
        return [
            checks.Error(
                f"The built-in MCP tool registry could not be validated: {error}",
                hint="Fix the tool registrar or its compiled GraphQL declaration.",
                id="angee.mcp.E002",
            )
        ]

    return []
