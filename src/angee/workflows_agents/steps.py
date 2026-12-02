"""Queue ACP turns with scoped context, bounded waits and explicit closure."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any

from django.apps import apps
from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints
from rebac import actor_context, generic_target, to_object_ref

from angee.agents.context import record_view_context
from angee.agents.models import ACTIVE_TURN_STATUSES, AgentTurn, SessionStatus, TurnStatus
from angee.agents.protocol import TURN_FAILURE_MESSAGE
from angee.base.models.identity import public_id_of
from angee.jobs.timeouts import task_time_budget
from angee.workflows.steps import Fail, Settlement, Step
from angee.workflows.triggers import TriggerGrantTarget

QUEUEING_ALLOWANCE = timedelta(minutes=2)
MAX_PENDING_REDISPATCHES = 2

ToolName = Annotated[str, StringConstraints(min_length=1)]
"""A tool's name as the agent calls it and its saved calls carry it in ``title``."""


def conversation_timeout() -> timedelta:
    """Leave a queue allowance around the runtime's native worker time budget."""
    return task_time_budget() + QUEUEING_ALLOWANCE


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

    def unmet(self, turn: AgentTurn, *, actor: Any) -> str | None:
        """Name each requirement without a completed call, then every call the turn made."""
        calls = turn.tool_progress(actor=actor)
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


class ConversationInput(BaseModel):
    """The engine binds data; an explicit session continues the same subject."""

    model_config = ConfigDict(extra="forbid")
    session: str | None = Field(
        default=None, min_length=1, json_schema_extra={"relation": {"resource": "agents.AgentSession"}},
    )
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


def render_prompt(template: str, *, context: dict[str, str], data: JsonValue) -> str:
    """Expose only JSON values; format traversal can never reach an ORM object."""
    values = {"subject": {"type": context["type"], "sqid": context["sqid"]}, "input": data}
    try:
        return template.format_map(values)
    except (KeyError, AttributeError, IndexError, ValueError, TypeError) as error:
        raise ValidationError(f"Invalid conversation prompt: {error}") from error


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
                ungrounded = ctx.config.grounding.unmet(turn, actor=ctx.actor)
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
