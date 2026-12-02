"""Compose REBAC-gated native and remote toolsets for one agent session.

Built-in Angee tools execute directly through their registered FastMCP
``Tool.run`` implementation. FastMCP remains the registration/compiler owner;
the in-process adapter only translates its definitions and results into
pydantic-ai's toolset contract. Remote servers keep pydantic-ai's MCP transport.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from asgiref.sync import sync_to_async
from django.apps import apps
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ToolReturn
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import (
    AbstractToolset,
    ApprovalRequiredToolset,
    FilteredToolset,
    ToolsetTool,
)
from pydantic_ai.toolsets.wrapper import WrapperToolset
from pydantic_core import SchemaValidator, core_schema
from rebac import PermissionDenied, SubjectRef, actor_context

from angee.agents.constants import BUILTIN_MCP_ANGEE
from angee.agents.grants import accessible_tool_grant_ids, allowed_tool_names
from angee.agents.protocol import PUBLIC_SOURCES_META
from angee.base.serialization import canonical_json, json_safe
from angee.mcp.graphql import require_actor_tool
from angee.mcp.server import mcp_server

MAX_TOOL_RESULT_CHARS = 32_000
"""Maximum inline characters returned from one in-process tool call."""

TOOL_RESULT_TRUNCATED = "\n[Tool result truncated. Narrow your query and try again.]"
"""Marker appended when an in-process tool result exceeds the inline ceiling."""

ALWAYS_LOADED_TOOLS = frozenset({"list_resources"})
"""Small native core kept visible beside pydantic-ai's own ``search_tools``."""

_TOOL_ARGS_VALIDATOR = SchemaValidator(
    schema=core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema())
)


@dataclass
class ToolGrantAccess:
    """Share one advertisement lookup and fresh per-call checks across toolsets."""

    agent: SubjectRef
    selected_only: bool = False
    _granted_task: asyncio.Task[frozenset[str]] | None = field(default=None, init=False, repr=False)

    async def granted_ids(self) -> frozenset[str]:
        """Return the accessible server-qualified tool ids."""

        if self._granted_task is None:
            self._granted_task = asyncio.create_task(
                sync_to_async(accessible_tool_grant_ids, thread_sensitive=True)(self.agent)
            )
        return await self._granted_task

    async def advertised_names(self, server_sqid: str, names: tuple[str, ...]) -> frozenset[str]:
        """Select advertised names from one REBAC grant snapshot."""

        granted = await self.granted_ids()
        return await sync_to_async(allowed_tool_names, thread_sensitive=True)(
            self.agent, server_sqid, names, advertised_ids=granted,
            selected_only=self.selected_only,
            allows_approval=not self.selected_only,
        )

    async def check(self, server_sqid: str, tool_name: str, *, approved: bool) -> None:
        """Re-gate one invocation so revocation beats stale advertisement."""

        allowed = await sync_to_async(allowed_tool_names, thread_sensitive=True)(
            self.agent, server_sqid, (tool_name,),
            selected_only=self.selected_only,
            allows_approval=approved and not self.selected_only,
        )
        if not allowed:
            raise PermissionDenied(f"Agent may not use tool {tool_name!r}.")


@dataclass
class AngeeToolset(AbstractToolset[Any]):
    """Execute granted built-in FastMCP tools natively for one persisted session."""

    session: Any
    access: ToolGrantAccess
    server_sqid: str | None = None

    @property
    def id(self) -> str:
        """Return the stable id of the process-native toolset."""

        return BUILTIN_MCP_ANGEE

    async def get_tools(self, ctx: Any) -> dict[str, ToolsetTool[Any]]:
        """Advertise the one accessible grant set intersected with the live registry."""

        server_sqid = self.server_sqid
        if server_sqid is None:
            server_sqid = await sync_to_async(_builtin_server_sqid, thread_sensitive=True)()
        server = await sync_to_async(mcp_server, thread_sensitive=True)()
        tools: dict[str, ToolsetTool[Any]] = {}
        registered_tools = sorted(await server.list_tools(run_middleware=False), key=lambda item: item.name)
        advertised = await self.access.advertised_names(server_sqid, tuple(tool.name for tool in registered_tools))
        for registered in registered_tools:
            name = registered.name
            if name not in advertised:
                continue
            read_only = require_actor_tool(registered)
            if self.access.selected_only and not read_only:
                continue
            annotations = registered.annotations
            assert annotations is not None
            tools[name] = ToolsetTool(
                toolset=self,
                tool_def=ToolDefinition(
                    name=name,
                    description=registered.description,
                    parameters_json_schema=registered.parameters,
                    return_schema=registered.output_schema,
                    defer_loading=(
                        not self.access.selected_only and self.session.agent.resource_reader
                        and name not in ALWAYS_LOADED_TOOLS
                    ),
                    metadata={
                        "annotations": annotations.model_dump(mode="json", by_alias=True, exclude_none=True),
                    },
                ),
                max_retries=ctx.max_retries,
                args_validator=_TOOL_ARGS_VALIDATOR,
            )
        return tools

    async def call_tool(
        self,
        name: str,
        tool_args: dict[str, Any],
        ctx: RunContext[Any],
        tool: ToolsetTool[Any],
    ) -> Any:
        """Re-gate, run under the session's execution actor, and bound the result."""

        if tool.toolset is not self or tool.tool_def.name != name:
            raise TypeError("AngeeToolset received a tool it did not advertise.")
        try:
            if self.server_sqid is None:
                self.server_sqid = await sync_to_async(_builtin_server_sqid, thread_sensitive=True)()
            await self.access.check(self.server_sqid, name, approved=ctx.tool_call_approved)
            server = await sync_to_async(mcp_server, thread_sensitive=True)()
            registered = await server.get_tool(name)
            if registered is None:
                raise PermissionDenied("The registered tool is unavailable.")
            if self.access.selected_only and not require_actor_tool(registered):
                raise PermissionDenied("This chat may only call read tools.")
        except (DjangoPermissionDenied, PermissionDenied) as error:
            raise ModelRetry("You no longer have permission to use this tool.") from error

        call_error: ModelRetry | None = None
        result: ToolResult | None = None
        try:
            with actor_context(self.access.agent):
                result = await registered.run(tool_args)
        except ValidationError as error:
            call_error = ModelRetry("Invalid tool arguments. Check the tool schema and try again.")
            call_error.__cause__ = error
        except ToolError as error:
            call_error = ModelRetry(str(error))
            call_error.__cause__ = error
        except Exception as error:
            call_error = ModelRetry("The tool could not be completed.")
            call_error.__cause__ = error
        if call_error is not None:
            raise call_error
        assert result is not None
        value = _bounded_tool_result(_tool_result_value(result))
        if self.access.selected_only and isinstance(value, str) and value.endswith(TOOL_RESULT_TRUNCATED):
            raise ModelRetry("The tool result was too large. Narrow the query and try again.")
        sources = (result.meta or {}).get(PUBLIC_SOURCES_META)
        if isinstance(sources, dict) and len(canonical_json(json_safe(sources))) <= MAX_TOOL_RESULT_CHARS:
            return ToolReturn(value, metadata={PUBLIC_SOURCES_META: sources})
        return value


@dataclass
class ToolGrantToolset(WrapperToolset[Any]):
    """Apply the same REBAC grant gate to an external MCP toolset."""

    access: ToolGrantAccess
    server_sqid: str

    async def get_tools(self, ctx: Any) -> dict[str, ToolsetTool[Any]]:
        """Filter remote advertisement through the shared ``use`` grant set."""

        tools = await self.wrapped.get_tools(ctx)
        names = await self.access.advertised_names(self.server_sqid, tuple(tools))
        return {name: tool for name, tool in tools.items() if name in names}

    async def call_tool(
        self,
        name: str,
        tool_args: dict[str, Any],
        ctx: Any,
        tool: ToolsetTool[Any],
    ) -> Any:
        """Re-gate immediately before delegating to the remote MCP transport."""

        try:
            await self.access.check(self.server_sqid, name, approved=ctx.tool_call_approved)
        except PermissionDenied as error:
            raise ModelRetry("You no longer have permission to use this tool.") from error
        return await self.wrapped.call_tool(name, tool_args, ctx, tool)


def toolsets_for_session(session: Any) -> list[Any]:
    """Return native plus remote toolsets authorized for ``session``."""

    agent = session.agent
    restricted = agent.runtime_backend.native_read_tools_only
    access = ToolGrantAccess(agent.principal_subject(), selected_only=restricted)
    builtin = apps.get_model("agents", "MCPServer").objects.builtin()
    native: Any = AngeeToolset(session, access, str(builtin.sqid))
    if restricted:
        return [native]

    selected: dict[Any, dict[str, bool]] = defaultdict(dict)
    for tool in agent.mcp_tools.select_related("server"):
        if tool.enabled:
            selected[tool.server_id][tool.name] = bool(tool.requires_approval)

    native_approvals = frozenset(
        name for name, required in selected.get(builtin.pk, {}).items() if required
    )
    if native_approvals:
        native = ApprovalRequiredToolset(
            native,
            approval_required_func=_approval_filter(native_approvals),
        )

    toolsets: list[Any] = [native]
    for server in agent.mcp_servers.select_related("credential").order_by("name"):
        if server.builtin == BUILTIN_MCP_ANGEE:
            continue
        tools = selected.get(server.pk, {})
        if not tools:
            continue
        transport = _transport_for(server, agent)
        toolset: Any = MCPToolset(transport, id=str(server.sqid))
        toolset = FilteredToolset(toolset, filter_func=_tool_filter(frozenset(tools)))
        toolset = ToolGrantToolset(toolset, access, str(server.sqid))
        approvals = frozenset(name for name, required in tools.items() if required)
        if approvals:
            toolset = ApprovalRequiredToolset(
                toolset,
                approval_required_func=_approval_filter(approvals),
            )
        toolsets.append(toolset)
    return toolsets


def _builtin_server_sqid() -> str:
    """Return the public key of the one built-in MCP server row."""

    return str(apps.get_model("agents", "MCPServer").objects.builtin().sqid)


def _tool_result_value(result: ToolResult) -> Any:
    """Map one FastMCP result to pydantic-ai's model-visible return value."""

    if result.is_error:
        raise ToolError("The tool reported an error.")
    text_parts = [part for part in result.content if isinstance(part, TextContent)]
    text_only = len(text_parts) == len(result.content)
    if result.structured_content is not None and text_only:
        structured = result.structured_content
        if len(structured) == 1 and "result" in structured:
            return structured["result"]
        return structured
    if text_only:
        text = "\n".join(part.text for part in text_parts)
        return text
    return [part.model_dump(mode="json", by_alias=True, exclude_none=True) for part in result.content]


def _bounded_tool_result(value: Any) -> Any:
    """Return ``value`` inline when bounded, otherwise a truncated JSON preview."""

    serialized = canonical_json(json_safe(value))
    if len(serialized) <= MAX_TOOL_RESULT_CHARS:
        return value
    preview_length = MAX_TOOL_RESULT_CHARS - len(TOOL_RESULT_TRUNCATED)
    return f"{serialized[:preview_length]}{TOOL_RESULT_TRUNCATED}"


def _transport_for(server: Any, agent: Any) -> Any:
    """Return the owner-native HTTP transport ``agent`` uses for one MCP server row.

    The server owns the ``Authorization`` it receives, freshness included
    (``MCPServer.authorization_for``), the same value the provisioned ``.mcp.json`` sends.
    """

    url = str(server.resolved_url or "").strip()
    if not url:
        raise ValueError(f"MCP server {server.name!r} has no addressable URL.")
    headers: dict[str, str] | None = None
    if server.credential_id:
        headers = {"Authorization": server.authorization_for(agent)}
    return StreamableHttpTransport(url, headers=headers)


def _tool_filter(names: frozenset[str]) -> Callable[[Any, Any], bool]:
    """Return a typed pydantic-ai tool-definition filter."""

    def includes(_context: Any, definition: Any) -> bool:
        return bool(definition.name in names)

    return includes


def _approval_filter(names: frozenset[str]) -> Callable[[Any, Any, Any], bool]:
    """Return a typed approval predicate for selected tool names."""

    def requires_approval(_context: Any, definition: Any, _args: Any) -> bool:
        return bool(definition.name in names)

    return requires_approval
