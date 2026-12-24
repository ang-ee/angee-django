"""pydantic-ai implementation of the runtime-neutral persisted session runner."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from datetime import tzinfo
from functools import partial
from typing import Any, TypedDict, cast

from asgiref.sync import async_to_sync, sync_to_async
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from pydantic_ai import (
    Agent,
    AgentRunResult,
    AgentRunResultEvent,
    DeferredToolRequests,
    DeferredToolResults,
    ModelRetry,
    RunContext,
    StructuredDict,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    BinaryContent,
    InstructionPart,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestContext
from pydantic_ai.output import OutputSpec
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage, UsageLimits
from rebac import system_context

from angee.agents.backends import InferenceBackend
from angee.agents.context import readable_viewed_record, render_current_date, render_view_context
from angee.agents.models import InferenceModel, normalize_inference_usage
from angee.agents.runners import SessionRunner, SessionUpdateSink, TurnOutcome
from angee.agents_runtime_pydantic.acp import (
    ToolEvents,
    ToolEvidence,
    TrackedToolUpdates,
    TurnCheckpoint,
    approval_requests,
    updates_for_part,
)
from angee.agents_runtime_pydantic.toolsets import (
    AngeeToolset,
    DispatchedToolset,
    ToolGrantToolset,
    toolsets_for_session,
)
from angee.base.validators import validate
from angee.integrate.credentials import credential_liveness

MAX_RESTRICTED_HISTORY_BYTES = 40_000
MAX_RESTRICTED_REQUEST_BYTES = 72_000

_BINARY_CONTENT_OMITTED = "[Binary tool content omitted from persisted history; use a bounded file handle.]"
"""Replay-safe placeholder until the storage-handle follow-on lands."""
_TOOL_RESULT_OMITTED = "[Tool result omitted from replay to fit the history budget.]"
_TURN_DETAILS_OMITTED = "[Details of this turn omitted from replay for size.]"
_QUESTION_OMITTED = "[Previous question omitted from replay for size.]"
_ANSWER_OMITTED = "[Previous answer omitted from replay for size.]"
_DEFERRED_REPLAY_ERROR = "Deferred tools exceed the replay budget."

type SessionOutput = str | dict[str, Any] | DeferredToolRequests
"""The native output handled by both the turn outcome and the ACP transcript."""


class PydanticAISessionRunner(SessionRunner):
    """Execute one bounded turn with pydantic-ai and return neutral state.

    Capabilities and output tools supplied by subclasses are trusted deployment
    code outside the runner's tool admission and result guarantees.
    """

    def agent_capabilities(self) -> tuple[AbstractCapability[Any], ...]:
        """Return additional native capabilities for this run before the deployment check."""

        return ()

    def agent_output_type(self) -> tuple[OutputSpec[SessionOutput], ...]:
        """Return the output forms for this run. A schema replaces only ``str``.

        Callable output tools run without tool admission and must return a ``SessionOutput``.
        """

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

        prepare = partial(self._prepare, session, turn, deferred_results, emit)
        return async_to_sync(self._run_async)(prepare, emit=emit, deadline=deadline)

    def _prepare(
        self,
        session: Any,
        turn: Any,
        deferred_results: list[Mapping[str, Any]],
        emit: SessionUpdateSink,
    ) -> _PreparedTurn | TurnOutcome:
        """Resolve the catalogue and credentials on the task thread under the runner's work deadline."""
        agent = session.agent
        bounded = agent.runtime_backend.bounded_chat
        model = session.effective_model
        emit.require_live()
        deployment = session.require_inference_deployment()
        history = ModelMessagesTypeAdapter.validate_python(session.replay_state or [])
        if bounded:
            history = _bounded_history(
                history,
                budget=MAX_RESTRICTED_HISTORY_BYTES,
                compact_latest=not deferred_results,
            )
            if deferred_results and not history:
                return TurnOutcome(kind="failed", error=_DEFERRED_REPLAY_ERROR)
        emit.require_live()
        # Tools default view-bound arguments to the record this conversation last attached,
        # when the person asking and the agent can both read it now.
        viewed = readable_viewed_record(session, turn.view_in_effect(), viewer=turn.created_by)
        toolsets = toolsets_for_session(session, emit, viewed=viewed)
        emit.require_live()
        with credential_liveness.set(emit.require_live):
            inference_model = agent.inference_model(model)
        emit.require_live()
        model_settings = agent.runtime_backend.model_settings(model) if model is not None else None
        limits = _usage_limits(bounded=bounded)
        deferred = _deferred_tool_results(deferred_results)
        prompt: str | list[str] | None = None
        if deferred is None:
            emit.require_live()
            context = render_view_context(agent, turn.context, session=session)
            # Native user content persists in all_messages(); instructions apply only to this run.
            prompt = [context, str(turn.prompt)] if context else str(turn.prompt)
        return _PreparedTurn(
            prompt=prompt,
            output_schema=turn.output_schema,
            history=history,
            deferred=deferred,
            instructions=agent.instructions.strip(),
            zone=timezone.get_current_timezone(),
            inference_model=inference_model,
            catalogue_model=model,
            toolsets=toolsets,
            limits=limits,
            model_settings=model_settings,
            bounded=bounded,
            deployment_check=_DeploymentCheck(session, str(agent.runtime_class), deployment, bounded=bounded),
        )

    async def _run_async(
        self,
        prepare: Callable[[], _PreparedTurn | TurnOutcome],
        *,
        emit: SessionUpdateSink,
        deadline: float,
    ) -> TurnOutcome:
        async with emit.runner(deadline) as work:
            async with AsyncExitStack() as stack, work:
                turn = await sync_to_async(prepare, thread_sensitive=True)()
                if isinstance(turn, TurnOutcome):
                    return turn
                emit.require_live()
                model = await stack.enter_async_context(turn.inference_model)
                emit.require_live()
                outcome = await turn.run(model, emit, runner=self)
            if turn.bounded and outcome.kind == "completed":
                for update in updates_for_part(TextPart(outcome.text)):
                    await sync_to_async(emit, thread_sensitive=True)(update)
            return outcome


@dataclasses.dataclass(kw_only=True, slots=True)
class _PreparedTurn:
    """Inputs resolved on the task thread for one SDK run on the runner loop."""

    prompt: str | list[str] | None
    history: list[ModelMessage]
    output_schema: dict[str, Any] | None = None
    deferred: DeferredToolResults | None
    instructions: str
    zone: tzinfo
    """The zone each request states its current date in."""
    inference_model: AbstractAsyncContextManager[Model]
    toolsets: list[Any]
    limits: UsageLimits
    model_settings: ModelSettings | None = None
    catalogue_model: InferenceModel | None = None
    bounded: bool = False
    deployment_check: _DeploymentCheck | None = None

    def current_date(self) -> InstructionPart:
        """Today's date as a named dynamic instruction, recomputed for every request.

        A change is appended to history as an instruction delta, so the cached prefix
        survives a new day.
        """

        return InstructionPart(render_current_date(self.zone), name="current_date", on_change="append")

    async def run(self, model: Model, emit: SessionUpdateSink, *, runner: PydanticAISessionRunner) -> TurnOutcome:
        updates = TrackedToolUpdates(emit)
        project = ToolEvents(self.deferred)
        capabilities: list[AbstractCapability[Any]] = [ToolEvidence(updates), *runner.agent_capabilities()]
        if self.deployment_check is not None:
            capabilities.append(self.deployment_check)
        checkpoint = TurnCheckpoint(emit)
        capabilities.append(checkpoint)
        output_type = runner.agent_output_type()
        if self.output_schema is not None:
            answer_type = StructuredDict(self.output_schema, name="answer")
            output_type = tuple(answer_type if kind is str else kind for kind in output_type)
        agent: Agent[None, SessionOutput] = Agent(
            model=model,
            model_settings=self.model_settings,
            instructions=[self.instructions, self.current_date],
            toolsets=[
                tools if type(tools) in (AngeeToolset, ToolGrantToolset) else DispatchedToolset(tools, emit)
                for tools in self.toolsets
            ],
            capabilities=capabilities,
            output_type=output_type,
        )
        if self.output_schema is not None:
            agent.output_validator(_matching(self.output_schema))
        options: _RunOptions = {
            "message_history": self.history,
            "deferred_tool_results": self.deferred,
            "usage_limits": self.limits,
        }
        usage: dict[str, int] = {}

        def record_usage(confirmed: RunUsage) -> None:
            nonlocal usage
            usage = normalize_inference_usage(confirmed)
            emit.record_usage(usage)

        try:
            with checkpoint.capture_results(project):
                if not self.bounded:
                    result: AgentRunResult[SessionOutput] | None = None
                    async with agent.run_stream_events(self.prompt, **options) as events:
                        async for event in events:
                            if isinstance(event, AgentRunResultEvent):
                                result = event.result
                                record_usage(result.usage)
                                continue
                            for update in project(event):
                                await updates.publish(update)
                else:
                    result = await _run_buffered(agent, self.prompt, project, updates.publish, options, record_usage)
        except _RestrictedRequestTooLarge as error:
            return await _failed_outcome(updates, str(error))
        except UsageLimitExceeded:
            return await _failed_outcome(updates, "The agent reached its turn limit. Try a narrower question.")
        except (ModelAPIError, UnexpectedModelBehavior) as error:
            # Tool execution and journal delivery also run inside this boundary.
            transient = self.catalogue_model is not None and await sync_to_async(
                self.catalogue_model.is_transient_error
            )(error)
            diagnostic = InferenceBackend.failure_diagnostic(error, transient=transient)
            return await _failed_outcome(updates, diagnostic.message)
        if result is None:
            raise RuntimeError("Pydantic AI completed without a result.")

        output = result.output
        pending = isinstance(output, DeferredToolRequests)
        messages = _without_binary_content(result.all_messages())
        if self.bounded:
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
        answer = None
        if isinstance(output, dict):
            answer, output = output, json.dumps(output, indent=2, ensure_ascii=False)
        elif not isinstance(output, str):
            raise TypeError("Pydantic AI session output must be text, an object or a deferred tool request.")
        if self.bounded and not output.strip():
            return TurnOutcome(
                kind="failed",
                usage=usage,
                error="The model returned no answer. Retry or narrow your question.",
            )
        return TurnOutcome(
            kind="completed",
            usage=usage,
            text=output,
            output=answer,
            replay_state=replay_state,
        )


def _matching(schema: dict[str, Any]) -> Any:
    """An output validator that asks the model again, with the reasons, for an object outside ``schema``."""

    def check(output: SessionOutput) -> SessionOutput:
        if isinstance(output, dict):
            try:
                validate(schema, output)
            except ValidationError as error:
                raise ModelRetry("The answer does not match the output schema: " + "; ".join(error.messages)) from None
        return output

    return check


async def _failed_outcome(updates: TrackedToolUpdates, message: str) -> TurnOutcome:
    """Settle open tool work before returning one public runtime failure."""

    await updates.fail_refused()
    return TurnOutcome(kind="failed", error=message)


@dataclasses.dataclass
class _DeploymentCheck(AbstractCapability[None]):
    """Fit a bounded request to its budget, then validate the bound destination before each attempt."""

    session: Any
    runtime_class: str
    deployment: Mapping[str, str] | None
    bounded: bool = False

    def _check(self) -> None:
        with system_context(reason="agents.inference.recheck_deployment"):
            fresh = type(self.session).system_queryset().select_related("agent").filter(pk=self.session.pk).first()
            if (
                fresh is None
                or str(fresh.agent.runtime_class) != self.runtime_class
                or fresh.agent.chat_runtime_blocker() is not None
            ):
                raise PermissionDenied("The inference runtime changed during this turn.")
            if fresh.require_inference_deployment() != self.deployment:
                raise PermissionDenied("The inference deployment changed during this turn.")

    async def before_model_request(
        self,
        ctx: RunContext[None],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        """Keep the newest whole turns that fit the request budget beside the instructions.

        Pydantic AI settles the instruction prefix against the history this hook returns,
        so a dropped baseline or date change opens a window from the current instructions.
        The trim shapes this request only, never the stored history.
        """

        if not self.bounded:
            return request_context
        instructions = InstructionPart.join(request_context.model_request_parameters.instruction_parts or []) or ""
        budget = MAX_RESTRICTED_REQUEST_BYTES - len(instructions.encode())
        messages = request_context.messages
        if _replay_bytes(messages) <= budget:
            return request_context
        bounded = _bounded_history(messages, budget=budget)
        if not bounded:
            raise _RestrictedRequestTooLarge(
                "The current turn exceeds the model request budget. Try a narrower question."
            )
        return dataclasses.replace(request_context, messages=bounded)

    async def prepare_model_request(
        self,
        ctx: RunContext[None],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        await sync_to_async(self._check, thread_sensitive=True)()
        return request_context


class _RunOptions(TypedDict):
    message_history: list[ModelMessage]
    deferred_tool_results: DeferredToolResults | None
    usage_limits: UsageLimits


async def _run_buffered(
    agent: Agent[Any, SessionOutput],
    prompt: str | list[str] | None,
    project: ToolEvents,
    publish: Callable[[dict[str, Any]], Awaitable[None]],
    options: _RunOptions,
    record_usage: Callable[[RunUsage], None],
) -> AgentRunResult[SessionOutput] | None:
    """Drive native inference and publish function tool progress as it occurs."""

    async with agent.iter(prompt, **options) as run:
        async for node in run:
            if Agent.is_end_node(node):
                assert run.result is not None
                record_usage(run.result.usage)
            elif Agent.is_call_tools_node(node):
                async with node.stream(run.ctx) as events:
                    async for event in events:
                        for update in project(event):
                            await publish(update)
    return run.result


class _RestrictedRequestTooLarge(UsageLimitExceeded):
    """The current turn alone exceeds the request budget."""


def _replay_bytes(messages: Sequence[ModelMessage]) -> int:
    """Measure history as a request replays it, without the instructions each request recorded.

    Pydantic AI sends a run's own instructions; it reads a stored request's only to
    continue a provider-suspended response, which this runner never stores: a run that
    does not settle saves no replay state.
    """

    return len(
        ModelMessagesTypeAdapter.dump_json(
            [
                dataclasses.replace(message, instructions=None) if isinstance(message, ModelRequest) else message
                for message in messages
            ]
        )
    )


def _bounded_history(
    messages: Sequence[ModelMessage],
    *,
    budget: int,
    compact_latest: bool = False,
) -> list[ModelMessage]:
    """Keep the newest whole turns within the byte budget, measured by :func:`_replay_bytes`."""

    if _replay_bytes(messages) <= budget:
        return list(messages)
    starts = [
        index
        for index, message in enumerate(messages)
        if isinstance(message, ModelRequest)
        and any(isinstance(part, UserPromptPart) for part in message.parts)
        and not any(isinstance(part, ToolReturnPart) for part in message.parts)
    ]
    suffix: list[ModelMessage] = []
    for start in reversed(starts):
        candidate = list(messages[start:])
        if _replay_bytes(candidate) > budget:
            if not suffix and compact_latest:
                return _compact_completed_turn(candidate, budget)
            break
        suffix = candidate
    return suffix


def _compact_completed_turn(messages: list[ModelMessage], budget: int) -> list[ModelMessage]:
    """Omit ordinary tool contents while preserving typed tool results and paired IDs."""

    compact = [
        dataclasses.replace(
            message,
            parts=[
                dataclasses.replace(cast(ToolReturnPart[Any], part), content=_TOOL_RESULT_OMITTED, metadata=None)
                if type(part) is ToolReturnPart
                else part
                for part in message.parts
            ],
        )
        if isinstance(message, ModelRequest)
        else message
        for message in messages
    ]
    if _replay_bytes(compact) <= budget:
        return compact

    # If the remaining turn is oversized, keep the dialogue in native message
    # roles and omit tool calls and results together.
    prompt = ModelRequest(parts=[part for part in messages[0].parts if isinstance(part, UserPromptPart)])
    answer = ModelResponse(
        parts=[
            TextPart(_TURN_DETAILS_OMITTED),
            *(part for part in messages[-1].parts if isinstance(part, TextPart)),
        ]
    )
    dialogue: list[ModelMessage] = [prompt, answer]
    if _replay_bytes(dialogue) > budget:
        dialogue[0] = ModelRequest.user_text_prompt(_QUESTION_OMITTED)
    if _replay_bytes(dialogue) > budget:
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


def _usage_limits(*, bounded: bool = False) -> UsageLimits:
    """Bound model requests within one turn independently of context capacity."""

    if bounded:
        return UsageLimits(request_limit=12, tool_calls_limit=16, total_tokens_limit=96_000)
    return UsageLimits(request_limit=50)
