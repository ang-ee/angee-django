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
from dataclasses import dataclass, field, replace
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
from pydantic_ai.toolsets import AbstractToolset, FilteredToolset, ToolsetTool
from pydantic_ai.toolsets.wrapper import WrapperToolset
from pydantic_core import SchemaValidator, core_schema
from rebac import PermissionDenied, SubjectRef, actor_context

from angee.agents.constants import BUILTIN_MCP_ANGEE
from angee.agents.grants import accessible_tool_grant_ids, allowed_tools
from angee.agents.models import SessionStatus
from angee.agents.protocol import PUBLIC_SOURCES_META
from angee.base.serialization import canonical_json, json_safe
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG

MAX_TOOL_RESULT_CHARS = 32_000
"""Maximum inline characters returned from one in-process tool call."""

TOOL_RESULT_TRUNCATED = "\n[Tool result truncated. Narrow your query and try again.]"
"""Marker appended when an in-process tool result exceeds the inline ceiling."""

_TOOL_ARGS_VALIDATOR = SchemaValidator(
    schema=core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema())
)


@dataclass
class ToolGrantAccess:
    """Share one advertisement lookup and fresh per-call checks across toolsets."""

    agent: SubjectRef
    selected_only: bool = False
    session: Any = None
    _granted_task: asyncio.Task[frozenset[str]] | None = field(default=None, init=False, repr=False)

    async def granted_ids(self) -> frozenset[str]:
        """Return the accessible server-qualified tool ids."""

        if self._granted_task is None:
            self._granted_task = asyncio.create_task(
                sync_to_async(accessible_tool_grant_ids, thread_sensitive=True)(self.agent)
            )
        return await self._granted_task

    async def advertised_tools(self, server_sqid: str, names: tuple[str, ...]) -> dict[str, bool]:
        """Select advertised tools and their approval requirements from one grant snapshot."""

        granted = await self.granted_ids()
        return await sync_to_async(allowed_tools, thread_sensitive=True)(
            self.agent, server_sqid, names, advertised_ids=granted,
            selected_only=self.selected_only, session=self.session,
            allows_approval=not self.selected_only,
        )

    async def check(self, server_sqid: str, tool_name: str, *, approved: bool) -> bool:
        """Re-gate one invocation and return its current native read-only posture."""

        def permitted() -> bool:
            session = self.session
            restricted = self.selected_only
            if session is not None:
                session = type(session).system_queryset().select_related("agent").filter(pk=session.pk).first()
                if session is None or session.status == SessionStatus.CLOSED or session.agent.chat_runtime_blocker():
                    raise PermissionDenied("The conversation is unavailable.")
                restricted = restricted or session.agent.runtime_backend.native_read_tools_only
            allowed = allowed_tools(
                self.agent, server_sqid, (tool_name,), selected_only=restricted,
                allows_approval=approved and not restricted, session=session,
            )
            if not allowed:
                raise PermissionDenied(f"Agent may not use tool {tool_name!r}.")
            return restricted

        return await sync_to_async(permitted, thread_sensitive=True)()


@dataclass
class AngeeToolset(AbstractToolset[Any]):
    """Execute granted built-in FastMCP tools natively for one persisted session."""

    access: ToolGrantAccess
    server_sqid: str

    @property
    def id(self) -> str:
        """Return the stable id of the process-native toolset."""

        return BUILTIN_MCP_ANGEE

    async def get_tools(self, ctx: Any) -> dict[str, ToolsetTool[Any]]:
        """Advertise the one accessible grant set intersected with the live registry."""

        catalogue = apps.get_model("agents", "MCPTool").objects
        tools: dict[str, ToolsetTool[Any]] = {}
        registered_tools = await catalogue.registered_native_tools(restricted=self.access.selected_only)
        advertised = await self.access.advertised_tools(self.server_sqid, tuple(tool.name for tool in registered_tools))
        for registered in registered_tools:
            name = registered.name
            if name not in advertised:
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
                    kind="unapproved" if advertised[name] else "function",
                    defer_loading=(
                        not self.access.selected_only and ALWAYS_LOADED_TOOL_TAG not in registered.tags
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
            restricted = await self.access.check(self.server_sqid, name, approved=ctx.tool_call_approved)
            catalogue = apps.get_model("agents", "MCPTool").objects
            registered = await catalogue.registered_native_tool(name, restricted=restricted)
            if registered is None:
                raise PermissionDenied("The native tool is unavailable.")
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
        if restricted and isinstance(value, str) and value.endswith(TOOL_RESULT_TRUNCATED):
            raise ModelRetry("The tool result was too large. Narrow the query and try again.")
        sources = (result.meta or {}).get(PUBLIC_SOURCES_META)
        if isinstance(sources, dict):
            if len(canonical_json(json_safe(sources))) > MAX_TOOL_RESULT_CHARS:
                if restricted:
                    raise ModelRetry("The tool source metadata was too large. Narrow the query and try again.")
                return ToolReturn(value, content="Source metadata was omitted because it exceeded the size limit.")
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
        advertised = await self.access.advertised_tools(self.server_sqid, tuple(tools))
        allowed: dict[str, ToolsetTool[Any]] = {}
        for name, tool in tools.items():
            if name not in advertised:
                continue
            if advertised[name]:
                tool = replace(tool, tool_def=replace(tool.tool_def, kind="unapproved"))
            allowed[name] = tool
        return allowed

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
    access = ToolGrantAccess(agent.principal_subject(), selected_only=restricted, session=session)
    builtin = apps.get_model("agents", "MCPServer").objects.builtin()
    native = AngeeToolset(access, str(builtin.sqid))
    if restricted:
        return [native]

    selected: dict[Any, set[str]] = defaultdict(set)
    external = agent.mcp_tools.system_context(reason="agents.runtime.tool_catalogue").filter(enabled=True).exclude(
        server_id=builtin.pk,
    ).exclude(pk__in=session.disabled_tool_ids())
    for server_id, name in external.values_list("server_id", "name"):
        selected[server_id].add(name)

    toolsets: list[Any] = [native]
    for server in agent.mcp_servers.system_context(reason="agents.runtime.server_catalogue").select_related(
        "credential",
    ).order_by("name"):
        if server.builtin == BUILTIN_MCP_ANGEE:
            continue
        names = selected.get(server.pk)
        if not names:
            continue
        transport = _transport_for(server, agent)
        toolset: AbstractToolset[Any] = MCPToolset(transport, id=str(server.sqid)).defer_loading()
        filtered = FilteredToolset(toolset, filter_func=_tool_filter(frozenset(names)))
        toolsets.append(ToolGrantToolset(filtered, access, str(server.sqid)))
    return toolsets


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
