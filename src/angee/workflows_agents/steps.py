"""Run one-shot inference, queue bounded ACP turns with scoped context, and call an agent once."""

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Self, cast

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import InterfaceError, OperationalError, close_old_connections
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator, model_validator
from pydantic_ai.messages import ModelRequest, UserPromptPart
from rebac import actor_context, generic_target, to_object_ref

from angee.agents.backends import InferenceBackend, InferenceDiagnostic, TransientInferenceError
from angee.agents.context import record_view_context
from angee.agents.models import (
    ACTIVE_TURN_STATUSES,
    TEXT_INFERENCE_MODEL_USES,
    InferenceFailure,
    InferenceModelUnavailable,
    InferenceModelUse,
    InferenceOutputError,
    SessionStatus,
    TurnStatus,
    check_inference_output_schema,
    classified_inference,
    inference_model_field,
)
from angee.agents.protocol import TURN_FAILURE_MESSAGE
from angee.base.models.identity import public_id_of
from angee.base.validators import validate
from angee.jobs.timeouts import task_time_budget
from angee.workflows.schemas import embed_schema
from angee.workflows.steps import Done, Fail, Retryable, RetryPolicy, Settlement, Step, StepMode
from angee.workflows.triggers import TriggerGrantTarget

logger = logging.getLogger(__name__)

QUEUEING_ALLOWANCE = timedelta(minutes=2)
MAX_PENDING_REDISPATCHES = 2
INFER_REQUEST_TIMEOUT_SECONDS = 240
"""Keep the provider request inside the IO step's five-minute claim."""
AGENT_CALL_CLAIM = timedelta(minutes=10)
"""The longest claim an agent call takes: a local model may first have to load, or finish the requests before it."""
SETTLEMENT_ALLOWANCE = timedelta(minutes=2)
"""Time an agent call leaves of its claim, so a late answer can still renew the claim and settle.

Seconds are not enough: a settlement waits for the run's lock on a busy
database, and an attempt whose claim expires first fails the run instead of
settling the fallback. A claim shorter than twice this leaves half of itself.
"""

ToolName = Annotated[str, StringConstraints(min_length=1)]
"""A tool's name as the agent calls it and its saved calls carry it in ``title``."""

class WorkflowInferenceRole(StrEnum):
    """Deployment-approval role for one-shot workflow inference."""

    INFERENCE = "workflow_inference"

    @property
    def accepted_model_uses(self) -> Collection[InferenceModelUse]:
        """Accept the catalogue's text-capable inference deployments."""
        return TEXT_INFERENCE_MODEL_USES


def conversation_timeout() -> timedelta:
    """Leave a queue allowance around the runtime's native worker time budget."""
    return task_time_budget() + QUEUEING_ALLOWANCE


def agent_call_claim() -> timedelta:
    """Claim up to ten minutes, strictly inside the worker's time budget, which bounds every IO claim."""
    return min(AGENT_CALL_CLAIM, task_time_budget() - timedelta(seconds=1))


class GroundingPolicy(BaseModel):
    """Tools, by name, whose completed calls must ground a turn's non-empty answer.

    Each requirement is met by one completed call to a tool it names among the
    turn's saved calls; a requirement naming no tool asks nothing. A completed
    call proves only that the named function tool returned without raising in
    this turn. An unmet policy is reported with every call the turn made, so a
    tool-name mismatch shows.
    """

    model_config = ConfigDict(extra="forbid")
    search: tuple[ToolName, ...] = ()
    fetch: tuple[ToolName, ...] = ()

    def unmet(self, calls: tuple[tuple[str, str | None], ...]) -> str | None:
        """Name each requirement without a completed call, then every call the turn made."""
        completed = {name for name, status in calls if status == "completed"}
        missing = [
            f"{requirement} needs a completed {' or '.join(names)} call"
            for requirement in type(self).model_fields
            if (names := getattr(self, requirement)) and completed.isdisjoint(names)
        ]
        if not missing:
            return None
        made = ", ".join(f"{name} ({status})" for name, status in calls) or "no tools"
        return f"The agent answer is ungrounded: {'; '.join(missing)}. The turn called {made}."


class StartConversationConfig(BaseModel):
    """Select an agent and plain format text over subject identity and bound JSON."""

    model_config = ConfigDict(extra="forbid")
    agent: str = Field(min_length=1, json_schema_extra={"relation": {"resource": "agents.Agent"}})
    prompt_template: str = Field(min_length=1)
    timeout: timedelta = Field(default_factory=conversation_timeout, gt=timedelta())
    grounding: GroundingPolicy = Field(default_factory=GroundingPolicy)


class PromptInput(BaseModel):
    """JSON the engine binds; the prompt template reads it as ``input``."""

    model_config = ConfigDict(extra="forbid")
    data: JsonValue = Field(default_factory=dict)


class ConversationInput(PromptInput):
    """The engine binds data; an explicit session continues the same subject."""

    session: str | None = Field(
        default=None, min_length=1, json_schema_extra={"relation": {"resource": "agents.AgentSession"}},
    )
    label: JsonValue = None


class InferConfig(BaseModel):
    """One prompt, validated result declaration and optional model selection."""

    model_config = ConfigDict(extra="forbid")
    prompt_template: str = Field(min_length=1)
    output_schema: dict[str, Any]
    model: str | None = inference_model_field(WorkflowInferenceRole.INFERENCE)

    @field_validator("output_schema")
    @classmethod
    def declared_output_schema(cls, schema: dict[str, Any]) -> dict[str, Any]:
        """Validate the authored schema through the framework's declaration owner."""
        try:
            check_inference_output_schema(schema)
        except ValidationError as error:
            raise ValueError("; ".join(error.messages)) from error
        return schema


class InferInput(BaseModel):
    """JSON values made available to a one-shot inference prompt."""

    model_config = ConfigDict(extra="forbid")
    data: JsonValue = Field(default_factory=dict)


class ConversationIdentity(BaseModel):
    """The exact conversation and turn retained by this run."""

    model_config = ConfigDict(extra="forbid")
    session: str = Field(min_length=1)
    turn: str = Field(min_length=1)


class ConversationOutput(ConversationIdentity):
    """The completed turn's final answer, independent of any tool side effect."""

    text: str


class ConversationState(ConversationIdentity):
    """Persist deadline and delivery recovery independently of observation wakes."""

    deadline: datetime
    running_since: datetime | None = None
    redispatches: int = 0
    retry: int = 0


def render_template(template: str, *, values: dict[str, Any]) -> str:
    """Safely format authored text over explicitly supplied scalar or JSON values."""

    try:
        return template.format_map(values)
    except (KeyError, AttributeError, IndexError, ValueError, TypeError) as error:
        raise ValidationError(f"Invalid prompt template: {error}") from error


def render_prompt(template: str, *, context: dict[str, str] | None, data: Any) -> str:
    """Expose only JSON values; format traversal can never reach an ORM object."""

    values = {"input": data}
    if context is not None:
        values["subject"] = {"type": context["type"], "sqid": context["sqid"]}
    return render_template(template, values=values)


@dataclass(frozen=True)
class _CancelTurnAndFail(Fail):
    """Cancel at settlement after the failed DATABASE body has rolled back."""

    session: Any = None
    turn: Any = None
    actor: Any = None

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        with actor_context(self.actor):
            self.session.cancel_turn(self.turn, actor=self.actor)
        return super().transition(rows, step_run, attempt)


class StartConversation(Step[ConversationInput, ConversationOutput, StartConversationConfig]):
    """Post atomically, then observe status or recover bounded task-delivery loss."""

    key = "start_conversation"
    label = "Start conversation"
    outcomes = {"done": "Answer prepared", "no_reply": "No answer"}

    @classmethod
    def row_label(cls, input: Any, *, subject_model: Any) -> str:
        """Use the author's bound non-blank label to distinguish this row."""
        del subject_model
        label = input.get("label") if isinstance(input, dict) else None
        return label if isinstance(label, str) and label.strip() else ""

    def run(self, ctx: Any) -> Settlement:
        sessions = apps.get_model("agents", "AgentSession")
        turns = apps.get_model("agents", "AgentTurn")
        subject = ctx.subject
        if subject is None:
            raise ValidationError("A conversation requires a workflow subject.")
        context = record_view_context(subject)
        prompt = render_prompt(ctx.config.prompt_template, context=context, data=ctx.input.data)
        agent = ctx.load(apps.get_model("agents", "Agent"), ctx.config.agent, permission="call")
        ctx.run.version.require_publisher_access((
            TriggerGrantTarget(to_object_ref(agent), "caller", grant_permission="call"),
        ))
        retained = ConversationState.model_validate(ctx.state) if ctx.state else None
        ungrounded: str | None = None
        if retained is not None:
            # Match the executor's session-before-turn lock order.
            session = ctx.load(sessions, retained.session, lock=True)
            turn = ctx.load(turns, retained.turn, lock=True)
            if turn.session_id != session.pk or not session.matches_context(
                agent=agent, context=context, actor=ctx.actor,
            ):
                raise ValidationError("The retained turn belongs to a different conversation.")
            if turn.status == TurnStatus.COMPLETED and turn.text.strip():
                ungrounded = ctx.config.grounding.unmet(turn.tool_progress(actor=ctx.actor))
            retry = ctx.step_run.retries > retained.retry and (
                turn.status in (TurnStatus.FAILED, TurnStatus.CANCELED) or ungrounded is not None
            )
        else:
            retry = False
            if ctx.input.session is None:
                session = sessions.objects.start(agent, user=ctx.run.run_as, context=context, actor=ctx.actor)
                ctx.record(session, "Conversation", operation="created")
            else:
                session = ctx.load(sessions, ctx.input.session, permission="post", lock=True)
                if not session.matches_context(agent=agent, context=context, actor=ctx.actor):
                    raise ValidationError("The conversation belongs to a different agent or subject.")
                ctx.record(session, "Conversation")
        if retained is None or retry:
            if retry and session.status == SessionStatus.CLOSED:
                session = sessions.objects.start(agent, user=ctx.run.run_as, context=context, actor=ctx.actor)
                ctx.record(session, "Conversation", operation="created")
            deadline = ctx.now + ctx.config.timeout
            # A retried ungrounded answer re-asks with its reason, also on a continued session.
            asked = f"{prompt}\n\n{ungrounded}" if ungrounded else prompt
            turn = session.post(asked, context=context, actor=ctx.actor, dispatch_expires=deadline)
            ctx.record(turn, "Agent turn", operation="created")
            retained = ConversationState(
                session=public_id_of(session), turn=public_id_of(turn),
                deadline=deadline, retry=ctx.step_run.retries,
            )
        if turn.status == TurnStatus.COMPLETED:
            if ungrounded:
                return ctx.fail(ungrounded)
            ctx.record(turn, "Agent answer")
            outcome = "done" if turn.text.strip() else "no_reply"
            ctx.note("Agent prepared an answer." if outcome == "done" else "Agent returned no reply text.")
            return ctx.done(ConversationOutput(
                session=retained.session, turn=retained.turn, text=turn.text,
            ), outcome=outcome)
        if turn.status in (TurnStatus.FAILED, TurnStatus.CANCELED):
            message = TURN_FAILURE_MESSAGE if turn.status == TurnStatus.FAILED else "The agent turn was canceled."
            return ctx.fail(message)
        if turn.status in ACTIVE_TURN_STATUSES and retained.running_since is None:
            retained.running_since = ctx.now
            retained.deadline = ctx.now + ctx.config.timeout
        if ctx.now >= retained.deadline:
            if turn.status == TurnStatus.PENDING and retained.redispatches < MAX_PENDING_REDISPATCHES:
                retained.redispatches += 1
                retained.deadline = ctx.now + ctx.config.timeout
                session.enqueue_execution(expires=retained.deadline, robust=True)
            else:
                return _CancelTurnAndFail(
                    error="The agent turn exceeded its deadline; it was stopped. Retry to start another turn.",
                    session=session, turn=turn, actor=ctx.actor,
                )
        ctx.watch(turn)
        return ctx.wait(until=retained.deadline, state=retained.model_dump(mode="json"))


class Infer(Step[InferInput, Any, InferConfig]):
    """Make one structured text inference request outside a database transaction."""

    key = "infer"
    label = "Infer structured output"
    mode = StepMode.IO
    effect_idempotent = True
    retry = RetryPolicy(max_attempts=3)

    @classmethod
    def output_schema(
        cls, *, config: InferConfig | None = None, outcomes: set[str] | None = None,
    ) -> dict[str, Any]:
        """Expose the authored result shape to downstream workflow bindings."""
        del outcomes
        return {} if config is None else config.output_schema

    def run(self, ctx: Any) -> Settlement:
        """Render bound JSON, select an approved model and return its decoded object."""
        subject = ctx.subject
        context = record_view_context(subject) if subject is not None else None
        prompt = render_prompt(ctx.config.prompt_template, context=context, data=ctx.input.data)
        model = apps.get_model("agents", "InferenceModel").objects.choose(
            ctx.actor, WorkflowInferenceRole.INFERENCE, configured=ctx.config.model,
        )
        if model is None:
            raise ValidationError("No usable inference model is available for workflow inference.")
        ctx.heartbeat()
        ctx.begin_effect()
        try:
            result = classified_inference(
                model,
                [ModelRequest(parts=[UserPromptPart(prompt)])],
                output_schema=ctx.config.output_schema,
                settings={"timeout": INFER_REQUEST_TIMEOUT_SECONDS},
            )
        except TransientInferenceError as error:
            diagnostic = error.safe_diagnostic
            raise Retryable(
                diagnostic.message,
                reader_reason=diagnostic.message,
            ) from error
        except InferenceFailure as error:
            diagnostic = error.diagnostic
            if diagnostic is InferenceDiagnostic.INVALID_RESPONSE:
                raise Retryable(diagnostic.message, reader_reason=diagnostic.message) from error
            raise ValidationError(diagnostic.message) from error
        output = cast(dict[str, Any], result.output)
        try:
            validate(ctx.config.output_schema, output)
        except ValidationError as error:
            diagnostic = InferenceDiagnostic.INVALID_RESPONSE
            raise Retryable(diagnostic.message, reader_reason=diagnostic.message) from error
        ctx.heartbeat()
        return ctx.done(output)


def require_run_turn(ctx: Any, identity: ConversationIdentity) -> Any:
    """Load a completed turn recorded as created by this run, under its read actor."""
    turn = ctx.load(apps.get_model("agents", "AgentTurn"), identity.turn)
    session = ctx.load(apps.get_model("agents", "AgentSession"), identity.session)
    records = apps.get_model("workflows", "StepRecord")
    target = generic_target(turn)
    if turn.session_id != session.pk or not records.objects.with_actor(ctx.actor).filter(
        run=ctx.run, operation="created", **target.lookups(records, "record"),
    ).exists():
        raise ValidationError("The agent turn was not created by this workflow run.")
    if turn.status != TurnStatus.COMPLETED:
        raise ValidationError("The agent turn has not completed successfully.")
    return turn


class CloseConversation(Step[ConversationOutput, ConversationOutput, None]):
    """Close a completed workflow conversation through ``AgentSession.close``."""

    key = "close_conversation"
    label = "Close conversation"

    def run(self, ctx: Any) -> Settlement:
        turn = require_run_turn(ctx, ctx.input)
        turn.session.close(actor=ctx.actor)
        ctx.record(turn.session, "Closed conversation", operation="changed")
        return ctx.done(ctx.input)


class AgentCallConfig(BaseModel):
    """Select an agent, plain format text, the object schema of its answer and the answer used without one."""

    model_config = ConfigDict(extra="forbid")
    agent: str = Field(min_length=1, json_schema_extra={"relation": {"resource": "agents.Agent"}})
    prompt_template: str = Field(min_length=1)
    output: dict[str, Any]
    fallback: dict[str, Any]

    @field_validator("output")
    @classmethod
    def object_schema(cls, schema: dict[str, Any]) -> dict[str, Any]:
        """Require a checked JSON schema of type object that the step's output schema can embed."""
        if schema.get("type") != "object":
            raise ValueError("The output schema must have type object.")
        try:
            embed_schema(schema, {})
        except ValidationError as error:
            raise ValueError("; ".join(error.messages)) from None
        return schema

    @model_validator(mode="after")
    def fallback_under_output(self) -> Self:
        """Refuse, at publication, a fallback the output schema does not accept."""
        try:
            validate(self.output, self.fallback)
        except ValidationError as error:
            reasons = "; ".join(error.messages)
            raise ValueError(f"The fallback is not valid under the output schema: {reasons}") from None
        return self


class AgentCall(Step[PromptInput, Any, AgentCallConfig]):
    """Ask one agent's model once for an object valid under the configured schema, or settle the fallback.

    ``done`` carries the model's answer and ``no_answer`` the configured fallback;
    both are successful settlements. Only a caller or publisher without ``call``
    on the agent fails the step. A second attempt follows a lost worker.
    """

    key = "agent_call"
    label = "Call agent"
    mode = StepMode.IO
    timeout = agent_call_claim()
    retry = RetryPolicy(max_attempts=2)
    outcomes = {"done": "Answered", "no_answer": "Fallback used"}
    effect_idempotent = True

    @classmethod
    def output_schema(cls, *, config: Any = None, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Nest the configured schema under ``output`` so publication checks later bindings against it."""
        if config is None:
            return {}
        definitions: dict[str, Any] = {}
        return {
            "type": "object",
            "properties": {"output": embed_schema(config.output, definitions)},
            "required": ["output"],
            "additionalProperties": False,
            "$defs": definitions,
        }

    def run(self, ctx: Any) -> Done:
        """Check access as ``start_conversation`` does, then ask the agent's model once as the agent."""
        subject = ctx.subject
        if subject is None:
            raise ValidationError("An agent call requires a workflow subject.")
        prompt = render_prompt(ctx.config.prompt_template, context=record_view_context(subject), data=ctx.input.data)
        agent = ctx.load(apps.get_model("agents", "Agent"), ctx.config.agent, permission="call")
        ctx.run.version.require_publisher_access((
            TriggerGrantTarget(to_object_ref(agent), "caller", grant_permission="call"),
        ))
        if blocker := agent.chat_blocker():
            return self.fallback(ctx, blocker)
        ctx.heartbeat()
        ctx.begin_effect()
        reserve = min(SETTLEMENT_ALLOWANCE, self.timeout / 2)
        answer, reason = self.ask(
            agent, prompt, ctx.config.output, (ctx.step_run.deadline_at - timezone.now() - reserve).total_seconds(),
        )
        self.renew(ctx)
        if answer is None:
            return self.fallback(ctx, reason)
        try:
            validate(ctx.config.output, answer)
        except ValidationError:
            return self.fallback(ctx, "The agent's answer does not match the output schema.")
        ctx.note("The agent answered.")
        return ctx.done({"output": answer})

    @staticmethod
    def ask(agent: Any, prompt: str, schema: dict[str, Any], timeout: float) -> tuple[dict[str, Any] | None, str]:
        """Return the model's object, or ``None`` with the public reason when the agent could not answer."""
        failures = agent.model.request_error_types() if agent.model is not None else ()
        try:
            with actor_context(agent.principal_subject()):
                return agent.infer(prompt, output_schema=schema, timeout=timeout).output, ""
        except InferenceOutputError as error:
            limited = error.response.finish_reason == "length"
            return None, (InferenceDiagnostic.OUTPUT_LIMIT if limited else InferenceDiagnostic.INVALID_RESPONSE).message
        except (PermissionDenied, InferenceModelUnavailable) as error:
            return None, str(error)
        except ValueError as error:
            logger.warning("Agent %s refused its inference configuration: %s", agent.pk, error)
            return None, "The agent's inference configuration is invalid."
        except failures as error:
            return None, InferenceBackend.failure_diagnostic(error).message

    @staticmethod
    def renew(ctx: Any) -> None:
        """Renew the claim the request used; on a database failure, settle on what is left of it.

        The renewal is the first statement on a connection the request left idle.
        A lost fence (``Superseded``) still propagates.
        """
        try:
            ctx.heartbeat()
        except (OperationalError, InterfaceError):
            logger.warning("Agent call %s could not renew its claim; settling on the claim left.", ctx.step_run.pk,
                           exc_info=True)
            close_old_connections()

    @staticmethod
    def fallback(ctx: Any, reason: str) -> Done:
        """Settle the configured fallback, noting why the model's answer is not used."""
        ctx.note(f"{reason} The fallback was used.", tone="warning")
        return ctx.done({"output": ctx.config.fallback}, outcome="no_answer")
