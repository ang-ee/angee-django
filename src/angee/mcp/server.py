"""The process-wide MCP server: one FastMCP instance, tools from addon packages.

Enabled addons contribute a conventional ``mcp_tools.register(server)`` callable.
The server authenticates inbound bearers through RebacTokenVerifier and carries
the actor through ActorMiddleware. ``angee.mcp.asgi`` supplies the HTTP mount and
native FastMCP lifespan to ``angee.server.asgi``. The inner HTTP application serves
its root; the server mount owns the external ``/mcp`` prefix.

``stateless_http`` keeps each call independent and ``json_response`` returns a
buffered JSON body the agent's HTTP client folds without an SSE reader (both passed
to :meth:`~fastmcp.FastMCP.http_app`). FastMCP's native host/origin guard protects this ASGI mount directly;
Django request middleware does not run on mounted MCP requests. Django allowed
host patterns and trusted browser origins supply deployment intent, translated
to the native guard's glob semantics. The guard also admits its native local
host defaults. The deployment-owned built-in MCP URL also supplies its internal
hostname; browser origins still require explicit trust. Bearer + REBAC actor
resolution remains the authorization boundary.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from django.apps import AppConfig
from django.conf import settings
from fastmcp import FastMCP
from fastmcp.server.middleware.tool_injection import ToolInjectionMiddleware
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec

from angee.base.addons import addon_contribution, addon_modules, optional_addon_module
from angee.mcp.middleware import ActorMiddleware
from angee.mcp.verifier import RebacTokenVerifier

if TYPE_CHECKING:  # pragma: no cover
    from fastmcp.server.http import StarletteWithLifespan

ToolRegistrar = Callable[[FastMCP], None]
"""An addon's ``register(server)`` callable — it adds tools to the MCP server.

Every tool must explicitly declare ``ToolAnnotations.readOnlyHint`` and
``ToolAnnotations.openWorldHint``. Compiled GraphQL tools carry their root
``op_type`` as the structural read-posture fact (their annotation must agree).
Builtins also run through the in-process
pydantic runtime, outside FastMCP's request-scoped ``Context`` and
``get_access_token``: they declare ``meta=ACTOR_EXECUTION_META``, and the runtime
admits a granted tool only through ``angee.mcp.graphql.require_actor_tool``.
Compiled GraphQL tools declare it by construction.
"""

MOUNT_PATH = "/mcp"
"""The external StreamableHTTP path contributed by ``angee.mcp.asgi.http_mounts``."""


class _BuiltinServer(FastMCP[Any]):
    """Validate the final target, including versioned, transformed and hashed lookups."""

    async def get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        from angee.mcp.graphql import require_actor_tool

        tool = await super().get_tool(name, version)
        if tool is not None:
            require_actor_tool(tool)
        return tool


def validate_registrations(server: FastMCP) -> None:
    """Check provider and middleware registrations before FastMCP applies request visibility or authorization."""
    from angee.mcp.graphql import require_actor_tool

    async def registered() -> list[Tool]:
        return [tool for provider in server.providers for tool in await provider.list_tools()]

    # Uvicorn imports the application on its event loop. Give the synchronous
    # registry constructor its own loop, independent of any request context.
    with ThreadPoolExecutor(max_workers=1) as pool:
        tools = pool.submit(asyncio.run, registered()).result()
    for middleware in server.middleware:
        if isinstance(middleware, ToolInjectionMiddleware):
            tools.extend(middleware.injected_tools)
    for tool in sorted(tools, key=lambda item: item.key):
        require_actor_tool(tool)


@cache
def mcp_server() -> FastMCP:
    """Return the process-wide FastMCP server, built and tool-registered once."""

    server = _BuiltinServer(
        name="angee",
        auth=RebacTokenVerifier(),
        middleware=[ActorMiddleware()],
        mask_error_details=True,
    )
    for registrar in _registrars():
        registrar(server)
    validate_registrations(server)
    return server


@cache
def mcp_app() -> StarletteWithLifespan:
    """Return the server's StreamableHTTP ASGI app (built once, lifespan owned by the entrypoint)."""

    # Django's leading-dot suffix syntax includes the apex; native FastMCP uses
    # globs. Leave header normalization and request/origin comparison upstream.
    hosts = [
        pattern
        for host in settings.ALLOWED_HOSTS
        for pattern in ((host[1:], f"*{host}") if host.startswith(".") else (host,))
    ]
    if internal_host := urlsplit(settings.ANGEE_BUILTIN_MCP_URL).hostname:
        hosts.append(internal_host)
    return mcp_server().http_app(
        path="/",
        stateless_http=True,
        json_response=True,
        host_origin_protection=True,
        allowed_hosts=hosts,
        allowed_origins=list(settings.CSRF_TRUSTED_ORIGINS),
    )


def has_tools() -> bool:
    """Return whether any installed addon contributes MCP tools."""

    return bool(_registrars())


@cache
def _registrars() -> tuple[ToolRegistrar, ...]:
    """Return every ``register`` callable declared by an installed addon's ``mcp_tools``.

    Iterates the app registry in install order, so the registration set is
    deterministic.
    """

    return tuple(
        registrar
        for _config, module in addon_modules("mcp_tools")
        if (registrar := addon_contribution(module, "register", kind="callable")) is not None
    )


def tool_registrar(app_config: AppConfig) -> ToolRegistrar | None:
    """Load the conventional registrar only from an enabled addon."""

    module = optional_addon_module(app_config, "mcp_tools")
    return addon_contribution(module, "register", kind="callable") if module is not None else None
