"""Map pydantic-ai stream events into the ACP updates consumed by agents/web.

The persisted vocabulary is deliberately the exact subset reduced by
``agents/web/src/acp-log.ts`` and ``acp-session.ts``:

* text/thought chunks: ``{sessionUpdate, content: {type: "text", text}}``;
* tool calls: ``{sessionUpdate: "tool_call", toolCallId, title, status:
  "pending", rawInput}``;
* tool execution: ``{sessionUpdate: "tool_call_update", toolCallId, title,
  status: "in_progress", rawInput}``;
* tool results: ``{sessionUpdate: "tool_call_update", toolCallId, status,
  rawOutput}``, ``failed`` for every ``ToolReturnPart.outcome`` but success.

``title`` is the function tool's name. The buffered runner uses native
function-tool events for progress and publishes text from the completed run.

Keeping the mapping in this runtime addon lets a future container recorder emit
the same runtime-neutral transcript without teaching the agents models about
pydantic-ai event classes.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from asgiref.sync import sync_to_async
from pydantic import BaseModel
from pydantic_ai import DeferredToolResults, RunContext
from pydantic_ai.capabilities import AbstractCapability, WrapToolExecuteHandler
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import (
    AgentStreamEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelResponsePart,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
)
from pydantic_ai.tools import ToolDefinition

from angee.agents.protocol import PUBLIC_SOURCES_META
from angee.agents.runners import SessionUpdateSink


class TrackedToolUpdates:
    """Track persisted open calls so a terminal run failure can settle every one."""

    def __init__(self, emit: SessionUpdateSink) -> None:
        self._emit = emit
        self._open: dict[str, None] = {}
        self._failures: dict[str, str] = {}

    def __call__(self, update: dict[str, Any]) -> None:
        """Persist one update and remember the resulting call state."""

        self._emit(update)
        if update.get("sessionUpdate") not in {"tool_call", "tool_call_update"}:
            return
        call_id = update.get("toolCallId")
        status = update.get("status")
        if not isinstance(call_id, str):
            return
        if status in {"pending", "in_progress"}:
            self._open.setdefault(call_id, None)
        elif status in {"completed", "failed"}:
            self._open.pop(call_id, None)
            self._failures.pop(call_id, None)

    def remember_failure(self, call_id: str, message: str) -> None:
        """Retain the public retry text until the native result event settles the call."""

        self._failures[call_id] = message

    def fail_open(self, fallback: str) -> None:
        """Settle calls whose terminal native failure produced no result event."""

        for call_id in tuple(self._open):
            self({
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "status": "failed",
                "rawOutput": self._failures.get(call_id, fallback),
            })


class ToolFailureUpdates(AbstractCapability[None]):
    """Remember a tool's public retry refusal before the SDK applies its retry limit."""

    def __init__(self, updates: TrackedToolUpdates) -> None:
        self._updates = updates

    async def wrap_tool_execute(
        self,
        ctx: RunContext[None],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        handler: WrapToolExecuteHandler,
    ) -> Any:
        """Keep the refusal available if exhausting retries suppresses the result event."""

        del ctx, tool_def
        try:
            return await handler(args)
        except Exception as error:
            if message := _model_retry_message(error):
                self._updates.remember_failure(call.tool_call_id, message)
            raise


def _model_retry_message(error: BaseException) -> str | None:
    """Return the public retry text retained in an SDK wrapper's exception chain."""

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ModelRetry):
            return current.message
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return None


class BufferedToolUpdates(AbstractCapability[None]):
    """Project actual function attempts and the native results they receive."""

    def __init__(self, emit: TrackedToolUpdates, deferred: DeferredToolResults | None) -> None:
        self._emit = sync_to_async(emit, thread_sensitive=True)
        self._supplied = set(deferred.to_tool_call_results()) if deferred is not None else set()
        self._skipped: set[str] = set()

    async def publish(self, event: AgentStreamEvent) -> None:
        """Pair unvalidated skip stubs without reporting them as actual tool work."""

        if isinstance(event, FunctionToolCallEvent):
            call_id = event.tool_call_id
            if event.args_valid is None and call_id not in self._supplied:
                self._skipped.add(call_id)
                return
            self._supplied.discard(call_id)
            await self._emit(_tool_call(event.part))
        elif isinstance(event, FunctionToolResultEvent):
            if event.tool_call_id in self._skipped:
                self._skipped.remove(event.tool_call_id)
                return
            await self._emit(_tool_result(event))

    async def before_tool_execute(
        self,
        ctx: RunContext[None],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        """Mark an admitted function call running at the execution boundary."""

        await self._emit(_tool_started(call))
        return args


def updates_for_event(event: Any) -> Iterable[dict[str, Any]]:
    """Project the native stream into ACP updates."""

    if isinstance(event, PartStartEvent):
        yield from updates_for_part(event.part)
    elif isinstance(event, PartDeltaEvent):
        if isinstance(event.delta, TextPartDelta) and event.delta.content_delta:
            yield _text_update("agent_message_chunk", event.delta.content_delta)
        elif isinstance(event.delta, ThinkingPartDelta) and event.delta.content_delta:
            yield _text_update("agent_thought_chunk", event.delta.content_delta)
    elif isinstance(event, FunctionToolCallEvent):
        yield _tool_started(event.part)
    elif isinstance(event, FunctionToolResultEvent):
        yield _tool_result(event)


def updates_for_part(part: ModelResponsePart) -> Iterable[dict[str, Any]]:
    """Project a whole response part for both buffered and streamed models."""

    if isinstance(part, TextPart) and part.content:
        yield _text_update("agent_message_chunk", part.content)
    elif isinstance(part, ThinkingPart) and part.content:
        yield _text_update("agent_thought_chunk", part.content)
    elif isinstance(part, ToolCallPart):
        yield _tool_call(part)


def approval_requests(requests: Any) -> list[dict[str, Any]]:
    """Return neutral decision payloads for pydantic-ai approval requests."""

    metadata = requests.metadata if isinstance(requests.metadata, dict) else {}
    return [
        {
            "tool_call_id": call.tool_call_id,
            "tool_name": call.tool_name,
            "args": _tool_args(call),
            "metadata": _json_value(metadata.get(call.tool_call_id, {})),
        }
        for call in requests.approvals
    ]


def _text_update(kind: str, text: str) -> dict[str, Any]:
    return {"sessionUpdate": kind, "content": {"type": "text", "text": text}}


def _tool_call(part: Any) -> dict[str, Any]:
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": part.tool_call_id,
        "title": part.tool_name,
        "status": "pending",
        "rawInput": _tool_args(part),
    }


def _tool_started(part: ToolCallPart) -> dict[str, Any]:
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": part.tool_call_id,
        "title": part.tool_name,
        "status": "in_progress",
        "rawInput": _tool_args(part),
    }


def _tool_result(event: FunctionToolResultEvent) -> dict[str, Any]:
    update = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": event.tool_call_id,
        "status": "completed" if event.part.outcome == "success" else "failed",
        "rawOutput": _json_value(event.part.content),
    }
    if update["status"] == "completed" and isinstance(event.part.metadata, dict):
        if sources := event.part.metadata.get(PUBLIC_SOURCES_META):
            update["_meta"] = {PUBLIC_SOURCES_META: _json_value(sources)}
    return update


def _tool_args(part: Any) -> Any:
    args = part.args
    if isinstance(args, str):
        try:
            return json.loads(args)
        except json.JSONDecodeError:
            return args
    return _json_value(args)


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, BaseModel):
        return _json_value(value.model_dump(mode="json"))
    return str(value)
