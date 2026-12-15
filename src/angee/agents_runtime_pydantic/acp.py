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
from collections.abc import Iterable, Iterator
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import dataclass, field
from typing import Any

from asgiref.sync import sync_to_async
from pydantic import BaseModel, ValidationError
from pydantic_ai import DeferredToolResults, RunContext, capture_run_messages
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
    ModelRequest,
    ModelResponsePart,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
    ToolSearchCallPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import ToolDefinition

from angee.agents.protocol import PUBLIC_SOURCES_META, TOOL_NOT_APPLIED, TOOL_OUTCOME_META, TOOL_OUTCOME_UNKNOWN
from angee.agents.runners import SessionUpdateSink, ToolAdmission, TurnStopped
from angee.agents_runtime_pydantic.toolsets import ToolRefused, current_admission, unknown_result


class TrackedToolUpdates:
    """Retain proven refusals until the SDK emits their results or exhausts retries."""

    def __init__(self, emit: SessionUpdateSink) -> None:
        self._emit = emit
        self._refused: dict[str, str] = {}

    def runner(self, deadline: float) -> AbstractAsyncContextManager[AbstractAsyncContextManager[None]]:
        return self._emit.runner(deadline)

    def require_live(self) -> None:
        self._emit.require_live()

    @sync_to_async
    def _deliver(self, update: dict[str, Any]) -> TurnStopped | None:
        # A sibling's admission failure can cancel the await while this delivery
        # finishes. Carry the stop back as a value so a cancelled waiter never
        # leaves the executor future holding an unobserved exception.
        try:
            self._emit(update)
        except TurnStopped as stopped:
            return stopped
        return None

    async def publish(self, update: dict[str, Any]) -> None:
        if stopped := await self._deliver(update):
            raise stopped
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

    async def fail_refused(self) -> None:
        for call_id, text in tuple(self._refused.items()):
            await self.publish(
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": call_id,
                    "status": "failed",
                    "rawOutput": text,
                }
            )


@dataclass
class ToolEvidence(AbstractCapability[None]):
    """Classify SDK failures against the admission bound to this call's task."""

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
        with current_admission.set(None):
            try:
                result = await handler(args)
            except TurnStopped:
                raise
            except Exception as error:
                if self.updates.remember_refusal(call.tool_call_id, error):
                    raise
                admission = current_admission.get()
                if (
                    admission
                    and admission.dispatched
                    and isinstance(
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
                    )
                ):
                    return unknown_result()
                if isinstance(error, SkipToolExecution) and not isinstance(call, ToolSearchCallPart):
                    raise ToolFailed(TOOL_NOT_APPLIED) from error
                raise
            admission = current_admission.get()
            if not (admission and admission.dispatched) and not isinstance(call, ToolSearchCallPart):
                raise ToolFailed(TOOL_NOT_APPLIED)
            return result


@dataclass
class TurnCheckpoint(AbstractCapability[None]):
    """Recheck after deployment validation and admit the final validated tool arguments."""

    execution: SessionUpdateSink
    _admissions: dict[tuple[str | None, int, str, str], ToolAdmission] = field(default_factory=dict, init=False)

    @contextmanager
    def capture_results(self, project: ToolEvents) -> Iterator[None]:
        """Drain the SDK's confirmed returns if delivery stops before the last sibling event."""
        with capture_run_messages() as messages:
            try:
                yield
            except BaseException:
                for position, message in enumerate(messages):
                    if not isinstance(message, ModelRequest):
                        continue
                    for part in message.parts:
                        if not isinstance(part, ToolReturnPart):
                            continue
                        key = (message.run_id, position, part.tool_name, part.tool_call_id)
                        if admission := self._admissions.get(key):
                            for update in project(FunctionToolResultEvent(part)):
                                self.execution.recover_result(update, admission=admission)
                raise

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="innermost")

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
        admission = await sync_to_async(self.execution.open_call, thread_sensitive=True)(
            call.tool_call_id,
            title=call.tool_name,
            raw_input=args,
            internal=isinstance(call, ToolSearchCallPart),
        )
        # The SDK appends this step's returns as the next request, even on interruption.
        # The position includes supplied history and distinguishes retries in this run.
        self._admissions[ctx.run_id, len(ctx.messages), call.tool_name, call.tool_call_id] = admission
        current_admission.set(admission)
        return args


class ToolEvents:
    """Pair native calls and results, suppressing output tools and unexecuted skip stubs."""

    def __init__(self, deferred: DeferredToolResults | None) -> None:
        self._supplied = set(deferred.to_tool_call_results()) if deferred is not None else set()
        self._skipped: set[tuple[str, str]] = set()

    def __call__(self, event: AgentStreamEvent) -> Iterable[dict[str, Any]]:
        if isinstance(event, FunctionToolCallEvent):
            call_id = event.tool_call_id
            if event.args_valid is None and call_id not in self._supplied:
                self._skipped.add((event.part.tool_name, call_id))
                return
            self._supplied.discard(call_id)
            yield _tool_call(event.part)
        elif isinstance(event, FunctionToolResultEvent):
            key = event.part.tool_name, event.tool_call_id
            if key in self._skipped:
                self._skipped.remove(key)
                return
            yield _tool_result(event.part)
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


def _tool_result(part: ToolReturnPart[Any]) -> dict[str, Any]:
    update = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": part.tool_call_id,
        "status": "completed" if part.outcome == "success" else "failed",
        "rawOutput": _json_value(part.content),
    }
    if isinstance(part.metadata, dict):
        if part.metadata.get(TOOL_OUTCOME_META) == TOOL_OUTCOME_UNKNOWN:
            update["status"] = "failed"
            update["_meta"] = {TOOL_OUTCOME_META: TOOL_OUTCOME_UNKNOWN}
        elif update["status"] == "completed" and (sources := part.metadata.get(PUBLIC_SOURCES_META)):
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
