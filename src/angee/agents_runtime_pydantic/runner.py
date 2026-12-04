"""pydantic-ai implementations of the runtime-neutral session runner and one-shot call runner."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from time import monotonic
from typing import Any, TypedDict, cast

from asgiref.sync import async_to_sync, sync_to_async
from django.core.exceptions import PermissionDenied
from pydantic_ai import (
    Agent,
    AgentRunResult,
    AgentRunResultEvent,
    DeferredToolRequests,
    DeferredToolResults,
    RunContext,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestContext
from pydantic_ai.output import OutputSpec, StructuredDict
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage, UsageLimits
from rebac import system_context

from angee.agents.backends import InferenceBackend
from angee.agents.context import render_view_context
from angee.agents.models import InferenceModel, normalize_inference_usage
from angee.agents.runners import SessionRunner, SessionUpdateSink, TurnOutcome
from angee.agents.runtimes import CallOutcome, CallRunner
from angee.agents_runtime_pydantic.acp import (
    BufferedToolUpdates,
    approval_requests,
    updates_for_event,
    updates_for_part,
)
from angee.agents_runtime_pydantic.toolsets import toolsets_for_session

MAX_RESTRICTED_HISTORY_BYTES = 40_000
MAX_RESTRICTED_OUTPUT_TOKENS = 2_048
MAX_RESTRICTED_REQUEST_BYTES = 72_000

_BINARY_CONTENT_OMITTED = "[Binary tool content omitted from persisted history; use a bounded file handle.]"
"""Replay-safe placeholder until the storage-handle follow-on lands."""
_TOOL_RESULT_OMITTED = "[Tool result omitted from replay to fit the history budget.]"
_TURN_DETAILS_OMITTED = "[Details of this turn omitted from replay for size.]"
_QUESTION_OMITTED = "[Previous question omitted from replay for size.]"
_ANSWER_OMITTED = "[Previous answer omitted from replay for size.]"
_DEFERRED_REPLAY_ERROR = "Deferred tools exceed the replay budget."

type SessionOutput = str | DeferredToolRequests
"""The native output handled by both the turn outcome and the ACP transcript."""


class PydanticAISessionRunner(SessionRunner):
    """Execute one bounded turn with pydantic-ai and return neutral state."""

    def agent_capabilities(self) -> tuple[AbstractCapability[Any], ...]:
        """Return additional native capabilities constructed for this run."""

        return ()

    def agent_output_type(self) -> tuple[OutputSpec[SessionOutput], ...]:
        """Return native output forms that render text or request deferred tools."""

        return (str, DeferredToolRequests)

    def run_turn(
        self,
        session: Any,
        turn: Any,
        *,
        deferred_results: list[Mapping[str, Any]],
        emit: SessionUpdateSink,
        deadline: float,
    ) -> TurnOutcome:
        """Replay this session and execute the next turn as its agent principal."""

        agent = session.agent
        bounded = agent.runtime_backend.bounded_chat
        model = session.effective_model
        deployment = session.require_inference_deployment()
        history = ModelMessagesTypeAdapter.validate_python(session.replay_state or [])
        if bounded:
            history = _bounded_history(
                history, budget=MAX_RESTRICTED_HISTORY_BYTES, compact_latest=not deferred_results,
            )
            if deferred_results and not history:
                return TurnOutcome(kind="failed", error=_DEFERRED_REPLAY_ERROR)
        toolsets = toolsets_for_session(session)
        inference_model = agent.inference_model(model)
        model_settings = _model_settings(model, bounded=bounded)
        limits = _usage_limits(bounded=bounded)
        deferred = _deferred_tool_results(deferred_results)
        prompt: str | list[str] | None = None
        if deferred is None:
            context = render_view_context(agent, turn.context, session=session)
            # Native user content persists in all_messages(); instructions apply only to this run.
            prompt = [context, str(turn.prompt)] if context else str(turn.prompt)
        return async_to_sync(self._run_async)(
            prompt=prompt,
            history=history,
            deferred=deferred,
            instructions=session.agent.instructions.strip(),
            inference_model=inference_model,
            catalogue_model=model,
            toolsets=toolsets,
            limits=limits,
            emit=emit,
            deadline=deadline,
            model_settings=model_settings,
            bounded=bounded,
            deployment_check=_DeploymentCheck(session, str(agent.runtime_class), deployment, bounded=bounded),
        )

    async def _run_async(
        self,
        *,
        prompt: str | list[str] | None,
        history: list[Any],
        deferred: DeferredToolResults | None,
        instructions: str,
        inference_model: AbstractAsyncContextManager[Model],
        toolsets: list[Any],
        limits: UsageLimits,
        emit: SessionUpdateSink,
        deadline: float,
        model_settings: ModelSettings | None = None,
        catalogue_model: InferenceModel | None = None,
        bounded: bool = False,
        deployment_check: _DeploymentCheck | None = None,
    ) -> TurnOutcome:
        async with asyncio.timeout(deadline - monotonic()), inference_model as model:
            capabilities = list(self.agent_capabilities())
            buffered_updates = None
            if deployment_check is not None:
                capabilities.append(deployment_check)
            if bounded:
                buffered_updates = BufferedToolUpdates(emit, deferred)
                capabilities.append(buffered_updates)
            agent: Agent[None, SessionOutput] = Agent(
                model=model,
                model_settings=model_settings,
                instructions=instructions,
                toolsets=toolsets,
                capabilities=capabilities,
                output_type=self.agent_output_type(),
            )
            options: _RunOptions = {
                "message_history": history,
                "deferred_tool_results": deferred,
                "usage_limits": limits,
            }
            try:
                if buffered_updates is None:
                    result: AgentRunResult[SessionOutput] | None = None
                    async with agent.run_stream_events(prompt, **options) as events:
                        async for event in events:
                            if isinstance(event, AgentRunResultEvent):
                                result = event.result
                                continue
                            for update in updates_for_event(event):
                                await sync_to_async(emit, thread_sensitive=True)(update)
                else:
                    result = await _run_buffered(agent, prompt, buffered_updates, options)
            except _RestrictedRequestTooLarge as error:
                return TurnOutcome(kind="failed", error=str(error))
            except UsageLimitExceeded:
                return TurnOutcome(kind="failed", error="The agent reached its turn limit. Try a narrower question.")
            except (ModelAPIError, UnexpectedModelBehavior) as error:
                # Tool execution and journal delivery also run inside this boundary.
                transient = (
                    catalogue_model is not None and await sync_to_async(catalogue_model.is_transient_error)(error)
                )
                diagnostic = InferenceBackend.failure_diagnostic(error, transient=transient)
                return TurnOutcome(kind="failed", error=diagnostic.message)
            if result is None:
                raise RuntimeError("Pydantic AI completed without a result.")

            usage = normalize_inference_usage(result.usage)
            output = result.output
            pending = isinstance(output, DeferredToolRequests)
            messages = _without_binary_content(result.all_messages())
            if bounded:
                messages = _bounded_history(messages, budget=MAX_RESTRICTED_HISTORY_BYTES, compact_latest=not pending)
                if pending and not messages:
                    return TurnOutcome(kind="failed", usage=usage, error=_DEFERRED_REPLAY_ERROR)
            replay_state = ModelMessagesTypeAdapter.dump_python(messages, mode="json")
            if isinstance(output, DeferredToolRequests):
                requests = approval_requests(output)
                if not requests and output.calls:
                    raise ValueError("External deferred tools are not supported by the pydantic runtime.")
                return TurnOutcome(
                    kind="needs_approval",
                    usage=usage,
                    approval_requests=requests,
                    replay_state=replay_state,
                )
            if not isinstance(output, str):
                raise TypeError("Pydantic AI session output must be text or a deferred tool request.")
            if buffered_updates is not None and not output.strip():
                return TurnOutcome(
                    kind="failed", usage=usage,
                    error="The model returned no answer. Retry or narrow your question.",
                )
            outcome = TurnOutcome(
                kind="completed",
                usage=usage,
                text=output,
                replay_state=replay_state,
            )
        if buffered_updates is not None:
            for update in updates_for_part(TextPart(outcome.text)):
                await sync_to_async(emit, thread_sensitive=True)(update)
        return outcome


class PydanticAICallRunner(CallRunner):
    """Ask the agent's bound model once for one object under a JSON schema, with no tools."""

    def run_call(self, agent: Any, prompt: str, *, output_schema: dict[str, Any], deadline: float) -> CallOutcome:
        """Bind the agent's model, make exactly one request and turn its failures into a public reason.

        ``StructuredDict`` checks only that the answer is an object; the caller
        validates it against ``output_schema``. Usage is recorded for every
        request made, including an answer the caller later rejects.
        """

        model = agent.model
        inference_model = agent.inference_model(model)
        failures = model.request_error_types()
        usage = RunUsage()
        try:
            output = async_to_sync(self._run_async)(
                prompt=prompt,
                instructions=agent.instructions.strip(),
                inference_model=inference_model,
                output_schema=output_schema,
                model_settings=_model_settings(model, bounded=agent.runtime_backend.bounded_chat),
                usage=usage,
                deadline=deadline,
            )
        except TimeoutError:
            return CallOutcome(error="The agent call exceeded its time limit.")
        except UsageLimitExceeded:
            return CallOutcome(error="The model did not answer within one request.")
        except failures as error:
            diagnostic = InferenceBackend.failure_diagnostic(error, transient=model.is_transient_error(error))
            return CallOutcome(error=diagnostic.message)
        finally:
            model.record_usage(usage, operation="agent_call", role=agent.runtime_backend.inference_approval_role or "")
        return CallOutcome(output=output)

    @staticmethod
    async def _run_async(
        *,
        prompt: str,
        instructions: str,
        inference_model: AbstractAsyncContextManager[Model],
        output_schema: dict[str, Any],
        model_settings: ModelSettings | None,
        usage: RunUsage,
        deadline: float,
    ) -> dict[str, Any]:
        async with asyncio.timeout(deadline - monotonic()), inference_model as model:
            agent: Agent[None, dict[str, Any]] = Agent(
                model=model,
                model_settings=model_settings,
                instructions=instructions,
                output_type=StructuredDict(output_schema),
                retries=0,
            )
            result = await agent.run(prompt, usage_limits=UsageLimits(request_limit=1), usage=usage)
        return result.output


@dataclasses.dataclass
class _DeploymentCheck(AbstractCapability[None]):
    """Validate the bound destination and any request budget before native inference."""

    session: Any
    runtime_class: str
    deployment: Mapping[str, str] | None
    bounded: bool = False

    def _check(self) -> None:
        with system_context(reason="agents.inference.recheck_deployment"):
            fresh = type(self.session).system_queryset().select_related("agent").filter(pk=self.session.pk).first()
            if (
                fresh is None or str(fresh.agent.runtime_class) != self.runtime_class
                or fresh.agent.chat_runtime_blocker() is not None
            ):
                raise PermissionDenied("The inference runtime changed during this turn.")
            if fresh.require_inference_deployment() != self.deployment:
                raise PermissionDenied("The inference deployment changed during this turn.")

    async def prepare_model_request(
        self,
        ctx: RunContext[None],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        await sync_to_async(self._check, thread_sensitive=True)()
        messages = request_context.messages
        if self.bounded and len(ModelMessagesTypeAdapter.dump_json(messages)) > MAX_RESTRICTED_REQUEST_BYTES:
            bounded = _bounded_history(messages, budget=MAX_RESTRICTED_REQUEST_BYTES)
            if not bounded:
                raise _RestrictedRequestTooLarge(
                    "The current turn exceeds the model request budget. Try a narrower question."
                )
            return dataclasses.replace(request_context, messages=bounded)
        return request_context


class _RunOptions(TypedDict):
    message_history: list[ModelMessage]
    deferred_tool_results: DeferredToolResults | None
    usage_limits: UsageLimits


async def _run_buffered(
    agent: Agent[Any, SessionOutput],
    prompt: str | list[str] | None,
    updates: BufferedToolUpdates,
    options: _RunOptions,
) -> AgentRunResult[SessionOutput] | None:
    """Drive native inference and publish function tool progress as it occurs."""

    async with agent.iter(prompt, **options) as run:
        async for node in run:
            if Agent.is_call_tools_node(node):
                async with node.stream(run.ctx) as events:
                    async for event in events:
                        await updates.publish(event)
    return run.result


class _RestrictedRequestTooLarge(UsageLimitExceeded):
    """The current turn alone exceeds the request budget."""


def _bounded_history(
    messages: Sequence[ModelMessage], *, budget: int, compact_latest: bool = False,
) -> list[ModelMessage]:
    """Keep the newest whole turns within the serialized byte budget."""

    if len(ModelMessagesTypeAdapter.dump_json(list(messages))) <= budget:
        return list(messages)
    starts = [
        index for index, message in enumerate(messages)
        if isinstance(message, ModelRequest)
        and any(isinstance(part, UserPromptPart) for part in message.parts)
        and not any(isinstance(part, ToolReturnPart) for part in message.parts)
    ]
    suffix: list[ModelMessage] = []
    for start in reversed(starts):
        candidate = list(messages[start:])
        if len(ModelMessagesTypeAdapter.dump_json(candidate)) > budget:
            if not suffix and compact_latest:
                return _compact_completed_turn(candidate, budget)
            break
        suffix = candidate
    return suffix


def _compact_completed_turn(messages: list[ModelMessage], budget: int) -> list[ModelMessage]:
    """Omit ordinary tool contents while preserving typed tool results and paired IDs."""

    compact = [
        dataclasses.replace(message, parts=[
            dataclasses.replace(cast(ToolReturnPart[Any], part), content=_TOOL_RESULT_OMITTED, metadata=None)
            if type(part) is ToolReturnPart else part
            for part in message.parts
        ]) if isinstance(message, ModelRequest) else message
        for message in messages
    ]
    if len(ModelMessagesTypeAdapter.dump_json(compact)) <= budget:
        return compact

    # If the remaining turn is oversized, keep the dialogue in native message
    # roles and omit tool calls and results together.
    prompt = ModelRequest(parts=[part for part in messages[0].parts if isinstance(part, UserPromptPart)])
    answer = ModelResponse(parts=[
        TextPart(_TURN_DETAILS_OMITTED),
        *(part for part in messages[-1].parts if isinstance(part, TextPart)),
    ])
    dialogue: list[ModelMessage] = [prompt, answer]
    if len(ModelMessagesTypeAdapter.dump_json(dialogue)) > budget:
        dialogue[0] = ModelRequest.user_text_prompt(_QUESTION_OMITTED)
    if len(ModelMessagesTypeAdapter.dump_json(dialogue)) > budget:
        dialogue[1] = ModelResponse(parts=[TextPart(_ANSWER_OMITTED)])
    return dialogue


def _deferred_tool_results(results: list[Mapping[str, Any]]) -> DeferredToolResults | None:
    """Project resolved tool decisions into pydantic-ai approvals."""

    if not results:
        return None
    deferred = DeferredToolResults()
    for result in results:
        tool_call_id = str(result.get("tool_call_id") or "")
        if not tool_call_id:
            continue
        deferred.approvals[tool_call_id] = bool(result.get("approved"))
    return deferred


def _without_binary_content(value: Any) -> Any:
    """Copy a message tree with raw ``BinaryContent`` replaced by a handle marker.

    Binary bytes are never persisted in ``AgentSession.replay_state``. The
    storage-file handle design is a named follow-on; until then the persisted
    transcript records that content was omitted while the live turn may still
    show the bounded result to the model.
    """

    if isinstance(value, BinaryContent):
        return _BINARY_CONTENT_OMITTED
    if isinstance(value, Mapping):
        return {key: _without_binary_content(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_binary_content(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_without_binary_content(item) for item in value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        updates = {
            field.name: _without_binary_content(getattr(value, field.name))
            for field in dataclasses.fields(value)
            if field.init
        }
        return dataclasses.replace(value, **updates)
    return value


def _model_settings(model: InferenceModel | None, *, bounded: bool) -> ModelSettings | None:
    """Return the provider's request settings; a bounded runtime turns thinking off and caps output."""

    if model is None:
        return None
    requested: ModelSettings = {"thinking": False} if bounded else {}
    settings = model.provider.backend.request_settings(requested)
    if bounded:
        settings = settings or {}
        settings["max_tokens"] = min(
            settings.get("max_tokens") or MAX_RESTRICTED_OUTPUT_TOKENS,
            model.max_output_tokens or MAX_RESTRICTED_OUTPUT_TOKENS,
            MAX_RESTRICTED_OUTPUT_TOKENS,
        )
    return settings


def _usage_limits(*, bounded: bool = False) -> UsageLimits:
    """Bound model requests within one turn independently of context capacity."""

    if bounded:
        return UsageLimits(request_limit=12, tool_calls_limit=16, total_tokens_limit=96_000)
    return UsageLimits(request_limit=50)
