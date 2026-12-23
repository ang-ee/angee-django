"""Django config for the MCP addon's generated-tool contract check."""

from __future__ import annotations

from functools import partial

from django.apps import AppConfig
from django.core import checks

from angee.base.conf import check_callable_settings

check_settings = partial(check_callable_settings, single=("ANGEE_MCP_ACTOR_VERIFIER", "ANGEE_MCP_TOOL_ACCESS"))
_CHECKS_REGISTERED = False


class MCPConfig(AppConfig):
    """Register process hooks owned by the MCP addon."""

    default = True
    name = "angee.mcp"

    def ready(self) -> None:
        """Register the console-resource tool compiler as a Django system check."""

        super().ready()
        global _CHECKS_REGISTERED
        if _CHECKS_REGISTERED:
            return
        from angee.mcp.checks import check_actor_tool_contracts
        from angee.mcp.resource_tools import check_resource_tool_specs

        checks.register(check_settings, checks.Tags.models)

        checks.register(check_resource_tool_specs)
        checks.register(check_actor_tool_contracts)
        _CHECKS_REGISTERED = True
