"""Queue ACP turns with scoped context, bounded waits and explicit closure; call an agent once."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Self

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator
from pydantic.json_schema import SkipJsonSchema
from rebac import actor_context, generic_target, to_object_ref

from angee.agents.backends import InferenceBackend, InferenceDiagnostic
from angee.agents.context import record_view_context
from angee.agents.models import (
    ACTIVE_TURN_STATUSES,
    TURN_STOP_GRACE,
    AdmissionBinding,
    AdmissionRefusal,
    InferenceModelUnavailable,
    InferenceOutputError,
    InferenceResult,
    SessionStatus,
    TurnStatus,
)
from angee.agents.protocol import TOOL_OUTCOME_UNKNOWN, TURN_EFFECT_UNKNOWN_NOTE, TURN_FAILURE_MESSAGE
from angee.base.models.identity import instance_from_public_id, public_id_of
from angee.base.validators import validate
from angee.jobs.timeouts import task_time_budget
from angee.workflows.formatting import render_format_text
from angee.workflows.schemas import NamedInputsConfig, ObjectSchema, TemplateText, embed_schema
from angee.workflows.steps import Done, Fail, RetryPolicy, Settlement, Step, StepMode
from angee.workflows.triggers import DelegationTarget
from angee.workflows_agents.apps import release_turns

logger = logging.getLogger(__name__)

QUEUEING_ALLOWANCE = timedelta(minutes=2)
STOP_OBSERVATION_MARGIN = timedelta(seconds=30)
TURN_CANCELED_MESSAGE = "The agent turn was canceled."
TURN_NOT_STARTED_MESSAGE = "The agent turn did not start before its deadline, so it was canceled."
CANCEL_REPORTS = {
    AdmissionRefusal.DEADLINE: TURN_NOT_STARTED_MESSAGE,
    AdmissionRefusal.REVOKED: "The workflow run ended before the agent turn started, so it was canceled.",
    AdmissionRefusal.UNVERIFIED: "The agent turn was queued before an upgrade and could not be verified, "
    "so it was canceled. Retry to send it again.",
}
AGENT_CALL_CLAIM = timedelta(minutes=10)
"""The longest claim an agent call takes: a local model may first have to load, or finish the requests before it."""

ToolName = Annotated[str, StringConstraints(min_length=1)]
"""A tool's name as the agent calls it and its saved calls carry it in ``title``."""

_UNNAMED_TOOL = "an unnamed tool"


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

    def unmet(self, calls: tuple[tuple[str | None, str | None], ...]) -> str | None:
        """Name each requirement without a completed call, then every call the turn made."""
        completed = {name for name, status in calls if name and status == "completed"}
        missing = [
            f"{requirement} needs a completed {' or '.join(names)} call"
            for requirement in type(self).model_fields
            if (names := getattr(self, requirement)) and completed.isdisjoint(names)
        ]
        if not missing:
            return None
        made = ", ".join(f"{name or _UNNAMED_TOOL} ({status})" for name, status in calls) or "no tools"
        return f"The agent answer is ungrounded: {'; '.join(missing)}. The turn called {made}."


class AgentPromptConfig(NamedInputsConfig):
    """The agent both agent steps ask, the plain format text of the prompt, and its named inputs.

    With no named inputs the prompt reads the bound ``data``.
    """

    agent: str = Field(min_length=1, json_schema_extra={"relation": {"resource": "agents.Agent"}})
    prompt_template: TemplateText = Field(min_length=1)
    output: ObjectSchema | None = Field(default=None, json_schema_extra={"widget": "jsonSchemaFields"})
    """The object JSON schema of the answer, carried as the step result's ``output``; none asks for text."""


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

    schema_depends_on_config = True

    @classmethod
    def input_schema(cls, *, config: Any = None) -> dict[str, Any]:
        """Expose configured named inputs as the step's input contract."""
        base = super().input_schema()
        return config.input_schema(base) if config is not None else {**base, "additionalProperties": False}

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
    def grant_targets(cls, config: Any) -> tuple[DelegationTarget, ...]:
        """The principal calls the configured agent."""
        model = apps.get_model("agents", "Agent")
        agent = instance_from_public_id(model, config.agent, queryset=model.system_queryset())
        if agent is None:
            raise ValidationError("The configured agent does not exist.")
        return (DelegationTarget(to_object_ref(agent), "commenter", grant_permission='comment'),)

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
    """Persist the admission deadline and observation state."""

    deadline: datetime
    running_since: datetime | None = None
    stopping_since: datetime | None = None
    redispatches: SkipJsonSchema[int] = Field(default=0, exclude=True)  # Read legacy checkpoints only.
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

    turn: Any = None

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        release_turns(stop=[self.turn.pk])
        return super().transition(rows, step_run, attempt)


class StartConversation(AgentStep[ConversationInput, ConversationOutput, StartConversationConfig]):
    """Post with an admission binding, then observe status."""

    key = "start_conversation"
    icon = "comments"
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
        warning = ""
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
                progress = turn.tool_progress(actor=ctx.actor)
                if any(status == TOOL_OUTCOME_UNKNOWN for _, status in progress):
                    # Per-call notes can exhaust the step's note limit.
                    ctx.note(TURN_EFFECT_UNKNOWN_NOTE, tone="warning")
                    warning = f" {TURN_EFFECT_UNKNOWN_NOTE}"
                for tool, status in progress:
                    label = "result unknown" if status == TOOL_OUTCOME_UNKNOWN else status
                    tone = "warning" if status in ("failed", TOOL_OUTCOME_UNKNOWN) else "info"
                    ctx.note(
                        f"Called {tool or _UNNAMED_TOOL}: {label}.",
                        tone=tone,
                        kind="tool_call",
                        data={"tool": tool, "status": status},
                    )
                if turn.status == TurnStatus.COMPLETED and turn.text.strip():
                    ungrounded = ctx.config.grounding.unmet(progress)
            retry = ctx.step_run.retries > retained.retry and (
                turn.status in (TurnStatus.FAILED, TurnStatus.CANCELED, TurnStatus.STOPPING) or ungrounded is not None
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
                asked,
                context=context,
                actor=ctx.actor,
                output_schema=ctx.config.output,
                admission=AdmissionBinding(ctx.run, ctx.run.generation, deadline),
            )
            ctx.record(turn, "Agent turn", operation="created")
            retained = ConversationState(
                session=public_id_of(session), turn=public_id_of(turn),
                deadline=deadline, retry=ctx.step_run.retries,
            )
        if turn.status == TurnStatus.COMPLETED:
            if ungrounded:
                return ctx.fail(ungrounded + warning)
            ctx.record(turn, "Agent answer")
            if ctx.config.output is not None:
                # The runtime asked again with the reasons; an answer still outside the schema fails the step.
                if turn.output is None:
                    return ctx.fail("The agent did not answer with the requested object." + warning)
                try:
                    validate(ctx.config.output, turn.output)
                except ValidationError as error:
                    reason = "The agent's answer does not match the output schema: " + "; ".join(error.messages)
                    return ctx.fail(reason + warning)
                ctx.note("Agent prepared an answer.")
                return ctx.done(ConversationOutput(
                    session=retained.session, turn=retained.turn, text=turn.text, output=turn.output,
                ))
            outcome = "done" if turn.text.strip() else "no_reply"
            ctx.note("Agent prepared an answer." if outcome == "done" else "Agent returned no reply text.")
            return ctx.done(ConversationOutput(
                session=retained.session, turn=retained.turn, text=turn.text,
            ), outcome=outcome)
        if turn.status == TurnStatus.FAILED:
            return ctx.fail(TURN_FAILURE_MESSAGE + warning)
        if turn.status == TurnStatus.CANCELED:
            return ctx.fail(CANCEL_REPORTS.get(turn.admission_refusal, TURN_CANCELED_MESSAGE) + warning)
        if turn.status == TurnStatus.STOPPING:
            if retained.stopping_since is None:
                retained.stopping_since = ctx.now
            until = retained.stopping_since + TURN_STOP_GRACE + STOP_OBSERVATION_MARGIN
            if ctx.now >= until:
                return ctx.fail(TURN_CANCELED_MESSAGE)
            ctx.watch(turn)
            return ctx.wait(until=until, state=retained.model_dump(mode="json"))
        if turn.status in (TurnStatus.RUNNING, TurnStatus.AWAITING_APPROVAL) and retained.running_since is None:
            retained.running_since = ctx.now
            retained.deadline = ctx.now + ctx.config.timeout
        if ctx.now >= retained.deadline:
            return _CancelTurnAndFail(
                error=(
                    TURN_NOT_STARTED_MESSAGE
                    if turn.status == TurnStatus.PENDING
                    else "The agent turn exceeded its deadline, so it was asked to stop. "
                    "It may already have made changes; check them before retrying."
                ),
                turn=turn,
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
    """Retired: a run now closes the conversations it started when it finishes.

    Kept registered and internal so a version published before that, one that routes
    to ``close_conversation``, still runs: it passes its input through and closes
    nothing. ``workflows.W003`` lists the versions that still name it.
    """

    key = "close_conversation"
    label = "Close conversation"
    internal = True

    def run(self, ctx: Any) -> Settlement:
        return ctx.done(ctx.input)


class AgentCallConfig(AgentPromptConfig):
    """Select an agent, plain format text, the object schema of its answer and the answer used without one."""

    output: ObjectSchema = Field(
        json_schema_extra={
            "widget": "jsonSchemaFields",
            "widgetOptions": {"valueField": "fallback", "valueLabel": "If no answer"},
        },
    )
    """Edited with ``fallback`` beside it: one value column per output field."""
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

    ``done`` carries the model's answer and ``no_answer`` the configured fallback.
    Both succeed with ``usage`` beside ``output``. The step fails if the caller or
    publisher lacks ``comment`` on the agent or ``before_request`` fails the step.
    A second attempt follows a lost worker.
    """

    key = "agent_call"
    icon = "agent"
    label = "Call agent"
    summary = "Ask an agent once, without tools, for an answer that matches a schema."
    mode = StepMode.IO
    timeout = agent_call_claim()
    retry = RetryPolicy(max_attempts=2)
    outcomes = {"done": "Answered", "no_answer": "Fallback used"}
    effect_idempotent = True

    @classmethod
    def output_schema(cls, *, config: Any = None, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Require the request's usage beside the configured answer or fallback."""
        schema = super().output_schema(config=config, outcomes=outcomes)
        if config is not None:
            schema["properties"]["usage"] = cls._schema(dict[str, int], "serialization")
            schema["required"].append("usage")
        return schema

    def before_request(self, ctx: Any, agent: Any) -> str | Settlement:
        """Return the prompt to send to ``agent``, or a settlement that ends this attempt without a request.

        Runs as the run actor after the caller's and publisher's ``comment`` checks and the agent's
        availability check, before renewing the claim for the request. The default renders the configured
        template over the subject's identity and bound inputs. An override may read records with
        ``ctx.subject`` or ``ctx.load`` (ordinary read, never ``reference=True``) and put their private text
        only in the prompt, which the step does not store.

        The hook runs once per attempt and runs again after a lost worker. Limit it to reads and staging
        with ``ctx.record`` or ``ctx.note``. Keep it short because its time comes out of the worker's remaining
        IO budget, which caps the request timeout.

        Refuse with ``self.fallback(ctx, reason)`` for ``no_answer`` or ``ctx.fail(reason)`` to fail the step.
        Run readers can see stored reasons, notes and exception messages. Keep private text out of them.
        """
        return self.prompt(ctx)

    def run(self, ctx: Any) -> Settlement:
        """Check access, build the prompt or refuse in ``before_request``, then ask once as the agent."""
        agent = self.callable_agent(ctx)
        if blocker := agent.chat_blocker():
            return self.fallback(ctx, blocker)
        prompt = self.before_request(ctx, agent)
        if isinstance(prompt, Settlement):
            return prompt
        ctx.heartbeat()
        ctx.begin_effect()
        result, reason = self.ask(agent, prompt, ctx.config.output, ctx.io_seconds())
        ctx.renew()
        usage = result.usage if result is not None else {}
        if result is None or result.output is None:
            return self.fallback(ctx, reason, usage=usage)
        try:
            validate(ctx.config.output, result.output)
        except ValidationError:
            return self.fallback(ctx, "The agent's answer does not match the output schema.", usage=usage)
        ctx.note("The agent answered.")
        return ctx.done({"output": result.output, "usage": usage})

    @staticmethod
    def ask(agent: Any, prompt: str, schema: dict[str, Any], timeout: float) -> tuple[InferenceResult | None, str]:
        """Return the model's result, or ``None`` with the public reason when no response was paid for.

        An undecodable paid response keeps its usage and returns a reason with ``output`` unset.
        """
        failures = agent.model.request_error_types() if agent.model is not None else ()
        try:
            with actor_context(agent.principal_subject()):
                return agent.infer(prompt, output_schema=schema, timeout=timeout), ""
        except InferenceOutputError as error:
            limited = error.response.finish_reason == "length"
            diagnostic = InferenceDiagnostic.OUTPUT_LIMIT if limited else InferenceDiagnostic.INVALID_RESPONSE
            return InferenceResult(response=error.response, usage=error.usage), diagnostic.message
        except (PermissionDenied, InferenceModelUnavailable) as error:
            return None, str(error)
        except ValueError as error:
            logger.warning("Agent %s refused its inference configuration: %s", agent.pk, error)
            return None, "The agent's inference configuration is invalid."
        except failures as error:
            return None, InferenceBackend.failure_diagnostic(error).message

    @staticmethod
    def fallback(ctx: Any, reason: str, *, usage: dict[str, int] | None = None) -> Done:
        """Settle the configured fallback with any reported usage and a reader-facing reason."""
        ctx.note(f"{reason} The fallback was used.", tone="warning")
        return ctx.done({"output": ctx.config.fallback, "usage": usage or {}}, outcome="no_answer")
