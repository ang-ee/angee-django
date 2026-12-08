"""Queue ACP turns with scoped context, bounded waits and explicit closure; call an agent once."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Self

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import InterfaceError, OperationalError, close_old_connections
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema
from rebac import actor_context, generic_target, to_object_ref

from angee.agents.backends import InferenceBackend, InferenceDiagnostic
from angee.agents.context import record_view_context
from angee.agents.models import (
    ACTIVE_TURN_STATUSES,
    InferenceModelUnavailable,
    InferenceOutputError,
    SessionStatus,
    TurnStatus,
)
from angee.agents.protocol import TURN_FAILURE_MESSAGE
from angee.base.models.identity import instance_from_public_id, public_id_of
from angee.base.validators import validate
from angee.jobs.timeouts import task_time_budget
from angee.workflows.formatting import render_format_text
from angee.workflows.schemas import embed_schema
from angee.workflows.steps import Done, Fail, RetryPolicy, Settlement, Step, StepMode
from angee.workflows.triggers import TriggerGrantTarget

logger = logging.getLogger(__name__)

QUEUEING_ALLOWANCE = timedelta(minutes=2)
MAX_PENDING_REDISPATCHES = 2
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


InputName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
RESERVED_INPUT_NAMES = frozenset({"data", "session", "label"})


def unique_input_names(names: list[str]) -> list[str]:
    """Refuse repeated names and the input fields the step already owns."""
    if len(set(names)) != len(names):
        raise ValueError("Input names must be unique.")
    if reserved := RESERVED_INPUT_NAMES.intersection(names):
        raise ValueError(f"Input names cannot be {', '.join(sorted(reserved))}.")
    return names


def named_input_schema(base: dict[str, Any], names: list[str]) -> dict[str, Any]:
    """Replace the single ``data`` field with one required field per configured input name."""
    properties = {key: value for key, value in base.get("properties", {}).items() if key != "data"}
    properties.update({name: {"title": name.replace("_", " ").capitalize()} for name in names})
    required = [name for name in base.get("required", []) if name != "data"] + names
    return {**base, "properties": properties, "required": required, "additionalProperties": False}


class AgentPromptConfig(BaseModel):
    """The agent both agent steps ask, the plain format text of the prompt, and its named inputs."""

    model_config = ConfigDict(extra="forbid")
    agent: str = Field(min_length=1, json_schema_extra={"relation": {"resource": "agents.Agent"}})
    prompt_template: str = Field(min_length=1)
    inputs: list[InputName] = Field(default_factory=list)
    """Named inputs, each bound on its own; the template reads them as ``input[name]``. Empty keeps ``data``."""
    output: dict[str, Any] | None = Field(default=None, json_schema_extra={"widget": "jsonSchemaFields"})
    """The object JSON schema of the answer, carried as the step result's ``output``; none asks for text."""

    @field_validator("inputs")
    @classmethod
    def unique_inputs(cls, names: list[str]) -> list[str]:
        """Refuse repeated or reserved input names at publication."""
        return unique_input_names(names)

    @field_validator("output")
    @classmethod
    def object_schema(cls, schema: dict[str, Any] | None) -> dict[str, Any] | None:
        """Require a checked JSON schema of type object that the step's output schema can embed."""
        if schema is None:
            return None
        if schema.get("type") != "object":
            raise ValueError("The output schema must have type object.")
        try:
            embed_schema(schema, {})
        except ValidationError as error:
            raise ValueError("; ".join(error.messages)) from None
        return schema


class StartConversationConfig(AgentPromptConfig):
    """Select an agent and plain format text over subject identity and bound JSON."""

    timeout: timedelta = Field(default_factory=conversation_timeout, gt=timedelta())
    grounding: GroundingPolicy = Field(default_factory=GroundingPolicy)


class PromptInput(BaseModel):
    """JSON the engine binds; the prompt template reads it as ``input``.

    With configured ``inputs``, each named field arrives on its own; publication
    checks them through ``input_schema(config=)``, so only declared names reach here.
    """

    model_config = ConfigDict(extra="allow")
    data: JsonValue = Field(default_factory=dict)

    def prompt_data(self, names: list[str]) -> JsonValue:
        """Return the named inputs as one object, or ``data`` when the step declares none."""
        extra = self.model_extra or {}
        return {name: extra.get(name) for name in names} if names else self.data


class AgentStep[I: PromptInput, O, C: AgentPromptConfig](Step[I, O, C]):
    """What every step that asks a configured agent shares: named inputs, the prompt and the agent's access."""

    @classmethod
    def input_schema(cls, *, config: Any = None) -> dict[str, Any]:
        """Expose configured named inputs as the step's input contract."""
        base = {**super().input_schema(), "additionalProperties": False}
        return named_input_schema(base, config.inputs) if config is not None and config.inputs else base

    @classmethod
    def output_schema(cls, *, config: Any = None, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Add the configured answer schema as ``output``, so publication checks later bindings against it."""
        base = super().output_schema(outcomes=outcomes)
        if config is None or config.output is None:
            return base
        definitions = dict(base.get("$defs", {}))
        properties = {**base.get("properties", {}), "output": embed_schema(config.output, definitions)}
        required = [*base.get("required", []), "output"]
        return {**base, "type": "object", "properties": properties, "required": required,
                "additionalProperties": False, "$defs": definitions}

    @classmethod
    def grant_targets(cls, config: Any) -> tuple[TriggerGrantTarget, ...]:
        """The principal calls the configured agent."""
        model = apps.get_model("agents", "Agent")
        agent = instance_from_public_id(model, config.agent, queryset=model.system_queryset())
        if agent is None:
            raise ValidationError("The configured agent does not exist.")
        return (TriggerGrantTarget(to_object_ref(agent), "commenter", grant_permission='comment'),)

    def prompt(self, ctx: Any) -> str:
        """Render the template over the subject's identity and the bound inputs."""
        data = ctx.input.prompt_data(ctx.config.inputs)
        return render_prompt(ctx.config.prompt_template, context=subject_context(ctx.subject), data=data)

    def callable_agent(self, ctx: Any) -> Any:
        """Load the configured agent the caller may call, and require the publisher may call it too."""
        agent = ctx.load(apps.get_model("agents", "Agent"), ctx.config.agent, permission='comment')
        ctx.run.version.require_publisher_access(self.grant_targets(ctx.config))
        return agent


class ConversationInput(PromptInput):
    """The engine binds data; an explicit session continues the same subject."""

    session: str | None = Field(
        default=None, min_length=1, json_schema_extra={"relation": {"resource": "agents.AgentSession"}},
    )
    label: Annotated[str, StringConstraints(min_length=1, max_length=80)] | SkipJsonSchema[None] = None


class ConversationIdentity(BaseModel):
    """The exact conversation and turn retained by this run."""

    model_config = ConfigDict(extra="forbid")
    session: str = Field(min_length=1)
    turn: str = Field(min_length=1)


class ConversationOutput(ConversationIdentity):
    """The completed turn's final answer, independent of any tool side effect.

    With a configured ``output`` schema, ``output`` is the answer object and ``text`` shows it as JSON;
    the configured step's output schema declares it, so the base schema skips it.
    """

    text: str
    output: SkipJsonSchema[dict[str, Any] | None] = Field(default=None, exclude_if=lambda value: value is None)


class ConversationState(ConversationIdentity):
    """Persist deadline and delivery recovery independently of observation wakes."""

    deadline: datetime
    running_since: datetime | None = None
    redispatches: int = 0
    retry: int = 0


def render_prompt(template: str, *, context: dict[str, str], data: JsonValue) -> str:
    """Expose only JSON values; format traversal can never reach an ORM object.

    A run without a subject has an empty context, and its template sees only ``input``.
    """
    values: dict[str, Any] = {"input": data}
    if context:
        values["subject"] = {"type": context["type"], "sqid": context["sqid"]}
    return render_format_text(template, values=values, label="prompt template")


def subject_context(subject: Any) -> dict[str, str]:
    """Return the subject's identity-only view context, or none for a run without a subject."""
    return {} if subject is None else record_view_context(subject)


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


class StartConversation(AgentStep[ConversationInput, ConversationOutput, StartConversationConfig]):
    """Post atomically, then observe status or recover bounded task-delivery loss."""

    key = "start_conversation"
    label = "Start conversation"
    summary = "Ask an agent in a conversation where it can use its tools, and wait for its answer."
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
        context = subject_context(ctx.subject)
        prompt = self.prompt(ctx)
        agent = self.callable_agent(ctx)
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
            if turn.status not in ACTIVE_TURN_STATUSES:
                # Each call the settled turn made, by tool name and state only, never its arguments or output.
                for tool, status in turn.tool_progress(actor=ctx.actor):
                    ctx.note(f"Called {tool}: {status}.", tone="warning" if status == "failed" else "info",
                             kind="tool_call", data={"tool": tool, "status": status})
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
                session = ctx.load(sessions, ctx.input.session, permission='comment', lock=True)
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
            turn = session.post(
                asked, context=context, actor=ctx.actor, dispatch_expires=deadline, output_schema=ctx.config.output,
            )
            ctx.record(turn, "Agent turn", operation="created")
            retained = ConversationState(
                session=public_id_of(session), turn=public_id_of(turn),
                deadline=deadline, retry=ctx.step_run.retries,
            )
        if turn.status == TurnStatus.COMPLETED:
            if ungrounded:
                return ctx.fail(ungrounded)
            ctx.record(turn, "Agent answer")
            if ctx.config.output is not None:
                # The runtime asked again with the reasons; an answer still outside the schema fails the step.
                if turn.output is None:
                    return ctx.fail("The agent did not answer with the requested object.")
                try:
                    validate(ctx.config.output, turn.output)
                except ValidationError as error:
                    return ctx.fail("The agent's answer does not match the output schema: " + "; ".join(error.messages))
                ctx.note("Agent prepared an answer.")
                return ctx.done(ConversationOutput(
                    session=retained.session, turn=retained.turn, text=turn.text, output=turn.output,
                ))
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
    summary = "Close a conversation this run started, so no one can post in it."

    def run(self, ctx: Any) -> Settlement:
        turn = require_run_turn(ctx, ctx.input)
        turn.session.close(actor=ctx.actor)
        ctx.record(turn.session, "Closed conversation", operation="changed")
        return ctx.done(ctx.input)


class AgentCallConfig(AgentPromptConfig):
    """Select an agent, plain format text, the object schema of its answer and the answer used without one."""

    output: dict[str, Any] = Field(json_schema_extra={"widget": "jsonSchemaFields"})
    fallback: dict[str, Any]

    @model_validator(mode="after")
    def fallback_under_output(self) -> Self:
        """Refuse, at publication, a fallback the output schema does not accept."""
        try:
            validate(self.output, self.fallback)
        except ValidationError as error:
            reasons = "; ".join(error.messages)
            raise ValueError(f"The fallback is not valid under the output schema: {reasons}") from None
        return self


class AgentCall(AgentStep[PromptInput, Any, AgentCallConfig]):
    """Ask one agent's model once for an object valid under the configured schema, or settle the fallback.

    ``done`` carries the model's answer and ``no_answer`` the configured fallback;
    both are successful settlements. Only a caller or publisher without ``call``
    on the agent fails the step. A second attempt follows a lost worker.
    """

    key = "agent_call"
    label = "Call agent"
    summary = "Ask an agent once, without tools, for an answer that matches a schema."
    mode = StepMode.IO
    timeout = agent_call_claim()
    retry = RetryPolicy(max_attempts=2)
    outcomes = {"done": "Answered", "no_answer": "Fallback used"}
    effect_idempotent = True

    def run(self, ctx: Any) -> Done:
        """Check access as ``start_conversation`` does, then ask the agent's model once as the agent."""
        prompt = self.prompt(ctx)
        agent = self.callable_agent(ctx)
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
