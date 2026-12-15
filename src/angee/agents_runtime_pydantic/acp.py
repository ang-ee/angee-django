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

Only the execution sink writes in-progress openings. An unconfirmed result carries
the unknown marker and is never a retry request. ``title`` is the function tool's name. The buffered runner uses native
function-tool events for progress and publishes text from the completed run.

Keeping the mapping in this runtime addon lets a future container recorder emit
the same runtime-neutral transcript without teaching the agents models about
pydantic-ai event classes.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from asgiref.sync import sync_to_async
from pydantic import BaseModel, ValidationError
from pydantic_ai import DeferredToolResults, RunContext
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, WrapToolExecuteHandler
from pydantic_ai.exceptions import (
    ModelRetry,
    RunCancelled,
    SkipToolExecution,
    ToolFailed,
    ToolFailedError,
    ToolRetryError,
    UnexpectedModelBehavior,
)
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
    ToolSearchCallPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset

from angee.agents.protocol import PUBLIC_SOURCES_META, TOOL_NOT_APPLIED, TOOL_OUTCOME_META, TOOL_OUTCOME_UNKNOWN
from angee.agents.runners import SessionUpdateSink, TurnStopped
from angee.agents_runtime_pydantic.toolsets import DispatchedToolset, ToolInvocation, ToolRefused, current_invocation


class TrackedToolUpdates:
    """Retain proven refusals until the SDK emits their results or exhausts retries."""

    def __init__(self, emit: SessionUpdateSink) -> None:
        self._emit = emit
        self._refused: dict[str, str] = {}
        self.open_call = emit.open_call
        self.dispatch = emit.dispatch
        self.guard_mutation = emit.guard_mutation
        self.checkpoint = emit.checkpoint
        self.runner = emit.runner
        self.record_usage = emit.record_usage

    def __call__(self, update: dict[str, Any]) -> None:
        self._emit(update)
        if update.get("status") in ("completed", "failed"):
            self._refused.pop(update["toolCallId"], None)

    def remember_refusal(self, call_id: str, error: BaseException) -> bool:
        """Find explicit refusal even when the SDK wraps the exhausted attempt."""
        seen: set[int] = set()
        current: BaseException | None = error
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, ToolRefused):
                self._refused[call_id] = current.message
                return True
            current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        return False

    def fail_refused(self) -> None:
        for call_id, text in tuple(self._refused.items()):
            self(
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": call_id,
                    "status": "failed",
                    "rawOutput": text,
                }
            )


@dataclass
class ToolEvidence(AbstractCapability[None]):
    """Classify failures across the entire SDK lifecycle, including before and after hooks."""

    updates: TrackedToolUpdates

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="outermost")

    async def wrap_tool_execute(
        self,
        ctx: RunContext[None],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        handler: WrapToolExecuteHandler,
    ) -> Any:
        invocation = ToolInvocation()
        with current_invocation.set(invocation):
            try:
                result = await handler(args)
            except TurnStopped:
                raise
            except Exception as error:
                if invocation.result_failed or invocation.committed:
                    return invocation.failed_result()
                if self.updates.remember_refusal(call.tool_call_id, error):
                    raise
                if invocation.dispatched and isinstance(
                    error,
                    (
                        ModelRetry,
                        ValidationError,
                        ToolFailed,
                        RunCancelled,
                        SkipToolExecution,
                        ToolFailedError,
                        ToolRetryError,
                        UnexpectedModelBehavior,
                    ),
                ):
                    return invocation.failed_result()
                if isinstance(error, SkipToolExecution) and not isinstance(call, ToolSearchCallPart):
                    raise ToolFailed(TOOL_NOT_APPLIED) from error
                raise
            if invocation.result_failed:
                return invocation.failed_result()
            if not invocation.dispatched and not isinstance(call, ToolSearchCallPart):
                raise ToolFailed(TOOL_NOT_APPLIED)
            return result


@dataclass
class TurnCheckpoint(AbstractCapability[None]):
    """Recheck after deployment validation and admit the final validated tool arguments."""

    execution: SessionUpdateSink

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="innermost")

    def get_wrapper_toolset(self, toolset: AbstractToolset[None]) -> AbstractToolset[None]:
        """Wrap the combined function tools, including those contributed by capabilities."""
        return DispatchedToolset(toolset, self.execution)

    async def prepare_model_request(
        self,
        ctx: RunContext[None],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        await sync_to_async(self.execution.checkpoint, thread_sensitive=True)()
        return request_context

    async def before_tool_execute(
        self,
        ctx: RunContext[None],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        current_invocation.get().admission = await sync_to_async(self.execution.open_call, thread_sensitive=True)(
            call.tool_call_id,
            title=call.tool_name,
            raw_input=args,
            internal=isinstance(call, ToolSearchCallPart),
        )
        return args


class ToolEvents:
    """Pair native calls and results, suppressing output tools and unexecuted skip stubs."""

    def __init__(self, deferred: DeferredToolResults | None) -> None:
        self._supplied = set(deferred.to_tool_call_results()) if deferred is not None else set()
        self._skipped: set[str] = set()

    def __call__(self, event: AgentStreamEvent) -> Iterable[dict[str, Any]]:
        if isinstance(event, FunctionToolCallEvent):
            call_id = event.tool_call_id
            if event.args_valid is None and call_id not in self._supplied:
                self._skipped.add(call_id)
                return
            self._supplied.discard(call_id)
            yield _tool_call(event.part)
        elif isinstance(event, FunctionToolResultEvent):
            if event.tool_call_id in self._skipped:
                self._skipped.remove(event.tool_call_id)
                return
            yield _tool_result(event)
        elif isinstance(event, PartStartEvent):
            yield from updates_for_part(event.part)
        elif isinstance(event, PartDeltaEvent):
            if isinstance(event.delta, TextPartDelta) and event.delta.content_delta:
                yield _text_update("agent_message_chunk", event.delta.content_delta)
            elif isinstance(event.delta, ThinkingPartDelta) and event.delta.content_delta:
                yield _text_update("agent_thought_chunk", event.delta.content_delta)


def updates_for_part(part: ModelResponsePart) -> Iterable[dict[str, Any]]:
    """Project a whole response part for both buffered and streamed models."""

    if isinstance(part, TextPart) and part.content:
        yield _text_update("agent_message_chunk", part.content)
    elif isinstance(part, ThinkingPart) and part.content:
        yield _text_update("agent_thought_chunk", part.content)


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


def _tool_result(event: FunctionToolResultEvent) -> dict[str, Any]:
    update = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": event.tool_call_id,
        "status": "completed" if event.part.outcome == "success" else "failed",
        "rawOutput": _json_value(event.part.content),
    }
    if isinstance(event.part.metadata, dict):
        if event.part.metadata.get(TOOL_OUTCOME_META) == TOOL_OUTCOME_UNKNOWN:
            update["status"] = "failed"
            update["_meta"] = {TOOL_OUTCOME_META: TOOL_OUTCOME_UNKNOWN}
        elif update["status"] == "completed" and (sources := event.part.metadata.get(PUBLIC_SOURCES_META)):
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
