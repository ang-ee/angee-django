"""Typed workflow steps composed through the framework implementation registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from functools import cache, partial
from types import get_original_bases
from typing import Any, ClassVar, Literal, TypeVar, cast, get_args, get_origin

from django.apps import apps
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db.models import Q
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, PydanticInvalidForJsonSchema
from rebac import system_context

from angee.base.implementations import ImplBase, check_impl_registry, impl_registry, resolve_impl_class
from angee.base.serialization import canonical_json, strip_null_bytes
from angee.base.validators import check_schema, get_type_adapter, validate, validate_value, validator
from angee.decisions.contracts import DecisionRequest
from angee.workflows.scheduling import ExecutionLimits, get_scheduler
from angee.workflows.states import (
    DONE_OUTCOME,
    ERROR_OUTCOME,
    AttemptResult,
    Outcome,
    WaitingKind,
)

STEP_OUTPUT_MAX_BYTES = 2 * 1024 * 1024
"""The largest output one step run keeps, as canonical JSON; a map multiplies it by its items."""

DEFAULT_DATABASE_TIMEOUT = timedelta(seconds=30)
DEFAULT_IO_TIMEOUT = timedelta(minutes=5)

SETTLEMENT_ALLOWANCE = timedelta(minutes=2)
"""How much of an IO claim a long external call leaves for settling its answer, at most half the step's timeout."""


class Retryable(Exception):
    """A transient failure eligible for the step's declared retry policy."""

    def __init__(self, *args: object, reader_reason: str = "") -> None:
        """Opt in with an already reader-safe reason for the retry hold."""
        super().__init__(*args)
        self.reader_reason = reader_reason


class Superseded(Exception):
    """An attempt lost its fence; its settlement and further effects are forbidden."""


class AttemptInterrupted(Exception):
    """A worker stopped at an IO boundary where the attempt can safely yield."""


class StepMode(StrEnum):
    """Transaction boundary for a workflow step body."""

    DATABASE = "DATABASE"
    IO = "IO"


class Workload(StrEnum):
    """Scheduling hint independent of the step's transaction boundary."""

    STANDARD = "standard"
    BULK = "bulk"


@dataclass(frozen=True)
class RetryPolicy:
    """Maximum attempts and exponential delay after a failed attempt."""

    max_attempts: int = 1
    backoff: timedelta = timedelta(seconds=1)

    def __post_init__(self) -> None:
        if self.max_attempts < 1 or self.backoff < timedelta():
            raise ValueError("Retries require positive attempts and nonnegative backoff.")

    def delay_for(self, retries: int) -> timedelta:
        """Return the delay after the given positive failed-attempt count."""
        return self.backoff * 2 ** max(0, retries - 1)


class Settlement(ABC):
    """What a step returns: the attempt's completion or continuation, applied by its transition.

    Step bodies return ``Done``, ``Wait``, ``NextPage``, ``Fail`` or ``Ask``; the
    map and await planners own their private subclasses. Extension of this
    abstract base is framework-internal; addons return the public settlements.
    """

    def check(self, step: type[Step], *, config: Any = None) -> Settlement:
        """Validate the body's values before any row transition."""
        return self

    def admit(self, ctx: Any) -> Settlement:
        """Prepare checked settlement resources inside the body's transaction."""
        return self

    @abstractmethod
    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        """Apply this settlement through the queryset's named transition."""
        raise NotImplementedError

    @property
    def keeps_watches(self) -> bool:
        return False


@dataclass(frozen=True)
class Done(Settlement):
    """A completed step carrying its raw output and named success outcome."""

    output: Any = field(default_factory=dict)
    outcome: str = DONE_OUTCOME

    def check(self, step: type[Step], *, config: Any = None) -> Done:
        outcome = validate_value(Outcome, self.outcome, field="outcome")
        if (outcome == ERROR_OUTCOME and outcome not in step.outcomes_for(config)
                or outcome not in step.available_outcomes(config)):
            raise ValidationError(f"Step {step.key!r} does not offer success outcome {outcome!r}.")
        if outcome in step.empty_outcomes:
            return Done(outcome=outcome)
        parsed = validate_value(step.output_model, {} if self.output is None else self.output, field="output")
        output = strip_null_bytes(get_type_adapter(step.output_model).dump_python(parsed, mode="json", by_alias=True))
        if step.output_model is Any:
            schema = step.output_schema(config=config, outcomes={outcome})
            if schema:
                validate(validator(schema), output)
        if len(canonical_json(output).encode()) > STEP_OUTPUT_MAX_BYTES:
            limit = STEP_OUTPUT_MAX_BYTES // 1024 // 1024
            raise ValidationError(f"The output of step {step.key!r} is over {limit} MiB.")
        return Done(output=output, outcome=outcome)

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        return rows.to_succeeded(output=self.output, outcome=self.outcome)


@dataclass(frozen=True)
class Wait(Settlement):
    """A record or time wait preserving the checkpoint and retry count."""

    until: datetime | None = None
    state: Any = field(default_factory=dict)
    waiting_kind: WaitingKind = cast(WaitingKind, WaitingKind.TIME)

    def __post_init__(self) -> None:
        if self.until is not None and isinstance(self.until, datetime) and timezone.is_naive(self.until):
            raise ValueError("A wait deadline requires an aware datetime.")

    def check(self, step: type[Step], *, config: Any = None) -> Wait:
        until = validate_value(datetime | None, self.until, field="until")
        if until is not None and timezone.is_naive(until):
            raise ValidationError("A wait deadline requires an aware datetime.")
        waiting_kind = validate_value(WaitingKind, self.waiting_kind, field="waiting_kind")
        if waiting_kind not in (WaitingKind.TIME, WaitingKind.RECORD):
            raise ValidationError("A consumer wait must be a time or record wait.")
        return replace(self, until=until, state=step.serialize_state(self.state), waiting_kind=waiting_kind)

    def admit(self, ctx: Any) -> Wait:
        """Let the watch owner choose the wait kind after body validation."""
        kind = apps.get_model("workflows", "StepWatch").objects.wait_kind(ctx.step_run, self.until)
        return replace(self, waiting_kind=kind)

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        return rows.to_waiting(kind=self.waiting_kind, until=self.until, state=self.state)

    @property
    def keeps_watches(self) -> bool:
        return self.waiting_kind == WaitingKind.RECORD


@dataclass(frozen=True)
class NextPage(Settlement):
    """A completed page whose checkpoint continues in a new attempt."""

    state: Any = field(default_factory=dict)

    def check(self, step: type[Step], *, config: Any = None) -> NextPage:
        return replace(self, state=step.serialize_state(self.state))

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        return rows.to_ready(state=self.state, reset_retries=True, next_page=True)


@dataclass(frozen=True)
class Fail(Settlement):
    """An unsuccessful attempt whose body writes must roll back."""

    error: str = ""

    def check(self, step: type[Step], *, config: Any = None) -> Fail:
        return replace(self, error=validate_value(str, self.error, field="error"))

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        return rows.fail_attempt(step_run, attempt, error=self.error)


@dataclass(frozen=True)
class _Interrupted(Fail):
    """Discard staged evidence while retaining the settlement's numbered claim fence."""

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        return rows.interrupt_attempt(step_run)


@dataclass(frozen=True)
class Ask(Settlement):
    """One question whose concerns use the run's reference map when applicable.

    The decision's participants still require ordinary read on its concerns.
    """

    request: DecisionRequest
    decision_id: Any = None
    state: Any = field(default_factory=dict)
    adopt: Any = None
    """An open question another step waits on, which asks what ``request`` asks: this step waits on it too."""

    def check(self, step: type[Step], *, config: Any = None) -> Ask:
        request = DecisionRequest.model_validate(self.request)
        offered = step.available_outcomes(config)
        if any(
            alternative.outcome not in offered for alternative in request.proposal.alternatives
        ):
            raise ValidationError("A proposal names an outcome not declared by the asking step.")
        return replace(self, request=request, state=step.serialize_state(self.state))

    def admit(self, ctx: Any) -> Ask:
        """Admit the question; a step asking again while its own is open keeps or replaces that one.

        It keeps the open question when it asks the same (``Decision.asks_the_same``),
        and otherwise replaces it as the run holding it (``supersede``); ``adopt`` is
        for a step holding no open question. A question the step no longer waits on
        stays its run's ``created`` record.
        """
        manager = apps.get_model("decisions", "Decision").objects
        previous = ctx.step_run.decision
        held = previous is not None and previous.is_open
        if held and previous.asks_the_same(self.request):
            # Unchanged: its people keep it, and it is not asked, or mailed, again.
            return replace(self, decision_id=previous.pk, adopt=None)
        if previous is not None:
            ctx.record(previous, operation="created")
        if held:
            with system_context(reason="workflows.ask.again"):
                decision = manager.supersede(
                    previous, self.request, actor=ctx.actor, reason="Its step asked it again.", held_by=ctx.run,
                )
        else:
            adopted = None
            if self.adopt is not None:
                questions = apps.get_model("decisions", "Decision")
                with system_context(reason="workflows.ask.adopt"):
                    adopted = cast(Any, questions).system_queryset().open().filter(
                        pk=getattr(self.adopt, "pk", self.adopt),
                    ).first()
                if adopted is not None and not adopted.asks_the_same(self.request):
                    adopted = None
            # A question taken over is the one its people already have: it is not asked, or mailed, again.
            decision = adopted if adopted is not None else manager.ask(self.request, actor=ctx.actor, ownerless=True)
        policy = ctx.run.reference_policy
        for record in self.request.records:
            reference = policy is not None and policy.permission(
                type(record), ctx.actor, reference=True, role="evidence",
            ) != "read"
            ctx.record(record, reference=reference)
        return replace(self, decision_id=decision.pk, adopt=None)

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        return rows.to_waiting(kind=WaitingKind.DECISION, state=self.state, decision_id=self.decision_id)



@dataclass(frozen=True)
class AttemptRecord:
    """The runner's classified outcome and diagnostics for one claimed attempt."""

    settlement: Settlement
    result: AttemptResult = cast(AttemptResult, AttemptResult.SUCCEEDED)
    error: str = ""
    diagnostic_error: str | None = None
    stacktrace: str = ""
    retryable: bool = False
    timed_out: bool = False
    retry_reason: str = ""
    notes: tuple[dict[str, Any], ...] = ()
    """The body's notes, written to its attempt whether it succeeded or failed."""

    @classmethod
    def from_settlement(cls, settlement: Settlement) -> AttemptRecord:
        """Record a body's settlement; a ``Fail`` records a failed attempt with its error."""
        if isinstance(settlement, Fail):
            return cls(settlement, result=cast(AttemptResult, AttemptResult.FAILED), error=settlement.error)
        return cls(settlement)

    @classmethod
    def interrupted(cls, *, diagnostic_error: str | None = None, stacktrace: str = "") -> AttemptRecord:
        """Close a stopped attempt without spending a retry."""
        return cls(
            _Interrupted(),
            result=cast(AttemptResult, AttemptResult.INTERRUPTED),
            diagnostic_error=diagnostic_error,
            stacktrace=stacktrace,
        )

    @classmethod
    def failure(
        cls, error: str, *, diagnostic_error: str | None = None, stacktrace: str = "",
        retryable: bool = False, timed_out: bool = False, retry_reason: str = "",
    ) -> AttemptRecord:
        """Record a failure the runner classified, as a timeout when ``timed_out``."""
        return cls(
            Fail(error=error), result=cast(
                AttemptResult, AttemptResult.TIMED_OUT if timed_out else AttemptResult.FAILED,
            ),
            error=error, diagnostic_error=diagnostic_error, stacktrace=stacktrace,
            retryable=retryable, timed_out=timed_out, retry_reason=retry_reason,
        )


class EmptyOutput(BaseModel):
    """The empty object persisted for a step's declared empty-output outcomes."""

    model_config = ConfigDict(extra="forbid")


class Step[I, O, C](ImplBase):
    """A step with explicit execution mode and typed input, output and config.

    ``None`` input/output parameters accept arbitrary JSON. Typed values share
    the base validation owner's cached adapters and ``ImplBase``'s config parsing
    and field-path errors. Step schema projections are cached by their declared type.
    """

    config_form_spec_json_fields = True
    registry_setting = "ANGEE_WORKFLOW_STEP_CLASSES"
    icon = "versions"

    input_model: ClassVar[Any] = None
    output_model: ClassVar[Any] = None
    _model_parameters: ClassVar[tuple[str, ...]] = ("input_model", "output_model", "config_model")
    outcomes: ClassVar[dict[Outcome, str]] = {DONE_OUTCOME: "Done"}
    empty_outcomes: ClassVar[frozenset[str]] = frozenset({ERROR_OUTCOME})
    """Outcomes whose persisted output is the empty object, independent of O."""
    subject: ClassVar[str | None] = None
    mode: ClassVar[StepMode] = StepMode.DATABASE
    workload: ClassVar[Workload] = Workload.STANDARD
    timeout: ClassVar[timedelta] = DEFAULT_DATABASE_TIMEOUT
    """Per-statement DATABASE limit or whole-attempt IO deadline.

    Changing mode without declaring timeout selects that mode's default.
    Subclasses retain custom limits while inheriting the same mode. IO deadlines
    must remain strictly below the selected scheduler's IO budget.
    """
    lock_timeout: ClassVar[timedelta | None] = None
    """How long a DATABASE body waits for a row lock; ``None`` waits as long as a statement may run.

    A body that contends for a lock others hold for long declares a short one
    with a retry policy: the wait then ends as a failure the step may retry,
    instead of a statement that ran into :attr:`timeout`.
    """
    retry: ClassVar[RetryPolicy] = RetryPolicy()
    effect_idempotent: ClassVar[bool] = False
    internal: ClassVar[bool] = False
    schema_depends_on_config: ClassVar[bool] = False
    """Whether a node's config changes this step's input or output contract.

    A step that overrides ``input_schema`` or ``output_schema`` to read its node's
    config declares it, so a map collects each item's configured output and the
    step catalogue says only a configured node knows the exact contract.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if not isinstance(cls.mode, StepMode):
            raise ImproperlyConfigured("A step mode must be DATABASE or IO.")
        if not isinstance(cls.workload, Workload):
            raise ImproperlyConfigured("A step workload must be Workload.STANDARD or Workload.BULK.")
        if "timeout" not in cls.__dict__ and cls.mode != cast(type[Step], super(cls, cls)).mode:
            cls.timeout = DEFAULT_IO_TIMEOUT if cls.mode == StepMode.IO else Step.timeout
        cls.outcomes = validate_value(dict[Outcome, str], cls.outcomes, field="outcomes")
        for base in get_original_bases(cls):
            origin = get_origin(base)
            if (
                isinstance(origin, type)
                and issubclass(origin, Step)
                and not any(isinstance(arg, TypeVar) for arg in get_args(base))
            ):
                for name, model in zip(cls._model_parameters, get_args(base), strict=False):
                    if name in Step._model_parameters or name not in cls.__dict__:
                        setattr(cls, name, None if model is type(None) else model)
                if cls.config_model is not None and not issubclass(cls.config_model, BaseModel):
                    raise TypeError("A step config must be a Pydantic model or None.")

    @classmethod
    def validate_execution_timeout(cls, limits: ExecutionLimits | None = None) -> None:
        """Require an IO declaration to fit the invocation or deployment budget."""
        if cls.mode == StepMode.IO:
            if limits is None:
                limits = get_scheduler().execution_limits()
            if cls.timeout >= limits.io_budget:
                raise ImproperlyConfigured("An IO timeout must be shorter than the scheduler's IO budget.")

    @classmethod
    @cache
    def _schema(cls, model: Any, mode: Literal["validation", "serialization"]) -> dict[str, Any]:
        try:
            schema = get_type_adapter(model).json_schema(mode=mode)
        except (KeyError, PydanticInvalidForJsonSchema) as error:
            raise ValidationError(f"Cannot generate step schema: {error}") from error
        check_schema(schema)
        return schema

    @classmethod
    def input_schema(cls, *, config: Any = None) -> dict[str, Any]:
        """Return the input model's cached validation schema.

        A step whose accepted input depends on its node's config, such as a tool
        call taking that tool's arguments, overrides this as ``output_schema`` does
        and declares :attr:`schema_depends_on_config`.
        """
        return cls._schema(cls.input_model, "validation")

    @classmethod
    def output_schema(cls, *, config: Any = None, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Return the output model's cached persisted-value schema."""
        return cls._schema(cls.output_model, "serialization")

    @classmethod
    def unconfigured_schema(cls, name: str) -> dict[str, Any] | None:
        """Return a contract known without a node's config, or None when only a configured node knows it.

        Overrides answer an unconfigured call with ``{}`` (unknown) or their static base contract.
        """
        return getattr(cls, name)() or None

    @classmethod
    def subject_for(cls, config: Any) -> str | None:
        """Return the subject model this node requires; a config that names its own record may need none."""
        return cls.subject

    @classmethod
    def grant_targets(cls, config: Any) -> tuple[Any, ...]:
        """The records this node's config names that the workflow principal acts on.

        Returns ``DelegationTarget`` values. Publication refuses the node while its
        publisher cannot delegate one; the body rechecks them on every run, since the
        publisher's access can change after publication.
        """
        del config
        return ()

    @classmethod
    def effect_idempotent_for(cls, config: Any) -> bool:
        """Whether this node's effect may run twice without harm, for its parsed config.

        The default is the class's ``effect_idempotent``. A step whose effect depends on
        its config, such as an HTTP request's method, overrides this.
        """
        del config
        return cls.effect_idempotent

    @classmethod
    def outcomes_for(cls, config: Any) -> dict[Outcome, str]:
        """Return this step's outcomes for its parsed config."""
        return cls.outcomes

    @classmethod
    def row_label(cls, input: Any, *, subject_model: Any) -> str:
        """Name one row of this step for a reader, from its stored input; ``""`` keeps the node's label.

        A map's items share one node, so the node's label cannot tell them apart.
        A step that runs once per item names each here, in the words of the record
        the run is about: a checklist item by its own label, say. ``input`` is the
        row's stored input, unparsed and possibly empty, and ``subject_model`` the
        model of the run's subject or ``None``. It reads no database row, since it
        is called for every row a list shows.
        """
        return ""

    @classmethod
    def required_outcomes(cls, config: Any) -> set[Outcome]:
        """Outcomes the graph must route instead of silently ending the branch."""
        return set()

    @classmethod
    def available_outcomes(cls, config: Any, *, validate: bool = False) -> dict[Outcome, str]:
        """Compose failure routing, validating every hook result at publication."""
        outcomes = cls.outcomes_for(config)
        if validate:
            outcomes = validate_value(dict[Outcome, str], outcomes, field="outcomes")
        return cls._with_error_outcome(outcomes)

    @staticmethod
    def _with_error_outcome(outcomes: dict[Outcome, str]) -> dict[Outcome, str]:
        return {**outcomes, ERROR_OUTCOME: "Error"}

    @classmethod
    def parse_input(cls, value: Any) -> Any:
        """Parse admitted input using the inherited validation-error owner."""
        return validate_value(cls.input_model, value, field="input")

    @classmethod
    def normalize_input(cls, value: Any) -> Any:
        """Return JSON input after applying its model's defaults and validation."""
        return get_type_adapter(cls.input_model).dump_python(cls.parse_input(value), mode="json", by_alias=True)

    @staticmethod
    def done(output: Any = None, *, outcome: str = DONE_OUTCOME) -> Done:
        """Construct a completion without validating or serializing the body's values."""
        return Done(output=output, outcome=outcome)

    @classmethod
    def serialize_state(cls, state: Any) -> Any:
        """Serialize a continuation checkpoint once at the body boundary."""
        return strip_null_bytes(get_type_adapter(Any).dump_python({} if state is None else state, mode="json"))

    @classmethod
    def check(cls, settlement: Settlement, *, config: Any = None) -> Settlement:
        """Validate and serialize a body's settlement once, at the body boundary.

        Helpers construct plain values. The runner calls this inside the body's
        exception handler, and DATABASE mode's savepoint, so invalid returns fail
        the attempt and roll back DATABASE writes. IO writes are already committed.
        Pydantic receives the original values exactly once,
        preserving its validation aliases, validators and serialization behavior.
        """
        if not isinstance(settlement, Settlement):
            raise ValidationError("A step must return a settlement.")
        return settlement.check(cls, config=config)

    def run(self, ctx: Any) -> Settlement:
        """Execute under the context actor with the class's declared transaction boundary."""
        raise NotImplementedError


def resolve_step(key: str, *, validate_deployment: bool = True) -> type[Step[Any, Any, Any]]:
    """Resolve one trusted registry key without maintaining a second registry."""
    step = resolve_impl_class(Step, key)
    if step.subject is not None:
        try:
            step.subject = apps.get_model(step.subject)._meta.label
        except (LookupError, ValueError) as error:
            raise ImproperlyConfigured(f"Unknown step subject model {step.subject!r}.") from error
    if not timedelta(milliseconds=1) <= step.timeout <= timedelta(seconds=900):
        raise ImproperlyConfigured("A step timeout must be at least 1 millisecond and at most 900 seconds.")
    if validate_deployment:
        step.validate_execution_timeout()
    return step


check_step_registry = partial(check_impl_registry, Step)


def check_live_version_steps(app_configs: Any = None, databases: Any = None, **kwargs: Any) -> list[Any]:
    """Warn about a published version, or one an unfinished run follows, that names a step no addon registers.

    A step key retired from the registry breaks every such version: its runs fail and
    it cannot be started. Keep the key registered (``internal``) until this lists nothing,
    or unpublish a workflow no addon declares any more (``manage.py unpublish_workflow``),
    which the hint offers only for the published version; a version with open runs
    stays listed until they finish.
    """
    from angee.base.checks import stored_rows_current

    if not databases or "default" not in databases:
        return []
    read = (apps.get_model("workflows", name) for name in ("Workflow", "WorkflowVersion", "WorkflowRun"))
    if not stored_rows_current("default", *read):
        return []
    registered = set(impl_registry(Step.registry_setting))
    versions = apps.get_model("workflows", "WorkflowVersion")._base_manager
    published = apps.get_model("workflows", "Workflow")._base_manager.exclude(published=None).values("published_id")
    live = versions.filter(Q(pk__in=published) | Q(runs__finished_at=None, runs__stopped_at=None)).distinct()
    messages = []
    for version in live.select_related("workflow").order_by("pk"):
        nodes = (version.document or {}).get("nodes", {})
        steps = {node.get("step") for node in nodes.values()} | {
            (node.get("body") or {}).get("step") for node in nodes.values() if isinstance(node.get("body"), dict)
        }
        missing = sorted(step for step in steps - registered if isinstance(step, str))
        if missing:
            messages.append(checks.Warning(
                f"{version.workflow.key} version {version.number} names unregistered steps: {', '.join(missing)}.",
                hint=(
                    "Keep each step key registered as an internal step until no live version names it"
                    + (
                        ", or retire a workflow no addon declares with "
                        f"`manage.py unpublish_workflow {version.workflow.key}`."
                        if version.pk == version.workflow.published_id
                        else "; this version's open runs still need them."
                    )
                ),
                obj=version, id="workflows.W003",
            ))
    return messages
