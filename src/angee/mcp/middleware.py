"""Per-call MCP middleware: bracket each tool body in the authenticated REBAC actor.

The MCP analog of rebac's ``ActorMiddleware``. The transport authenticates the bearer
(:class:`~angee.mcp.verifier.RebacTokenVerifier`) and FastMCP stashes the resolved
actor on the request; this reads it back off
:func:`~fastmcp.server.dependencies.get_access_token` and enters
``rebac.actor_context`` for the duration of the tool call. Tool bodies — and any
GraphQL execution they drive — then scope to that actor through rebac's ambient
:func:`rebac.current_actor`. A configured catalogue access hook filters the tools
advertised to that actor and authorizes each invocation again.
"""

from __future__ import annotations

from collections.abc import Sequence

from asgiref.sync import sync_to_async
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from rebac import SubjectRef, actor_context

from angee.base.hooks import resolve_hook
from mcp.types import CallToolRequestParams, ListToolsRequest


class ActorMiddleware(Middleware):
    """Enter the authenticated REBAC actor's context around every tool call."""

    async def on_list_tools(
        self, context: MiddlewareContext[ListToolsRequest], call_next: CallNext[ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        """Advertise only the tools the authenticated actor may invoke."""

        tools = await call_next(context)
        names = await self._allowed_names(_request_actor(), tuple(tool.name for tool in tools))
        return [tool for tool in tools if tool.name in names]

    async def on_call_tool(
        self, context: MiddlewareContext[CallToolRequestParams], call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        """Run the tool body under ``actor_context`` so its querysets scope to the actor."""

        actor = _request_actor()
        name = context.message.name
        if name not in await self._allowed_names(actor, (name,)):
            raise ToolError("This tool is unavailable to the authenticated actor.")
        if actor is None:
            return await call_next(context)
        with actor_context(actor):
            return await call_next(context)

    @staticmethod
    async def _allowed_names(actor: SubjectRef | None, names: tuple[str, ...]) -> frozenset[str]:
        access = resolve_hook("ANGEE_MCP_TOOL_ACCESS")
        if access is None:
            return frozenset(names)
        if actor is None:
            return frozenset()
        return await sync_to_async(access, thread_sensitive=True)(actor, names)


def _request_actor() -> SubjectRef | None:
    """Return the actor FastMCP authenticated for this request, or ``None``.

    The verifier stored the canonical subject string on the token's ``subject``; this
    parses it back into a :class:`~rebac.SubjectRef`. ``None`` when the request carried
    no authenticated token (then the body runs actor-less and rebac denies it).
    """

    token = get_access_token()
    subject = token.subject if token is not None else None
    return SubjectRef.parse(subject) if subject else None
