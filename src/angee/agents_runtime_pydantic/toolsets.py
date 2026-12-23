"""Compose REBAC-gated native and remote toolsets for one agent session.

Built-in Angee tools execute directly through their registered FastMCP
``Tool.run`` implementation. FastMCP remains the registration/compiler owner;
the in-process adapter only translates its definitions and results into
pydantic-ai's toolset contract. Remote servers keep pydantic-ai's MCP transport.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from secrets import token_hex
from time import monotonic
from typing import Any

import anyio
import httpx
from asgiref.sync import sync_to_async
from django.apps import apps
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.tools import ToolResult
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.types import TextContent
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry, RunCancelled, ToolFailed
from pydantic_ai.mcp import CallToolFunc, MCPToolset
from pydantic_ai.mcp import ToolResult as MCPToolResult
from pydantic_ai.messages import ToolReturn
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset, FilteredToolset, ToolsetTool
from pydantic_ai.toolsets.wrapper import WrapperToolset
from pydantic_core import SchemaValidator, core_schema
from rebac import PermissionDenied, SubjectRef, actor_context

from angee.agents.constants import BUILTIN_MCP_ANGEE
from angee.agents.context import ViewedRecord, view_default_arguments
from angee.agents.grants import accessible_tool_grant_ids, allowed_tools
from angee.agents.models import SessionStatus
from angee.agents.protocol import PUBLIC_SOURCES_META, TOOL_EFFECT_UNCONFIRMED, TOOL_OUTCOME_META, TOOL_OUTCOME_UNKNOWN
from angee.agents.runners import SessionUpdateSink, ToolAdmission, TurnStopped
from angee.base.serialization import canonical_json, json_safe
from angee.mcp.graphql import (
    MUTATION_SAVED_UNREADABLE,
    MUTATION_UNCONFIRMED,
    MutationOutcome,
    mutation_boundary,
)
from angee.mcp.protocol import VIEW_DEFAULTS_META
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG

logger = logging.getLogger(__name__)

MAX_TOOL_RESULT_CHARS = 32_000
"""Maximum inline characters returned from one in-process tool call."""

TOOL_RESULT_TRUNCATED = "\n[Tool result truncated. Narrow your query and try again.]"
"""Marker appended when an in-process tool result exceeds the inline ceiling."""

_WRITE_TRUNCATED = "\n[Tool result truncated. The change was saved; do not repeat it.]"

_TOOL_ARGS_SCHEMA = core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema())
_TOOL_ARGS_VALIDATOR = SchemaValidator(schema=_TOOL_ARGS_SCHEMA)


class ToolRefused(ModelRetry):
    """A tool proved that it did not apply an effect, so a retry is safe."""


current_admission: ContextVar[ToolAdmission | None] = ContextVar("tool_admission", default=None)


def unknown_result(message: str = TOOL_EFFECT_UNCONFIRMED) -> ToolReturn[str]:
    """Report an unconfirmed effect without inviting an SDK retry."""
    return ToolReturn(message, metadata={TOOL_OUTCOME_META: TOOL_OUTCOME_UNKNOWN})


async def _dispatch(
    execution: SessionUpdateSink, ctx: RunContext[Any], name: str, args: dict[str, Any],
) -> ToolAdmission:
    admission = current_admission.get()
    await sync_to_async(execution.dispatch, thread_sensitive=True)(
        admission, call_id=ctx.tool_call_id or "", tool=name, args=args,
    )
    assert admission is not None
    return admission


@dataclass
class DispatchedToolset(WrapperToolset[Any]):
    """Consume the execution hook's handle before delegating to otherwise unguarded toolsets."""

    execution: SessionUpdateSink

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any],
    ) -> Any:
        await _dispatch(self.execution, ctx, name, tool_args)
        try:
            return await self.wrapped.call_tool(name, tool_args, ctx, tool)
        except ToolRefused, TurnStopped:
            raise
        except ModelRetry, ToolFailed, RunCancelled:
            # The SDK can convert these to retry events before the outer capability sees them.
            return unknown_result()


@dataclass
class ToolGrantAccess:
    """Share one advertisement lookup and fresh per-call checks across toolsets."""

    agent: SubjectRef
    execution: SessionUpdateSink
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
    """Execute granted built-in FastMCP tools natively for one persisted session.

    ``viewed`` is the record the conversation last attached that its viewer and agent read now; a
    tool's view-bound argument the call omits takes it as the arguments validate, before admission,
    so the journal records the call as it ran.
    """

    access: ToolGrantAccess
    server_sqid: str
    viewed: ViewedRecord | None = None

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
                args_validator=_args_validator(registered, self.viewed),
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
            raise ToolRefused("You no longer have permission to use this tool.") from error

        handle = await _dispatch(self.access.execution, ctx, name, tool_args)
        assert registered.annotations is not None  # validated by registered_native_tool
        writer = registered.annotations.readOnlyHint is False

        guard = partial(self.access.execution.guard_mutation, admission=handle) if writer else None
        with mutation_boundary(guard) as boundary:
            try:
                with actor_context(self.access.agent):
                    result = await registered.run(tool_args)
                    return self._convert(result, restricted=restricted, writer=writer)
            except TurnStopped:
                raise
            except Exception as error:
                if boundary.may_have_written(error):
                    if boundary.outcome is MutationOutcome.COMMITTED:
                        return MUTATION_SAVED_UNREADABLE
                    return unknown_result(MUTATION_UNCONFIRMED)
                if isinstance(error, ValidationError):
                    raise ToolRefused("Invalid tool arguments. Check the tool schema and try again.") from error
                if isinstance(error, ToolError | ToolRefused):
                    raise ToolRefused(str(error)) from error
                raise ToolRefused("The tool could not be completed.") from error

    @staticmethod
    def _convert(result: ToolResult, *, restricted: bool, writer: bool) -> Any:
        value = _bounded_tool_result(_tool_result_value(result), writer=writer)
        if restricted and not writer and isinstance(value, str) and value.endswith(TOOL_RESULT_TRUNCATED):
            raise ToolRefused("The tool result was too large. Narrow the query and try again.")
        sources = (result.meta or {}).get(PUBLIC_SOURCES_META)
        if isinstance(sources, dict):
            if len(canonical_json(json_safe(sources))) > MAX_TOOL_RESULT_CHARS:
                if restricted and not writer:
                    raise ToolRefused("The tool source metadata was too large. Narrow the query and try again.")
                return ToolReturn(value, content="Source metadata was omitted because it exceeded the size limit.")
            return ToolReturn(value, metadata={PUBLIC_SOURCES_META: sources})
        return value


MCP_CANCEL_SEND_SECONDS = 1.0
"""Total time for a toolset's Stop notifications, including the serial HTTP writer."""


@dataclass
class _MCPCall:
    task_backed: bool
    request_id: str | int | None = None


_current_call: ContextVar[_MCPCall] = ContextVar("mcp_call")


class _MCPCalls:
    """Join admitted calls to the SDK writer's JSON-RPC ids for one static MCP toolset."""

    def __init__(self, server_sqid: str) -> None:
        self.server_sqid = server_sqid
        self.live: dict[str, _MCPCall] = {}
        self.sending: dict[str | int, asyncio.Event] = {}
        self.deadline: float | None = None

    async def tag(
        self,
        ctx: RunContext[Any],
        call: CallToolFunc,
        name: str,
        args: dict[str, Any],
    ) -> MCPToolResult:
        slot = _current_call.get()
        tag = token_hex(16)
        self.live[tag] = slot
        try:
            result = await call(name, args, metadata={"angee/call": tag})
            slot.request_id = None  # A later interruption during result processing cannot cancel a finished call.
            return result
        finally:
            # FastMCP's shielded call drain gives the POST hook time to capture the id before we drop the tag.
            del self.live[tag]

    async def request(self, request: httpx.Request) -> None:
        if request.method != "POST":
            return
        try:
            body = request.content
            if b"angee/call" not in body and b"notifications/cancelled" not in body:
                return
            message = json.loads(body)
        except httpx.RequestNotRead, ValueError, RecursionError:
            return
        match message:
            case {
                "method": "tools/call",
                "id": (int() | str()) as request_id,
                "params": {"_meta": {"angee/call": str() as tag}} as params,
            }:
                if slot := self.live.get(tag):
                    if "task" in params:
                        slot.task_backed = True
                    elif not slot.task_backed:
                        slot.request_id = request_id
            case {"method": "notifications/cancelled", "params": {"requestId": (int() | str()) as target}}:
                if target in self.sending:
                    request.extensions["angee/cancel"] = target

    async def response(self, response: httpx.Response) -> None:
        target = response.request.extensions.get("angee/cancel")
        if target is not None and (sent := self.sending.get(target)):
            sent.set()
            if not response.is_success:
                logger.info(
                    "MCP cancellation POST returned HTTP %s for server %s.", response.status_code, self.server_sqid
                )

    async def cancel(self, mcp: MCPToolset[Any], slot: _MCPCall) -> None:
        if slot.task_backed:
            logger.info("Skipping MCP cancellation for a task-backed call on server %s.", self.server_sqid)
            return
        request_id = slot.request_id
        if request_id is None:
            return
        initialized = mcp.client.initialize_result
        version = initialized.protocolVersion if initialized is not None else None
        if not isinstance(version, str) or version > "2025-11-25":
            return

        if self.deadline is None:
            self.deadline = monotonic() + MCP_CANCEL_SEND_SECONDS
        sent = self.sending[request_id] = asyncio.Event()
        cause = ""
        try:
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                return
            with anyio.move_on_after(remaining, shield=True):
                await mcp.client.cancel(request_id, reason="angee: turn stopped")
                # Client.cancel only hands off to the SDK's memory stream.
                await sent.wait()
        except Exception as error:
            # Exception text can include the tagged request.
            cause = f" ({type(error).__name__})"
        finally:
            del self.sending[request_id]
            if not sent.is_set():
                logger.info("MCP cancellation not confirmed sent for server %s%s.", self.server_sqid, cause)


def _args_validator(tool: Any, viewed: ViewedRecord | None) -> SchemaValidator:
    """Validate native arguments, filling the view-bound arguments the call omits with ``viewed``."""

    contract = (tool.meta or {}).get("angee")
    defaults = contract.get(VIEW_DEFAULTS_META) if isinstance(contract, dict) else None
    if not defaults or viewed is None or viewed.resource_type not in defaults.values():
        return _TOOL_ARGS_VALIDATOR
    fill = partial(view_default_arguments, defaults, viewed=viewed)
    return SchemaValidator(schema=core_schema.no_info_after_validator_function(fill, _TOOL_ARGS_SCHEMA))


@dataclass
class ToolGrantToolset(WrapperToolset[Any]):
    """Apply the same REBAC grant gate to an external MCP toolset."""

    access: ToolGrantAccess
    mcp: MCPToolset[Any]
    calls: _MCPCalls
    _redirect: httpx.HTTPStatusError | None = field(default=None, init=False, repr=False)

    async def for_run(self, ctx: RunContext[Any]) -> ToolGrantToolset:
        """The static transport and its cancellation target must share one live client."""
        if await super().for_run(ctx) is not self:
            raise RuntimeError("Remote tool cancellation requires a static MCP toolset.")
        return self

    async def __aexit__(self, *args: Any) -> bool | None:
        try:
            return await super().__aexit__(*args)
        except httpx.HTTPStatusError as error:
            # FastMCP awaits the failed session task again on disconnect.
            if error is not self._redirect:
                raise
            return None
        finally:
            self._redirect = None

    async def get_tools(self, ctx: Any) -> dict[str, ToolsetTool[Any]]:
        """Filter remote advertisement through the shared ``use`` grant set."""

        tools = await self.wrapped.get_tools(ctx)
        advertised = await self.access.advertised_tools(self.calls.server_sqid, tuple(tools))
        allowed: dict[str, ToolsetTool[Any]] = {}
        for name, tool in tools.items():
            if name not in advertised:
                continue
            if advertised[name]:
                tool = replace(tool, tool_def=replace(tool.tool_def, kind="unapproved"))
            allowed[name] = replace(tool, toolset=self)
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
            await self.access.check(self.calls.server_sqid, name, approved=ctx.tool_call_approved)
        except (DjangoPermissionDenied, PermissionDenied) as error:
            raise ToolRefused("You no longer have permission to use this tool.") from error
        await _dispatch(self.access.execution, ctx, name, tool_args)
        slot = _MCPCall(task_backed=bool((tool.tool_def.metadata or {}).get("task")))
        try:
            with _current_call.set(slot):
                return await self.wrapped.call_tool(name, tool_args, ctx, tool)
        except TurnStopped, asyncio.CancelledError:
            await self.calls.cancel(self.mcp, slot)
            raise
        except Exception as error:
            if isinstance(error, httpx.HTTPStatusError) and error.response.is_redirect:
                self._redirect = error
            logger.warning("Remote MCP tool %s failed after dispatch.", name, exc_info=True)
            return unknown_result()


def toolsets_for_session(
    session: Any, execution: SessionUpdateSink, *, viewed: ViewedRecord | None = None,
) -> list[Any]:
    """Return native plus remote toolsets authorized for ``session``, native tools defaulting to ``viewed``."""

    agent = session.agent
    restricted = agent.runtime_backend.native_read_tools_only
    access = ToolGrantAccess(agent.principal_subject(), execution=execution, selected_only=restricted, session=session)
    builtin = apps.get_model("agents", "MCPServer").objects.builtin()
    execution.require_live()
    native = AngeeToolset(access, str(builtin.sqid), viewed=viewed)
    if restricted:
        return [native]

    selected: dict[Any, set[str]] = defaultdict(set)
    external = agent.mcp_tools.system_context(reason="agents.runtime.tool_catalogue").filter(enabled=True).exclude(
        server_id=builtin.pk,
    ).exclude(pk__in=session.disabled_tool_ids())
    for server_id, name in external.values_list("server_id", "name"):
        selected[server_id].add(name)

    execution.require_live()
    toolsets: list[Any] = [native]
    for server in agent.mcp_servers.system_context(reason="agents.runtime.server_catalogue").select_related(
        "credential",
    ).order_by("name"):
        if server.builtin == BUILTIN_MCP_ANGEE:
            continue
        names = selected.get(server.pk)
        if not names:
            continue
        # Resolving transport authorization may refresh this server's credential.
        execution.require_live()
        calls = _MCPCalls(str(server.sqid))
        mcp: MCPToolset[Any] = MCPToolset(
            _transport_for(server, agent, calls),
            id=calls.server_sqid,
            tool_error_behavior="error",
            prefer_tasks=False,
            process_tool_call=calls.tag,
        )
        filtered = FilteredToolset(mcp.defer_loading(), filter_func=_tool_filter(frozenset(names)))
        toolsets.append(ToolGrantToolset(filtered, access, mcp, calls))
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


def _bounded_tool_result(value: Any, *, writer: bool) -> Any:
    """Return ``value`` inline when bounded, otherwise a truncated JSON preview."""

    serialized = canonical_json(json_safe(value))
    if len(serialized) <= MAX_TOOL_RESULT_CHARS:
        return value
    marker = _WRITE_TRUNCATED if writer else TOOL_RESULT_TRUNCATED
    return serialized[:MAX_TOOL_RESULT_CHARS - len(marker)] + marker


def _mcp_http_client(
    calls: _MCPCalls,
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
    **_: Any,
) -> httpx.AsyncClient:
    """Keep SDK defaults while preventing a redirect from replaying an admitted POST."""
    client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
    # MCP follows same-origin redirects itself even with HTTPX redirect following off.
    client.max_redirects = 0
    client.event_hooks["request"].append(calls.request)
    client.event_hooks["response"].append(calls.response)
    return client


def _transport_for(server: Any, agent: Any, calls: _MCPCalls) -> StreamableHttpTransport:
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
    return StreamableHttpTransport(url, headers=headers, httpx_client_factory=partial(_mcp_http_client, calls))


def _tool_filter(names: frozenset[str]) -> Callable[[Any, Any], bool]:
    """Return a typed pydantic-ai tool-definition filter."""

    def includes(_context: Any, definition: Any) -> bool:
        return bool(definition.name in names)

    return includes
