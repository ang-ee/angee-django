"""Source models for the agent catalogue and persisted conversations.

An :class:`Agent` is a definition the operator later renders into a workspace and
service. It draws on three catalogues this addon also owns: :class:`Skill` rows
discovered from an ``integrate_vcs.Source``, :class:`MCPServer`/:class:`MCPTool` rows,
and an :class:`InferenceProvider` integration child with its
:class:`InferenceModel` rows. Templates are agents with
``is_template`` set. The operator owns rendered workspaces and services; this
addon owns definitions and in-process conversations.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import reduce
from itertools import groupby, islice
from operator import or_
from threading import Event
from time import monotonic
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Literal,
    NotRequired,
    Protocol,
    Self,
    TypedDict,
    cast,
    overload,
)
from uuid import UUID, uuid4

import yaml
from acp.schema import ToolCall, ToolCallUpdate
from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import (
    DatabaseError,
    DataError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    connection,
    models,
    transaction,
)
from django.db.models.functions import Least, Now, TruncSecond
from django.db.models.lookups import GreaterThan, LessThanOrEqual
from django.utils import timezone
from django.utils.timezone import is_aware
from django_compose.models import Composable
from fastmcp.tools import Tool
from pydantic import AfterValidator, Field, ValidationInfo
from pydantic import ValidationError as PydanticValidationError
from pydantic.fields import FieldInfo
from pydantic_ai.embeddings import EmbedInputType
from pydantic_ai.exceptions import UnexpectedModelBehavior, UserError
from pydantic_ai.messages import (
    BinaryContent,
    InstructionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.output import OutputObjectDefinition
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage, RunUsage
from pydantic_core import PydanticCustomError
from rebac import SubjectRef, actor_context, current_actor, generic_target, system_context, to_subject_ref
from rebac.mixins import RebacModelBase

from angee.agents.backends import InferenceBackend, TransientInferenceError
from angee.agents.constants import BUILTIN_MCP_ANGEE as BUILTIN_MCP_ANGEE
from angee.agents.constants import HOME_AGENT_XREF, RUN_SESSION_TASK, InferenceDeploymentApproval
from angee.agents.context import admitted_view_context, render_current_date
from angee.agents.grants import session_tool_catalogue, sync_resource_reader_grants
from angee.agents.protocol import (
    PUBLIC_SOURCES_META,
    TOOL_NOT_APPLIED,
    TOOL_OUTCOME_META,
    TOOL_OUTCOME_UNKNOWN,
    TOOL_RESULT_UNKNOWN,
    TURN_ACCESS_LOST_MESSAGE,
    TURN_EFFECT_UNKNOWN_NOTE,
    TURN_FAILURE_MESSAGE,
    TURN_PROGRESS_UNSAVED_MESSAGE,
    TURN_REVOKED_MESSAGE,
    TURN_RUNTIME_FAILURE_MESSAGE,
    message_id,
    minimal_tool_update,
    turn_recovery_message,
)
from angee.agents.reader_role import sync_resource_reader_role
from angee.agents.recorders import RecorderBackend
from angee.agents.recordings import RecordedSession, RecordedTurn, TurnKind, recorded_text
from angee.agents.resources import AgentResource
from angee.agents.runners import TurnOutcome, TurnStopped
from angee.agents.runtimes import AgentRuntime, operator_secret_ref
from angee.base.deadlines import bounded_effects, effect_deadline
from angee.base.expressions import ComparableInstant
from angee.base.fields.implementation import ImplClassField
from angee.base.fields.state import StateField
from angee.base.fields.text import DiagnosticTextField
from angee.base.locks import LockKey, record_lock_key
from angee.base.managers import AngeeUnscopedManager
from angee.base.models.audit import AuditMixin, retained_set_null
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import instance_from_public_id, instances_from_public_ids, public_id_for
from angee.base.models.implementations import ImplDefaultsMixin
from angee.base.models.locks import ImmutableFieldsMixin
from angee.base.models.merge_references import MergePolicy
from angee.base.models.ownership import OwnerMixin
from angee.base.models.roles import role_anchor
from angee.base.models.rules import lock_binding_targets, system_write_reason
from angee.base.models.timestamps import auto_now_stamps
from angee.base.models.transitions import StateTransitions, save_state, transition
from angee.base.permissions import actor_user_id, instance_actor, reader_queryset, require_rebac_queryset
from angee.base.querysets import AngeeUnscopedQuerySet, ClosedUpdateQuerySet
from angee.base.refs import RecordRef
from angee.base.serialization import json_equal, jsonb_text_size, storable_json
from angee.base.signals import publish_change
from angee.base.transactions import (
    DEADLOCK_DETECTED,
    StatementDeadlineExceeded,
    atomic_with_lock_timeout,
    database_timeout,
    is_connection_lost,
    is_lock_timeout,
    sqlstate,
    statement_deadline,
)
from angee.base.validators import get_type_adapter
from angee.iam.identity import user_label
from angee.iam.models import ServiceUserMixin
from angee.iam.permissions import is_authenticated
from angee.integrate.credentials import CredentialKind
from angee.integrate.errors import IntegrationError
from angee.integrate.models import Bridge, IntegrationCreateMode, IntegrationLifecycle, IntegrationManager
from angee.integrate.streams import SemanticError
from angee.integrate.sync import SyncDispatch
from angee.integrate_vcs.registry import VcsOutput, VcsOutputManager
from angee.jobs import drain
from angee.jobs.enqueue import enqueue_task
from angee.jobs.timeouts import RECOVERY_LOCK_TIMEOUT, task_claim_lease
from angee.mcp.protocol import SOURCE_LABEL_MAX_CHARS
from angee.mcp.server import mcp_server
from angee.operator.daemon import OperatorInstanceKind, WorkspaceStatus
from angee.provenance.context import changeset, changeset_model, require_changeset
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.provenance.contrib.angee.managers import AngeeHistoryManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet
from angee.provenance.evidence import EvidenceReference, readable_evidence
from angee.resources.mixins import ResourceLoadMixin
from angee.resources.widgets import resolve_ledger_xref

if TYPE_CHECKING:
    from typesafe_sdk import Content, Question, SystemOneResponse

    from angee.integrate.models import Credential


class InferenceModelUse(models.TextChoices):
    """What an inference model is used for (mirrors the LLM catalogue's model use)."""

    CHAT = "chat", "Chat"
    COMPLETION = "completion", "Completion"
    EMBEDDING = "embedding", "Embedding"
    MULTIMODAL = "multimodal", "Multimodal"
    GENERATION = "generation", "Generation"
    IMAGE = "image", "Image"
    DECISION = "decision", "Decision"


TEXT_INFERENCE_MODEL_USES = frozenset((InferenceModelUse.CHAT, InferenceModelUse.MULTIMODAL))
"""Catalogue uses accepted for text inference requests."""

IMAGE_INFERENCE_MODEL_USES = frozenset((InferenceModelUse.MULTIMODAL, InferenceModelUse.IMAGE))
"""Catalogue uses accepted for inference requests containing images."""


class InferenceModelStatus(models.TextChoices):
    """Lifecycle of a model in a provider's catalogue."""

    AVAILABLE = "available", "Available"
    PREVIEW = "preview", "Preview"
    DEPRECATED = "deprecated", "Deprecated"
    RETIRED = "retired", "Retired"


UNCALLABLE_INFERENCE_MODEL_STATUSES = frozenset((InferenceModelStatus.DEPRECATED, InferenceModelStatus.RETIRED))
"""Catalogue lifecycles no inference request may select."""


class InferenceModelUnavailable(ValueError):
    """A selected catalogue model cannot serve the requested inference role."""


_UNREADABLE_MODEL = "You cannot read the selected inference model."
_MISSING_MODEL = "The selected inference model no longer exists."


class InferenceRole(Protocol):
    """An approval role that carries the catalogue uses able to serve it.

    A ``StrEnum`` member with this property satisfies it, as ``ExtractionRole``
    (``angee.extraction.enums``) does: ``str(role)`` is the name approval policy
    keys by, and ``accepted_model_uses`` the uses a model of that role must have.
    """

    @property
    def accepted_model_uses(self) -> Collection[InferenceModelUse]:
        """The catalogue uses that may serve this role."""


def inference_model_field(role: InferenceRole) -> Any:
    """Declare a step's optional choice of catalogue model for ``role``, as its config or run input.

    ``mapping_model: str | None = inference_model_field(Role.MAPPING)`` holds an
    ``InferenceModel`` public id. Its JSON Schema relation renders as a picker of
    the callable models of the role's uses; empty leaves
    :meth:`InferenceModelManager.choose` to the catalogue default. Validated with
    ``{"actor": actor}`` as Pydantic context, as a workflow draft is when saved or
    published, a given id is admitted through ``choose`` for that actor. Validated
    without one, as a run parses its config, the id stays unchecked here: ``choose``
    refuses it where it is used.
    """

    def admit(value: str | None, info: ValidationInfo) -> str | None:
        actor = (info.context or {}).get("actor")
        if value and actor is not None:
            try:
                apps.get_model("agents", "InferenceModel").objects.choose(actor, role, configured=value)
            except (PermissionDenied, InferenceModelUnavailable) as error:
                raise PydanticCustomError("inference_model", str(error)) from None
        return value

    return FieldInfo.from_annotated_attribute(cast(Any, Annotated[str | None, AfterValidator(admit)]), Field(
        default=None, json_schema_extra={"relation": {
            "resource": "agents.InferenceModel",
            "filters": [
                {"operator": "in", "field": "model_use",
                 "value": [str(use) for use in sorted(role.accepted_model_uses)]},
                {"operator": "nin", "field": "status",
                 "value": [str(status) for status in sorted(UNCALLABLE_INFERENCE_MODEL_STATUSES)]},
            ],
        }},
    ))


class InferenceDeploymentIdentity(TypedDict):
    """Non-secret identity of one callable inference deployment, which the role approval lock matches."""

    model: str
    provider: str
    backend: str
    native_model: str
    endpoint: str
    embedding_task_prefixes: NotRequired[dict[EmbedInputType, str]]


class MCPPlacement(models.TextChoices):
    """Where an MCP server runs relative to the platform."""

    INTERNAL = "internal", "Internal"
    EXTERNAL = "external", "External"


class MCPTransport(models.TextChoices):
    """How an agent reaches an MCP server."""

    STDIO = "stdio", "stdio"
    HTTP = "http", "HTTP"
    SSE = "sse", "SSE"


INFERENCE_OUTPUT_TOOL = "inference_output"
"""Native output-tool name used when a provider implements JSON output through tools."""

InferenceOutputSchema = Mapping[str, Any] | Sequence[ToolDefinition]
"""One JSON output schema or native function-tool declarations for a direct request."""


@dataclass(frozen=True, slots=True)
class InferenceResult:
    """One provider response, normalized usage and optional decoded schema object."""

    response: ModelResponse
    usage: dict[str, int]
    output: dict[str, Any] | None = None


class InferenceOutputError(ValueError):
    """A paid provider response whose structured output could not be decoded."""

    def __init__(self, message: str, *, response: ModelResponse, usage: dict[str, int]) -> None:
        """Retain response telemetry and usage for caller-owned accounting."""

        super().__init__(message)
        self.response = response
        self.usage = usage


def inference_request_parameters(
    output_schema: InferenceOutputSchema | None,
    *,
    instructions: Sequence[InstructionPart] = (),
) -> ModelRequestParameters:
    """Build the one native request-parameter envelope used by direct inference.

    A JSON-schema mapping supplies both native output shapes so the model's
    profile can select JSON-schema or output-tool mode. A sequence retains
    pydantic-ai's native :class:`ToolDefinition` values as callable function tools;
    direct inference returns those calls without executing a tool loop.
    ``instructions`` are native instruction parts: a static part stays in the
    cacheable prefix ahead of a ``dynamic`` one. Without them the request's own
    ``instructions`` apply.
    """

    parts = list(instructions) or None
    if output_schema is None:
        return ModelRequestParameters(instruction_parts=parts)
    if isinstance(output_schema, Mapping):
        output = OutputObjectDefinition(
            json_schema=dict(output_schema),
            name=INFERENCE_OUTPUT_TOOL,
            description="A structured result matching the declared JSON schema.",
        )
        return ModelRequestParameters(
            output_mode="auto",
            output_object=output,
            output_tools=[
                ToolDefinition(
                    name=INFERENCE_OUTPUT_TOOL,
                    parameters_json_schema=output.json_schema,
                    description=output.description,
                    kind="output",
                )
            ],
            instruction_parts=parts,
        )
    function_tools = list(output_schema)
    if not all(isinstance(tool, ToolDefinition) for tool in function_tools):
        raise TypeError("Inference function tools must be native pydantic-ai ToolDefinition values.")
    return ModelRequestParameters(function_tools=function_tools, instruction_parts=parts)


def decode_inference_output(response: ModelResponse) -> dict[str, Any]:
    """Decode the declared schema object from a native output tool or JSON text."""

    output_calls = [
        part for part in response.parts if isinstance(part, ToolCallPart) and part.tool_name == INFERENCE_OUTPUT_TOOL
    ]
    if output_calls:
        if len(output_calls) != 1:
            raise ValueError("Structured inference response is missing or ambiguous.")
        try:
            return output_calls[0].args_as_dict(raise_if_invalid=True)
        except AssertionError as error:
            raise ValueError("Structured inference output root must be an object.") from error
    text = response.text
    if text is None:
        raise ValueError("Structured inference response is missing or ambiguous.")
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) < 3 or lines[-1].strip() != "```":
            raise ValueError("Structured inference response has an incomplete code fence.")
        text = "\n".join(lines[1:-1]).strip()
        if text.startswith("json\n"):
            text = text[5:].lstrip()
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("Structured inference output root must be an object.")
    return value


def normalize_inference_usage(usage: RequestUsage | RunUsage) -> dict[str, int]:
    """Project native usage into shared token, request and tool-call counters."""

    values = {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "tokens": usage.total_tokens,
        "requests": usage.requests,
        "tool_calls": usage.tool_calls if isinstance(usage, RunUsage) else 0,
    }
    return {key: int(value) for key, value in values.items() if value}


ToolRole = role_anchor("agents/toolrole", name="ToolRole")
"""Table-less REBAC type anchor for hierarchical tool bundles."""


_READER_POLICY_FIELDS = ("resource_reader", "lifecycle", "runtime_class", "user_id")
"""Persisted Agent columns that decide generated resource-reader membership."""


def _update_field_names(update_fields: Any) -> set[str]:
    """Normalize Django's ``update_fields`` save argument to field names."""

    if isinstance(update_fields, str):
        return {update_fields}
    return {str(field) for field in update_fields}


class AgentLifecycle(models.TextChoices):
    """Where an agent sits in the operator provision pipeline.

    The lifecycle axis: a forward journey the render pipeline drives, distinct from
    the agent's observed run state (:class:`RuntimeStatus`). A provision moves it
    ``DRAFT → PROVISIONING → READY``; a teardown moves it ``→ DEPROVISIONING →
    DEPROVISIONED``. Whether the rendered agent is actually up — and whether the last
    operation failed — is the orthogonal :attr:`Agent.runtime_status`, never folded
    in here.
    """

    DRAFT = "draft", "Draft"
    PROVISIONING = "provisioning", "Provisioning"
    READY = "ready", "Ready"
    DEPROVISIONING = "deprovisioning", "Deprovisioning"
    DEPROVISIONED = "deprovisioned", "Deprovisioned"


class RuntimeStatus(models.TextChoices):
    """The observed run state of a provisioned thing — the colored-dot axis.

    Orthogonal to a provision lifecycle (:class:`AgentLifecycle`): stopped/running/
    error/warning is "is it up right now, and is anything wrong", the grey/green/red/
    amber dot selected by the field's ``status_display="dot"`` metadata. Reused for
    any model that has a run state; the operator daemon reports the same vocabulary
    for its services (see ``docs/frontend/guidelines.md`` for the shared tone mapping).
    """

    STOPPED = "stopped", "Stopped"
    RUNNING = "running", "Running"
    ERROR = "error", "Error"
    WARNING = "warning", "Warning"


class SessionStatus(models.TextChoices):
    """Conversation state projected from the session's active turn."""

    IDLE = "idle", "Idle"
    RUNNING = "running", "Running"
    AWAITING_APPROVAL = "awaiting_approval", "Awaiting approval"
    CLOSED = "closed", "Closed"
    ERROR = "error", "Error"


SESSION_POST_BLOCKERS = MappingProxyType({
    SessionStatus.CLOSED: "This agent session is closed.",
    SessionStatus.AWAITING_APPROVAL: "Stop the pending tool approval before sending another message.",
})


class TurnStatus(models.TextChoices):
    """Execution state of one prompt-to-response turn."""

    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    STOPPING = "stopping", "Stopping"
    AWAITING_APPROVAL = "awaiting_approval", "Awaiting approval"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    CANCELED = "canceled", "Canceled"


ENDED_TURN_STATUSES = (TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.CANCELED)
CLAIMED_TURN_STATUSES = (TurnStatus.RUNNING, TurnStatus.STOPPING)
ACTIVE_TURN_STATUSES = (TurnStatus.RUNNING, TurnStatus.AWAITING_APPROVAL, TurnStatus.STOPPING)
"""Turn states that occupy the session's single execution slot."""
OPEN_TURN_STATUSES = (TurnStatus.PENDING, *ACTIVE_TURN_STATUSES)
ACTIVE_TURN_DELETE_MESSAGE = (
    "An agent turn is still running, stopping or awaiting approval; stop it first and wait for it to end."
)

TURN_ADMISSION_LOCK_TIMEOUT = timedelta(seconds=5)
LEASE_REASON = "agents.turn.lease"
TURN_LEASE = timedelta(seconds=60)
TURN_LEASE_BATCH = 100
TURN_LEASE_IDLE_TIMEOUT = timedelta(seconds=2)
TURN_LEASE_STATEMENT_TIMEOUT = timedelta(seconds=2)
TURN_STOP_POLL_TIMEOUT = timedelta(milliseconds=500)
TURN_STOP_GRACE = timedelta(seconds=60)
TURN_DISPATCH_AGE = timedelta(seconds=60)
TURN_SWEEP_PAGE = 100
TURN_SWEEP_PHASE_SECONDS = 4.0
TURN_SWEEP_STATEMENT_TIMEOUT = timedelta(seconds=2)

PERMANENT_DATA_ERRORS = (DataError, ValueError, TypeError, RecursionError)
"""Payload failures that retrying the same content cannot fix."""

RECORDED_SESSION_MESSAGE = "This conversation was imported, so it cannot be continued here."

logger = logging.getLogger(__name__)
journal_logger = logging.getLogger("angee.agents.journal")


class OpeningCommitUnconfirmed(Exception):
    """The durable opening exited without running its first commit callback."""


class Renewal(StrEnum):
    """Disposition of one exact attempt at the end of a committed renewal."""

    DELETED = "deleted"
    SUPERSEDED = "superseded"
    STOP_REQUESTED = "stop_requested"
    ENDED = "ended"
    EXPIRED = "expired"
    RENEWED = "renewed"
    BUSY = "busy"


class JournalResult(StrEnum):
    """Disposition of a progress batch under the turn lock."""

    RUNNING = "running"
    STOPPED = "stopped"
    """Written during the Stop grace. End this attempt."""
    LOST = "lost"
    DENIED = "denied"
    CONFLICT = "conflict"
    UNSAVED = "unsaved"
    INVALID = "invalid"


class SettleResult(StrEnum):
    """A terminal result, a Stop acknowledgement with usage and progress, or a stale claim."""

    SETTLED = "settled"
    ACKNOWLEDGED = "acknowledged"
    REFUSED = "refused"


ADMISSION_FIELDS = ("admission_content_type_id", "admission_object_id", "admission_generation", "admission_deadline")


class AdmissionRefusal(models.TextChoices):
    """The durable reason a pending turn was denied a start."""

    DEADLINE = "deadline", "Did not start before its deadline"
    REVOKED = "revoked", "Its governor ended or refused it"
    UNVERIFIED = "unverified", "Its admission could not be verified"


@dataclass(frozen=True, slots=True)
class AdmissionBinding:
    """The posting governor, its generation then and the instant the turn must start before."""

    governor: models.Model
    generation: int
    deadline: datetime

    def __post_init__(self) -> None:
        if (
            self.governor.pk is None
            or self.governor._state.adding
            or type(self.generation) is not int
            or self.generation < 0
            or not isinstance(self.deadline, datetime)
            or not is_aware(self.deadline)
        ):
            raise ValueError("An admission binding needs a saved governor, a generation and an aware deadline.")


@dataclass(frozen=True, slots=True)
class TurnClaim:
    """Identity and execution principal of one claimed attempt."""

    turn_id: int
    session_id: int
    attempt: int
    token: UUID = field(repr=False)
    principal: SubjectRef
    journal_start: int
    turn: AgentTurn = field(compare=False, repr=False)
    _expired: Event = field(default_factory=Event, compare=False, repr=False)
    """One-way database expiry shared by the task and every keeper sample of this attempt."""
    observe_deadline: Callable[[datetime, timedelta], timedelta] | None = field(default=None, compare=False, repr=False)
    """Let the execution constrain a deadline before the renewal can commit."""

    def __post_init__(self) -> None:
        if self.attempt < 1 or not isinstance(self.token, UUID):
            raise ValueError("A turn claim needs a positive attempt and a token.")

    @property
    def key(self) -> tuple[int, int]:
        """Process-local registration key. Database ownership additionally requires the token."""
        return self.turn_id, self.attempt

    @property
    def expired(self) -> bool:
        """Whether any observer of this attempt has confirmed database expiry."""
        return self._expired.is_set()

    def observe_liveness(self, *, live: bool) -> bool:
        """Record the result of an exact claimed-row read. Clock corrections cannot undo expiry."""
        if not live:
            self._expired.set()
        return not self.expired

    def identity(self) -> models.Q:
        """Select only this execution, even if a turn id is reused."""
        return models.Q(pk=self.turn_id, attempt=self.attempt, claim_token=self.token)

    def owns(self, turn: AgentTurn) -> bool:
        """Match a locked row by primary key, attempt and token."""

        return (turn.pk, turn.attempt, turn.claim_token) == (self.turn_id, self.attempt, self.token)

    def classify_renewal(
        self,
        row: tuple[int, UUID | None, str, datetime | None, datetime, bool] | None,
        *,
        locked: bool,
    ) -> tuple[Renewal, timedelta | None]:
        """Classify the database observation, including changes that raced a skipped lock."""
        if row is None:
            return Renewal.DELETED, None
        attempt, token, status, deadline, now, live = row
        if (attempt, token) != (self.attempt, self.token):
            return Renewal.SUPERSEDED, None
        if status not in CLAIMED_TURN_STATUSES:
            return Renewal.ENDED, None
        live = self.observe_liveness(live=live)
        if status == TurnStatus.STOPPING:
            return Renewal.STOP_REQUESTED, None
        if not live:
            return Renewal.EXPIRED, None
        assert deadline is not None
        remaining = deadline - now
        if locked and not timedelta() < remaining <= TURN_LEASE:
            raise RuntimeError(f"Impossible remaining turn lease: {remaining}.")
        if self.observe_deadline is not None:
            remaining = self.observe_deadline(deadline, remaining)
        if not locked:
            return Renewal.BUSY, None
        return Renewal.RENEWED, remaining


@dataclass(frozen=True, slots=True)
class JournalBatch:
    """Frozen JSON updates starting at an absolute offset in the turn journal."""

    start: int
    items: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class JournalRecovery:
    """Limits for isolating rejected payloads on a failed turn's settlement retry."""

    until: float
    max_bytes: int


def is_fresh_opening(merged: list[Any], position: int, opening: str) -> bool:
    """Require a canonical opening preceded by this invocation's pending proposal alone."""
    item = merged[position]
    if (
        not isinstance(item, dict)
        or item.keys() != {"sessionUpdate", "toolCallId", "title", "status", "rawInput"}
        or item["sessionUpdate"] != "tool_call_update"
        or item["status"] != "in_progress"
        or item["toolCallId"] != opening
        or not isinstance(item["title"], str)
        or not item["title"]
    ):
        return False
    proposed = False
    for prior in islice(merged, position):
        if not isinstance(prior, dict) or prior.get("toolCallId") != opening:
            continue
        if prior.get("status") in ("in_progress", "completed", "failed"):
            return False
        if prior.get("sessionUpdate") == "tool_call" and prior.get("status") == "pending":
            if prior.get("title") != item["title"]:
                return False
            proposed = True
    return proposed


def _executor_may_write(turn: AgentTurn, claim: TurnClaim) -> bool:
    """Recheck the service principal and probe a copy so the writer keeps its audited authority."""

    try:
        with system_context(reason="agents.turn.executor"):
            principal = turn.session.agent.principal_subject()
    except ValueError:
        return False
    return principal == claim.principal and copy(turn).with_actor(principal).has_access("write")


def _log_settle(claim: TurnClaim, result: SettleResult, *, content: bool, size: int | None = None) -> None:
    """Record committed content separately from refused writes."""

    journal_logger.info(
        "Agent turn settlement",
        extra={
            "turn": claim.turn_id,
            "attempt": claim.attempt,
            "result": result.value,
            "content": content,
            "bytes": size,
        },
    )


def _decide(
    outcome: TurnOutcome | None,
    stopped: TurnStopped | None,
    *,
    authorized: bool,
    journal_failed: bool,
    governed: bool,
) -> tuple[TurnStatus, str]:
    """Decide a running turn's outcome after authorization and journal verification."""

    reason = stopped.reason if stopped else None
    if not authorized or reason == "denied":
        return TurnStatus.FAILED, TURN_ACCESS_LOST_MESSAGE
    if journal_failed or reason in ("conflict", "unsaved", "uncertain"):
        return TurnStatus.FAILED, TURN_PROGRESS_UNSAVED_MESSAGE
    if reason == "revoked":
        return TurnStatus.FAILED, TURN_REVOKED_MESSAGE
    if reason in ("horizon", "shutdown"):
        return TurnStatus.FAILED, turn_recovery_message(governed=governed, shutdown=reason == "shutdown")
    if reason == "stop":
        logger.error("A stopped agent turn is still running at settlement.")
    if reason is not None or outcome is None:
        return TurnStatus.FAILED, TURN_RUNTIME_FAILURE_MESSAGE
    if outcome.kind == "completed":
        return TurnStatus.COMPLETED, ""
    if outcome.kind == "needs_approval":
        return TurnStatus.FAILED, "Tool approvals are not available yet."
    return TurnStatus.FAILED, outcome.error or TURN_RUNTIME_FAILURE_MESSAGE


DEFAULT_SPECIALIST_LIMIT = 25
MAX_SPECIALIST_LIMIT = 50
AGENT_RESULT_TEXT_CHARS = 4_000
AGENT_RESULT_REFERENCE_LIMIT = 10


class AgentResultReference(TypedDict):
    """A labeled record identity whose access can be rechecked on display."""

    model: str
    id: str
    label: str


@dataclass(frozen=True)
class AgentResultPage:
    """Current execution state and bounded public content of the exact turn."""

    status: str
    text: str | None
    text_total_chars: int | None
    next_offset: int | None
    references: list[AgentResultReference]
    next_reference_offset: int | None = None
    notice: str | None = None


class InferenceProvider(ImplDefaultsMixin, Composable, metaclass=RebacModelBase, inherits="integrate.Integration"):
    """An LLM provider account, materialized as an integration child row.

    It draws its API credential from its inherited integration credential and
    resolves its provider-specific :class:`~angee.agents.backends.InferenceBackend`
    from ``backend_class``. Django keeps the catalogue; the backend lists the
    provider's models into :class:`InferenceModel` rows.
    """

    integration_create_mode: ClassVar[IntegrationCreateMode | None] = IntegrationCreateMode.FORM

    backend_class = ImplClassField(
        InferenceBackend,
        default="manual",
        create_only=True,
    )
    """Registry key for the inference backend this provider uses."""
    name = models.CharField(max_length=128, blank=True)
    base_url = models.URLField(blank=True)
    """Base endpoint for OpenAI-compatible providers; blank uses the backend default."""
    config = models.JSONField(default=dict, blank=True)
    """Provider-scoped settings used by inference implementations."""

    class Meta:
        """Django model options for the inference provider child model."""

        abstract = True
        ordering = ("name",)
        rebac_resource_type = "agents/inference_provider"

    def __str__(self) -> str:
        """Return the provider's display label."""

        return self.name or f"provider:{self.public_id}"

    @property
    def backend(self) -> InferenceBackend:
        """Return the backend bound to this provider's credential and endpoint.

        Resolved fresh per access (unlike ``storage.Backend.storage``, which caches):
        the built-in ``manual`` backend holds no client, and a vendor backend reads
        the live credential off this provider each call, so a rotated key takes
        effect at once and the backend owns any client lifetime it needs.
        """

        backend_class = self.get_backend_class_impl()
        return backend_class(self)

    def test_connection(self) -> str:
        """Exercise the selected backend's connection (the Integration test contract)."""

        return self.backend.test_connection()

    def refresh_models(self) -> int:
        """Re-list this provider's models into :class:`InferenceModel` rows."""

        model = apps.get_model("agents", "InferenceModel")
        return int(model.objects.sync_from_provider(self))

    def decide(
        self,
        *,
        model: str,
        state: Content,
        questions: Mapping[str, Question],
        timeout: float | None = None,
        credential: Any | None = None,
    ) -> SystemOneResponse:
        """Dispatch typed questions through the selected decision backend."""

        return self.backend.decide(model, state, questions, timeout=timeout, credential=credential)

    def chat(
        self,
        *,
        model: str,
        messages: Sequence[ModelMessage],
        model_settings: ModelSettings | None = None,
        model_request_parameters: ModelRequestParameters | None = None,
        credential: Any | None = None,
    ) -> ModelResponse:
        """Send one request using Pydantic AI's native message/settings contract."""

        backend = self.backend
        return backend.chat(
            model,
            messages,
            model_settings=model_settings,
            model_request_parameters=model_request_parameters,
            credential=credential,
        )


class InferenceModelManager[ModelT: InferenceModel](AngeeHistoryManager[ModelT]):
    """Manager owning catalogue sync and selection of authorized deployments."""

    def usable(self, actor: Any, role: InferenceRole) -> Iterator[ModelT]:
        """Yield the models ``role`` may run with, catalogue defaults first.

        One actor-scoped read admits read access and the role's uses and callable
        lifecycle; each row then passes the role's approval, validated once per call.
        Iteration stops where the caller stops.
        """

        approvals = self.model.approvals_for(str(role))
        readable = self.callable_catalogue(actor, role.accepted_model_uses).select_related("provider")
        for model in readable.order_by("-is_default", "pk"):
            if model.is_approved(approvals):
                yield model

    def callable_catalogue(self, actor: Any, uses: Collection[InferenceModelUse]) -> Any:
        """Read active catalogue models whose capabilities match the proposed use."""

        return self.with_actor(actor).filter(model_use__in=uses).exclude(
            status__in=UNCALLABLE_INFERENCE_MODEL_STATUSES,
        )

    def choose(
        self,
        actor: Any,
        role: InferenceRole,
        *,
        model: str | None = None,
        configured: str | None = None,
        catalogue_default: bool = True,
    ) -> ModelT | None:
        """Decide the model ``role`` runs with, in one order for every caller.

        An explicit per-run ``model`` wins, then the step's ``configured`` model, both
        public ids. The first given is read as ``actor``, then must hold the role's
        approval and uses, as :meth:`InferenceModel.require_usable` requires; a
        refusal raises and never falls back. With neither, the first :meth:`usable`
        model is the choice, or ``None`` when the catalogue offers none.
        ``catalogue_default=False`` keeps an empty choice empty, for a caller whose
        retained evidence names the model it was given.

        A given id the actor cannot read is refused apart from one that no longer
        exists, on purpose: the person who configured the step must know whether
        to ask for access or pick another model. The difference reaches only the
        actor who named that id: a run's starter or a step's configurer, through
        the run's failure or the draft's ``config_reference`` issue.
        """

        if selected := model or configured:
            chosen = self.with_actor(actor).select_related("provider").from_public_id(selected)
            if chosen is None:
                missing = self.model.system_queryset().from_public_id(selected) is None
                raise InferenceModelUnavailable(_MISSING_MODEL) if missing else PermissionDenied(_UNREADABLE_MODEL)
            chosen.require_approved(str(role))
            chosen.require_capability(role.accepted_model_uses)
            return chosen
        return next(iter(self.usable(actor, role)), None) if catalogue_default else None

    def add_catalogue(self, **values: Any) -> ModelT:
        """Create a manually configured catalogue entry as its provider manager."""

        fields = {self.model._meta.get_field(name).name for name in values}
        if fields - {"provider", *self.model.catalogue_fields}:
            raise ValidationError("Only catalogue configuration may be supplied.")
        row = self.model(**values)
        row.provider.require_access("manage", self.get_queryset().actor())
        row.full_clean()
        with system_context(reason="agents.inference_model.configure"), transaction.atomic():
            row.save()
        return row

    def sync_from_provider(self, provider: Any) -> int:
        """Upsert one row per model the provider advertises (non-destructive).

        Missing handles are left in place, not pruned, so an agent's ``model`` FK is
        never broken by a transient provider response; deprecation is a status edit.
        """

        backend = provider.backend
        specs = list(backend.list_models())
        with system_context(reason="agents.inference_model.sync"), transaction.atomic():
            for spec in specs:
                self.update_or_create(provider_id=provider.pk, name=spec.handle, defaults=spec.upsert_defaults())
        return len(specs)


class InferenceModel(ResourceLoadMixin, AuditMixin, AngeeDataModel, concrete=True):
    """One model in a provider's catalogue, agents bind to by FK.

    ``publisher`` is the model's maker, reusing the ``integrate.Vendor`` catalogue
    (which need not be the serving provider's vendor — an OpenAI-compatible router can
    serve another maker's model).
    """

    system_written = ('create', 'update', 'delete')
    # Who wrote a catalogue row is its audit receipt: an account merge leaves it on the merged account.
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = dict.fromkeys(("created_by", "updated_by"), MergePolicy.KEEP)
    system_write_reasons = (
        "agents.inference_model.sync",
        "agents.inference_model.embedding_dimensions",
        "agents.inference_model.configure",
    )

    catalogue_fields: ClassVar[tuple[str, ...]] = (
        "publisher", "name", "display_name", "description", "model_use", "is_default",
        "status", "context_window", "max_output_tokens", "capabilities", "config",
    )
    """Operator configuration; discovery and measured dimensions have separate writers."""

    catalogue = True
    catalogue_tier = "demo"
    catalogue_tiers = ("install", "demo")

    sqid_prefix = "imd_"
    provider = models.ForeignKey("agents.InferenceProvider", on_delete=models.CASCADE, related_name="models")
    publisher = models.ForeignKey(
        "integrate.Vendor",
        on_delete=retained_set_null,
        null=True,
        blank=True,
        related_name="published_models",
    )
    name = models.CharField(max_length=200)
    """The selectable runtime handle; ``config.provider_model`` carries the native provider id."""
    display_name = models.CharField(max_length=200, blank=True)
    description = models.TextField(blank=True)
    model_use = StateField(choices_enum=InferenceModelUse, default=InferenceModelUse.CHAT)
    is_default = models.BooleanField(default=False)
    status = StateField(choices_enum=InferenceModelStatus, default=InferenceModelStatus.AVAILABLE)
    context_window = models.PositiveIntegerField(default=0)
    max_output_tokens = models.PositiveIntegerField(null=True, blank=True)
    capabilities = models.JSONField(default=dict, blank=True)
    config = models.JSONField(default=dict, blank=True)

    objects = InferenceModelManager()

    class Meta:
        """Django model options for catalogue models."""

        abstract = True
        ordering = ("provider", "name")
        rebac_resource_type = "agents/inference_model"
        constraints = (models.UniqueConstraint(fields=("provider", "name"), name="uniq_agents_inference_model_name"),)

    def __str__(self) -> str:
        """Return the model's display label."""

        return self.display_name or self.name

    def configure(self, **values: Any) -> Self:
        """Persist only supplied catalogue configuration as its manager."""

        fields = {self._meta.get_field(name).name for name in values}
        if fields - set(self.catalogue_fields):
            raise ValidationError("Only catalogue configuration may be changed.")
        self.require_access("manage")
        actor = instance_actor(self)
        with transaction.atomic():
            stored = type(self).system_queryset().lock_if_supported().get(pk=self.pk)
            if actor is not None:
                stored.require_access("manage", actor)
            for name, value in values.items():
                setattr(stored, name, value)
            stored.full_clean()
            with system_context(reason="agents.inference_model.configure"):
                copy(stored).sudo(reason="agents.inference_model.configure").save(update_fields=fields)
        for name in values:
            setattr(self, name, getattr(stored, name))
        return self

    def set_status(self, status: InferenceModelStatus | str) -> None:
        """Retire or restore availability without persisting unrelated instance edits."""

        self.configure(status=InferenceModelStatus(status))

    @property
    def provider_model_name(self) -> str:
        """Return the provider-native model id for runtimes that talk to the provider directly."""

        config = self.config if isinstance(self.config, Mapping) else {}
        provider_model = str(config.get("provider_model") or "").strip()
        return provider_model or self.name

    @property
    def runs_locally(self) -> bool | None:
        """Whether the provider endpoint serves this model itself, as its last refresh reported.

        A backend that knows records ``config.remote_host`` at refresh: the upstream
        host it forwards the model to, or ``""`` when it serves the model itself.
        ``False`` means requests leave for :attr:`remote_host`, as an Ollama cloud
        model's do; ``None`` means unknown, because the backend reports no placement
        or its read failed. Content that must stay on the provider's own host needs
        ``True``; the provider's ``base_url`` says where that host is.
        """

        config = self.config if isinstance(self.config, Mapping) else {}
        host = config.get("remote_host")
        return not host.strip() if isinstance(host, str) else None

    @property
    def remote_host(self) -> str | None:
        """The upstream host this model is forwarded to, or ``None`` unless :attr:`runs_locally` is ``False``."""

        return str(self.config["remote_host"]).strip() if self.runs_locally is False else None

    @property
    def credential(self) -> Any:
        """Return the API credential for this model, via its provider's integration."""

        return self.provider.credential

    def bind(self, *, credential: Any | None = None) -> AbstractAsyncContextManager[Model]:
        """Bind this catalogue model's native adapter and own its client lifetime."""

        provider: Any = self.provider
        backend = provider.backend
        return backend.model(self.provider_model_name, credential=credential)

    @property
    def embedding_dimensions(self) -> int | None:
        """Native vector size reported at discovery or learned from a successful request."""

        value = self.capabilities.get("embedding_dimensions")
        return value if type(value) is int and value > 0 else None

    def max_input_tokens(self) -> int | None:
        """Return the discovery-owned budget without opening a provider binding."""

        return int(self.context_window) if self.context_window else None

    def embed(self, texts: Sequence[str], *, input_type: EmbedInputType, role: str) -> list[list[float]]:
        """Embed a batch after re-checking its use, lifecycle and the role's deployment approval.

        Callers admit actor access through ``require_usable`` when selecting a
        model. Each request re-checks the caller's approval role before binding
        credentials. The provider owns the native protocol and client lifetime;
        this model records dimensions in its existing capabilities after success.
        """

        self.require_capability({InferenceModelUse.EMBEDDING})
        self.require_approved(role)
        if input_type not in {"document", "query"}:
            raise ValueError("Embedding input_type must be 'document' or 'query'.")
        if isinstance(texts, str | bytes) or not all(isinstance(text, str) for text in texts):
            raise TypeError("Embedding texts must be a sequence of strings.")
        if not texts:
            return []
        provider: Any = self.provider
        try:
            result = provider.backend.embed(self.provider_model_name, texts, input_type=input_type)
        except provider.backend.request_error_types() as error:
            if provider.backend.is_transient_error(error):
                raise TransientInferenceError("Embedding transport failed.") from error
            raise
        self.record_usage(result.usage, operation="embed", role=role)
        vectors = [list(vector) for vector in result.embeddings]
        if len(vectors) != len(texts):
            raise UnexpectedModelBehavior("Embedding response must contain one vector per input text.")
        dimensions = len(vectors[0])
        if not dimensions or any(
            len(vector) != dimensions or not all(math.isfinite(value) for value in vector) or not any(vector)
            for vector in vectors
        ):
            raise UnexpectedModelBehavior(
                "Embedding response must contain finite, nonzero vectors of one positive dimension."
            )
        if self.embedding_dimensions is not None and dimensions != self.embedding_dimensions:
            raise UnexpectedModelBehavior("Embedding dimensions differ from the model's recorded capabilities.")
        if self.embedding_dimensions is None:
            self._record_embedding_dimensions(dimensions)
        return vectors

    def _record_embedding_dimensions(self, dimensions: int) -> None:
        """Learn an unknown size under a row lock; refuse changes to an existing vector space."""

        with system_context(reason="agents.inference_model.embedding_dimensions"), transaction.atomic():
            model = type(self).objects.filter(pk=self.pk).lock_if_supported(no_key=True).get()
            if model.embedding_dimensions is not None and model.embedding_dimensions != dimensions:
                raise UnexpectedModelBehavior("Embedding dimensions differ from the model's recorded capabilities.")
            if model.embedding_dimensions is None:
                model.capabilities = {**model.capabilities, "embedding_dimensions": dimensions}
                model.save(update_fields=["capabilities"])
            self.capabilities = model.capabilities

    def record_usage(self, usage: RequestUsage | RunUsage, *, operation: str, role: str = "") -> dict[str, int]:
        """Record normalized provider accounting without changing inference return types.

        Structured usage events contain deployment identity and counters, never
        provider inputs or credentials. Session/turn owners still persist their
        own usage totals from the same normalization contract.
        """

        normalized = normalize_inference_usage(usage)
        logging.getLogger("angee.agents.usage").info(
            "Inference usage", extra={"model_id": self.pk, "operation": operation, "role": role, "usage": normalized},
        )
        return normalized

    def is_transient_error(self, error: BaseException) -> bool:
        """Classify a failure through this model's native provider backend."""

        with system_context(reason="agents.inference_model.error"):
            provider: Any = self.provider
            return bool(provider.backend.is_transient_error(error))

    def request_error_types(self) -> tuple[type[BaseException], ...]:
        """Use the selected backend's native request exception types."""
        with system_context(reason="agents.inference_model.error_types"):
            provider: Any = self.provider
            return provider.backend.request_error_types()

    def deployment_identity(self, *, include_embedding_input: bool = False) -> InferenceDeploymentIdentity:
        """Return the approval binding, optionally including preparation for vector reuse."""

        provider: Any = self.provider
        backend = provider.backend
        identity: InferenceDeploymentIdentity = {
            "model": str(self.sqid),
            "provider": str(provider.sqid),
            "backend": str(provider.backend_class),
            "native_model": backend.native_model_handle(self.provider_model_name),
            "endpoint": backend.endpoint,
        }
        if include_embedding_input and self.model_use == InferenceModelUse.EMBEDDING:
            prefixes = backend.embedding_task_prefixes(self.provider_model_name)
            if prefixes:
                identity["embedding_task_prefixes"] = prefixes
        return identity

    @staticmethod
    def approvals_for(role: str) -> tuple[InferenceDeploymentApproval, ...] | None:
        """Return the role's validated entries of the approval lock, or ``None`` when no lock is set.

        ``ANGEE_INFERENCE_APPROVED_DEPLOYMENTS`` maps roles to
        :class:`~angee.agents.constants.InferenceDeploymentApproval` entries. Once
        set, a role it does not name has no entries, and a malformed policy raises
        ``ValueError``: the lock fails closed. ``check_approved_deployments`` refuses
        the same policy at startup.
        """

        policy = settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS
        if policy is None:
            return None
        if not isinstance(policy, Mapping):
            raise ValueError("The inference deployment approval policy is invalid.")
        try:
            return tuple(get_type_adapter(list[InferenceDeploymentApproval]).validate_python(policy.get(role, [])))
        except PydanticValidationError:
            raise ValueError(f"The inference {role} deployment approval policy is invalid.") from None

    def is_approved(self, approvals: Collection[InferenceDeploymentApproval] | None) -> bool:
        """Whether every key of one entry equals this deployment's identity; no lock approves all.

        An entry naming only ``backend``, ``native_model`` and ``endpoint`` matches
        whichever catalogue rows serve that deployment.
        """

        return approvals is None or self._approved_identity(approvals) is not None

    def _approved_identity(
        self, approvals: Collection[InferenceDeploymentApproval], *, required: bool = False,
    ) -> InferenceDeploymentIdentity | None:
        identity = self.deployment_identity()
        if required and not identity["endpoint"]:
            raise PermissionDenied("Configure an effective model endpoint for deployment approval.")
        return identity if any(entry.items() <= identity.items() for entry in approvals) else None

    def require_approved(self, role: str, *, required: bool = False) -> InferenceDeploymentIdentity | None:
        """Refuse an unapproved deployment and return the matched identity when locked.

        Mandatory approval requires a configured lock and an effective endpoint,
        whether configured directly or supplied by the provider by default.
        """

        approvals = self.approvals_for(role)
        if approvals is None:
            if required:
                raise PermissionDenied(f"Configure an approved {role} model deployment.")
            return None
        identity = self._approved_identity(approvals, required=required)
        if identity is None:
            raise PermissionDenied(f"The configured {role} model deployment is not approved.")
        return identity

    def require_capability(self, uses: Collection[InferenceModelUse]) -> None:
        """Require a callable lifecycle and one of the declared model uses."""

        if self.status in UNCALLABLE_INFERENCE_MODEL_STATUSES:
            raise InferenceModelUnavailable("Select an available inference model.")
        if self.model_use not in uses:
            raise InferenceModelUnavailable(
                f"Inference requires a model with one of these uses: {', '.join(sorted(uses))}."
            )

    def require_usable(
        self,
        actor: Any,
        role: str,
        *,
        uses: Collection[InferenceModelUse],
    ) -> None:
        """Require actor read access, role approval and a declared model capability."""

        if not self.with_actor(actor).has_access("read"):
            raise PermissionDenied(_UNREADABLE_MODEL)
        self.require_approved(role)
        self.require_capability(uses)

    def chat(
        self,
        messages: Sequence[ModelMessage],
        *,
        model_settings: ModelSettings | None = None,
        model_request_parameters: ModelRequestParameters | None = None,
        credential: Any | None = None,
    ) -> ModelResponse:
        """Make one native request using this catalogue model's provider handle."""

        provider: Any = self.provider
        return provider.chat(
            model=self.provider_model_name,
            messages=messages,
            model_settings=model_settings,
            model_request_parameters=model_request_parameters,
            credential=credential,
        )

    def decide(
        self,
        state: Content,
        questions: Mapping[str, Question],
        *,
        actor: Any,
        role: str,
        timeout: float | None = None,
        credential: Any | None = None,
    ) -> SystemOneResponse:
        """Answer typed questions after read, deployment and capability admission.

        Native answers retain their probabilities and token usage. A decision
        score is evidence for its caller, never a human approval or calibrated
        probability of correctness.
        """

        self.require_usable(actor, role, uses={InferenceModelUse.DECISION})
        provider: Any = self.provider
        return provider.decide(
            model=self.provider_model_name, state=state, questions=questions,
            timeout=timeout, credential=credential,
        )

    def infer(
        self,
        messages: Sequence[ModelMessage],
        *,
        output_schema: InferenceOutputSchema | None = None,
        instructions: Sequence[InstructionPart] = (),
        images: Sequence[BinaryContent] = (),
        settings: ModelSettings | None = None,
        credential: Any | None = None,
    ) -> InferenceResult:
        """Make one request and expose native response, usage and structured output.

        Images stay as pydantic-ai :class:`BinaryContent` values. They are appended
        as one user message so provider adapters retain ownership of their wire
        representation. A sequence passed as ``output_schema`` is interpreted as
        native function tools; no tool is executed by this one-shot call.
        ``instructions`` are native instruction parts (:func:`inference_request_parameters`).
        """

        request_messages = list(messages)
        image_parts = list(images)
        if not all(isinstance(image, BinaryContent) for image in image_parts):
            raise TypeError("Inference images must be native pydantic-ai BinaryContent values.")
        if image_parts:
            request_messages.append(ModelRequest(parts=[UserPromptPart(image_parts)]))
        try:
            response = self.chat(
                request_messages,
                model_settings=settings,
                model_request_parameters=inference_request_parameters(output_schema, instructions=instructions),
                credential=credential,
            )
        except self.request_error_types() as error:
            if self.is_transient_error(error):
                diagnostic = InferenceBackend.failure_diagnostic(error, transient=True)
                raise TransientInferenceError(diagnostic.message, diagnostic=diagnostic) from error
            raise
        usage = self.record_usage(response.usage, operation="infer")
        try:
            output = decode_inference_output(response) if isinstance(output_schema, Mapping) else None
        except ValueError as error:
            raise InferenceOutputError(str(error), response=response, usage=usage) from error
        return InferenceResult(response=response, usage=usage, output=output)


class SkillManager(VcsOutputManager, AngeeHistoryManager):
    """Manager owning the reconcile of skill rows from a skill source."""

    def sync_from_source(self, source: Any) -> int:
        """Walk the source for ``SKILL.md`` and upsert/prune :class:`Skill` rows."""

        repository: Any = source.repository
        vcs_bridge = repository.vcs_bridge
        descriptors = vcs_bridge.discover(source, marker="SKILL.md", parse=self.model.parse_manifest)
        seen: set[Any] = set()
        with system_context(reason="agents.skill.sync"), transaction.atomic():
            for descriptor in descriptors:
                skill, _created = self.update_or_create(
                    source_id=source.pk,
                    path=str(descriptor.get("path", "")),
                    defaults={
                        "name": str(descriptor.get("name", "")),
                        "description": str(descriptor.get("description", "")),
                        "metadata": dict(descriptor.get("metadata", {})),
                    },
                )
                seen.add(skill.pk)
            self.filter(source=source).exclude(pk__in=seen).delete()
            source.complete_sync()
        return len(descriptors)


class Skill(VcsOutput, AuditMixin, AngeeDataModel, concrete=True):
    """One skill discovered under an ``integrate_vcs.Source`` (``source_kind="skill"``).

    The operator mounts the skill's directory into an agent's workspace; Django keeps
    the inventory only. Discovery reuses the integrate source walk.
    """

    system_written = ('create', 'update', 'delete')
    # Who wrote a catalogue row is its audit receipt: an account merge leaves it on the merged account.
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = dict.fromkeys(("created_by", "updated_by"), MergePolicy.KEEP)
    system_write_reasons = (
        "agents.skill.sync",
    )

    source_kind = "skill"
    """Binds the ``skill`` source kind to this output model (see ``integrate_vcs.Source``)."""

    sqid_prefix = "skl_"
    source = models.ForeignKey("integrate_vcs.Source", on_delete=models.CASCADE, related_name="skills")
    name = models.CharField(max_length=200, blank=True)
    description = models.TextField(blank=True)
    path = models.CharField(max_length=1024, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    objects = SkillManager()

    @staticmethod
    def parse_manifest(blob: bytes) -> dict[str, Any]:
        """Return a skill descriptor from one ``SKILL.md`` blob's YAML frontmatter.

        The frontmatter is the block fenced by ``---`` lines and declares the skill's
        ``name`` and ``description`` (the Agent Skills convention); ``VcsBridge.discover``
        supplies the bearing directory as the ``path``. Leftover keys land in
        ``metadata``, coerced JSON-safe: YAML turns an unquoted ``key: 2024-01-15`` into
        a ``date``, which ``JSONField`` cannot store, and one such value would abort the
        whole source sync.
        """

        text = blob.decode("utf-8", errors="replace")
        lines = text.splitlines()
        closing = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
        front_matter = "\n".join(lines[1:closing]) if text.startswith("---") and closing is not None else ""
        values = yaml.safe_load(front_matter) if front_matter else {}
        if not isinstance(values, dict):
            values = {}
        metadata = {str(key): value for key, value in values.items() if key not in {"name", "description"}}
        return {
            "name": str(values.get("name", "")),
            "description": str(values.get("description", "")),
            "metadata": json.loads(json.dumps(metadata, default=str)),
        }

    class Meta:
        """Django model options for discovered skills."""

        abstract = True
        ordering = ("name", "path")
        rebac_resource_type = "agents/skill"
        constraints = (models.UniqueConstraint(fields=("source", "path"), name="uniq_agents_skill_path"),)

    def __str__(self) -> str:
        """Return the skill's display label."""

        return self.name or self.path or f"skill:{self.public_id}"


class MCPServerManager[ServerT: MCPServer](AngeeHistoryManager[ServerT]):
    """Own adoption of the one built-in server row and its first provisioning."""

    @overload
    def builtin(self, *, create: bool = False, required: Literal[True] = True) -> ServerT: ...

    @overload
    def builtin(self, *, create: Literal[False] = False, required: Literal[False]) -> ServerT | None: ...

    def builtin(self, *, create: bool = False, required: bool = True) -> ServerT | None:
        """Adopt the built-in row, or provision it during catalogue synchronization.

        A predeclared row retains its name and credential. A canonical unique name
        makes concurrent first syncs converge without replacing an external server.
        A noncreating lookup with ``required=False`` allows an unprovisioned catalogue.
        """

        rows = self.model._base_manager
        servers = [server for server in rows.order_by("pk") if server.builtin == BUILTIN_MCP_ANGEE]
        if not servers and create:
            server, _ = rows.get_or_create(
                name="angee",
                defaults={"placement": MCPPlacement.INTERNAL, "config": {"builtin": BUILTIN_MCP_ANGEE}},
            )
            if server.builtin != BUILTIN_MCP_ANGEE:
                raise ImproperlyConfigured("MCP server 'angee' is already assigned to an external server.")
            servers = [server]
        if not servers and not required:
            return None
        if len(servers) != 1:
            raise ImproperlyConfigured(
                f"Exactly one agents.MCPServer row must declare config.builtin='angee' (found {len(servers)})."
            )
        return cast(ServerT, servers[0])


class MCPServer(ResourceLoadMixin, AuditMixin, AngeeDataModel, concrete=True):
    """An MCP server an agent can reach — internal to the platform or external.

    An external server authenticates with an ``integrate.Credential``; the operator renders
    the selected servers and their authorized tools into an agent's MCP config.
    """

    catalogue = True
    catalogue_tier = "demo"

    sqid_prefix = "mcp_"
    name = models.CharField(max_length=200, unique=True)
    description = models.TextField(blank=True)
    placement = StateField(choices_enum=MCPPlacement, default=MCPPlacement.EXTERNAL)
    transport = StateField(choices_enum=MCPTransport, default=MCPTransport.HTTP)
    url = models.URLField(blank=True)
    # An external server takes a credential of ``credential_kinds``. For an internal
    # server this credential is the HMAC key from which each agent's per-agent bearer is
    # derived (see ``bearer_for``): an active static token of at least
    # ``internal_key_min_length`` characters that nothing else references (``clean``
    # refuses the rest); the raw secret never leaves the platform. Rotating it re-keys the
    # derivation, so every provisioned agent's bearer stops verifying and its MCP calls 401
    # until reprovisioned; revoking it cuts every bearer off at once.
    credential = models.ForeignKey(
        "integrate.Credential",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mcp_servers",
    )
    config = models.JSONField(default=dict, blank=True)

    credential_kinds: ClassVar[frozenset[str]] = frozenset(
        {CredentialKind.STATIC_TOKEN, CredentialKind.OAUTH, CredentialKind.BASIC_AUTH}
    )
    """Credential kinds an external server accepts: those whose ``auth_headers()`` yield an
    ``Authorization`` header without scopes. An MCP server declares no scopes, so key-only
    kinds (``ssh_key``, ``app_keys``) and per-scope minting kinds (``jwt_bearer``) are refused."""
    internal_credential_kinds: ClassVar[frozenset[str]] = frozenset({CredentialKind.STATIC_TOKEN})
    """Credential kinds an ``INTERNAL`` server's HMAC key may be: a static token only. An OAuth
    token is known to its provider and rotates, which would re-key every agent bearer, so the
    internal key is never freshened."""
    internal_key_min_length: ClassVar[int] = 32
    """The shortest ``INTERNAL`` key accepted, counted after surrounding whitespace is stripped."""

    objects = MCPServerManager()

    class Meta:
        """Django model options for MCP servers."""

        abstract = True
        ordering = ("name",)
        rebac_resource_type = "agents/mcp_server"
        rebac_display_fields = ('id',)

    def __str__(self) -> str:
        """Return the server's name."""

        return self.name

    def clean(self) -> None:
        """Refuse a credential that cannot authorize this server.

        Every placement needs an active credential of its kinds (:attr:`credential_kinds`,
        :attr:`internal_credential_kinds`). An ``INTERNAL`` key must also be at least
        :attr:`internal_key_min_length` characters and this server's alone: no other
        server, agent or integration may reference it. An external server may not hold
        another server's internal key, which it would send to its own host.
        """

        super().clean()
        if self.credential_id is None:
            return
        self._authorizing_credential()
        if self.placement == MCPPlacement.INTERNAL:
            minimum = self.internal_key_min_length
            if len(self._internal_key()) < minimum:
                raise ValidationError({"credential": f"An internal MCP key needs at least {minimum} characters."})
            if self._credential_is_shared():
                raise ValidationError(
                    {"credential": "An internal MCP server's key must be its own; another record uses this credential."}
                )
            return
        with system_context(reason="agents.mcp_server.internal_key"):
            internal_elsewhere = (
                type(self)._base_manager.filter(credential_id=self.credential_id, placement=MCPPlacement.INTERNAL)
                .exclude(pk=self.pk)
                .exists()
            )
        if internal_elsewhere:
            raise ValidationError({"credential": "This credential is another MCP server's internal key."})

    def _credential_is_shared(self) -> bool:
        """Whether any other server, agent or integration references this server's credential."""

        credential_id = self.credential_id
        assert credential_id is not None  # ``clean`` asks only of a credentialed server.
        with system_context(reason="agents.mcp_server.internal_key"):
            servers = type(self)._base_manager.filter(credential_id=credential_id).exclude(pk=self.pk)
            agents = apps.get_model("agents", "Agent")._base_manager.filter(inference_credential_id=credential_id)
            integrations = apps.get_model("integrate", "Integration")._base_manager.filter(
                models.Q(credential_id=credential_id) | models.Q(discovery_credential_id=credential_id)
            )
            return servers.exists() or agents.exists() or integrations.exists()

    @property
    def builtin(self) -> str:
        """Return the built-in MCP server key this row targets, if any."""

        config = self.config if isinstance(self.config, Mapping) else {}
        return str(config.get("builtin") or "").strip()

    @property
    def resolved_url(self) -> str:
        """Return the container-reachable URL this MCP server renders for agents.

        Explicit ``url`` wins for external/custom servers. The built-in Angee MCP
        server is modelled as ``config = {"builtin": "angee"}`` with no row-owned
        URL; the stack supplies the concrete container-reachable URL through
        ``ANGEE_BUILTIN_MCP_URL`` so demo/catalogue data never bakes in a dev port.
        """

        if self.url:
            return str(self.url)
        if self.builtin == BUILTIN_MCP_ANGEE:
            return str(settings.ANGEE_BUILTIN_MCP_URL or "").strip()
        return ""

    @property
    def is_addressable(self) -> bool:
        """Whether a rendered container can reach this server — i.e. it has a URL.

        A stdio server is a local command with no URL and isn't rendered into an
        agent's ``.mcp.json``. A built-in Angee server is addressable when the stack
        supplied ``ANGEE_BUILTIN_MCP_URL``.
        """

        return bool(self.resolved_url)

    def config_entry(self, authorization_env: str | None) -> dict[str, Any]:
        """Return this server's ``.mcp.json`` entry, given an optional authorization env var.

        A credentialed server carries an ``Authorization`` header whose whole value is the
        agent runtime's ``${<authorization_env>}`` expansion of :meth:`authorization_for` —
        it rides the *container env* (set from the operator secret in the service env, like
        the inference token), never the file or browser. The operator only resolves
        ``${secret.<name>}`` in a service's env, not in file content, so a value placed
        literally in ``.mcp.json`` would never resolve. Pass ``None`` for an uncredentialed
        server.
        """

        entry: dict[str, Any] = {"type": str(self.transport), "url": self.resolved_url}
        if authorization_env is not None:
            entry["headers"] = {"Authorization": f"${{{authorization_env}}}"}
        return entry

    def require_credential(self) -> Credential:
        """Return the configured credential for operations that require authentication."""

        credential = self.credential
        if credential is None:
            raise ValidationError({"credential": "This MCP server has no authentication credential."})
        return credential

    def authorization_for(self, agent: Agent) -> str:
        """Return the ``Authorization`` header value ``agent`` presents to this MCP server.

        The one owner of what a server receives, for the in-process transport and the
        provisioned ``.mcp.json`` alike. An ``INTERNAL`` server gets the per-agent bearer
        (:meth:`bearer_for`), whose key is never freshened. Any other placement gets the
        credential's own authorization (``integrate.Credential.auth_headers``), freshened
        first (``ensure_fresh()``, which renews an expiring OAuth token), so a static or
        OAuth token is sent as ``Bearer`` and a basic-auth pair as ``Basic``. An inactive
        credential, a kind the placement refuses and an empty secret are refused.
        """

        if agent.runtime_backend.native_read_tools_only:
            raise ValidationError("This runtime only supports native read tools.")
        if self.placement == MCPPlacement.INTERNAL:
            return f"Bearer {self.bearer_for(agent)}"
        credential = self._authorizing_credential()
        credential.ensure_fresh()
        if not credential.secret_value():
            raise ValidationError({"credential": "This MCP server's credential has an empty secret."})
        return credential.auth_headers()["Authorization"]

    def bearer_for(self, agent: Agent) -> str:
        """Return the per-agent bearer ``agent`` presents to this ``INTERNAL`` server.

        A *per-agent* bearer ``"<agent sqid>.<hmac>"`` derived from the server credential
        (see :meth:`_bearer_digest`): each agent gets a distinct value, an agent holding
        only its own bearer cannot forge a peer's (it never sees the server secret), and
        the derivation is deterministic, so a reprovision re-mints the same value while
        the credential is unchanged. Any other placement verifies its own token and
        receives :meth:`authorization_for` instead, so it is refused here.
        """

        if agent.runtime_backend.native_read_tools_only:
            raise ValidationError("This runtime only supports native read tools.")
        if self.placement != MCPPlacement.INTERNAL:
            raise ValidationError({"placement": "Only an internal MCP server mints per-agent bearers."})
        return f"{agent.sqid}.{self._bearer_digest(agent)}"

    def accepts_bearer_digest(self, agent: Agent, digest: str) -> bool:
        """Whether ``digest`` is the per-agent bearer digest this server mints for ``agent``.

        Only meaningful for an ``INTERNAL`` server (an external one verifies its own raw
        token, not a derived digest), so any other placement returns ``False``. A server
        whose credential cannot key the digest (an empty secret or a refused kind) mints
        no bearer, so it verifies none: an empty HMAC key would let anyone forge one.
        Compared in constant time against the freshly recomputed digest so a mismatch
        leaks no timing.
        """

        if self.placement != MCPPlacement.INTERNAL:
            return False
        try:
            expected = self._bearer_digest(agent)
        except ValidationError:
            return False
        return hmac.compare_digest(expected, digest)

    def _bearer_digest(self, agent: Agent) -> str:
        """Return the HMAC digest binding ``agent`` to this server and its key.

        The single home of the derivation, so minting (:meth:`bearer_for`) and verifying
        (:meth:`accepts_bearer_digest`) cannot drift: the internal key
        (:meth:`_internal_key`) keys an HMAC-SHA256 over ``"<server sqid>.<agent sqid>"``,
        so one internal server never accepts another's bearer.
        """

        message = f"{self.sqid}.{agent.sqid}".encode()
        return hmac.new(self._internal_key().encode(), message, hashlib.sha256).hexdigest()

    def _internal_key(self) -> str:
        """Return this server's HMAC key, stripped, refusing an empty one.

        Read from an active static token and never freshened. An empty key would let
        anyone forge a bearer, so it mints and verifies nothing; :meth:`clean` also
        refuses one shorter than :attr:`internal_key_min_length` at save.
        """

        key = str(self._authorizing_credential().secret_value()).strip()
        if not key:
            raise ValidationError({"credential": "This MCP server's key is empty."})
        return key

    def _authorizing_credential(self) -> Credential:
        """Return the active credential, refusing a kind this placement does not accept."""

        credential = self.require_credential()
        internal = self.placement == MCPPlacement.INTERNAL
        if credential.kind not in (self.internal_credential_kinds if internal else self.credential_kinds):
            refusal = (
                "An internal MCP server keys its bearers with a static token."
                if internal
                else "An MCP server authenticates with a static token, OAuth or basic-auth credential."
            )
            raise ValidationError({"credential": refusal})
        try:
            credential.require_active()
        except ValueError as error:
            raise ValidationError({"credential": "This MCP server's credential is not active."}) from error
        return credential

    @staticmethod
    def parse_bearer(bearer: str) -> tuple[str, str] | None:
        """Split a platform bearer into its ``(agent sqid, digest)`` parts, or ``None``.

        The internal-server bearer minted by :meth:`bearer_for` is
        ``"<agent sqid>.<hmac>"``. Agent sqids are a prefix plus base-alphabet characters
        and never contain ``.``, so a single partition recovers the parts. The digest must
        be the 64-character lowercase hexadecimal output of HMAC-SHA256; rejecting every
        other shape here also keeps arbitrary Unicode away from ``hmac.compare_digest``.
        """

        sqid, dot, digest = bearer.partition(".")
        if (
            not dot
            or not sqid
            or len(digest) != hashlib.sha256().digest_size * 2
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            return None
        return sqid, digest


class MCPToolManager[ToolT: MCPTool](AngeeHistoryManager[ToolT]):
    """Own the built-in tool catalogue and its primary-key grant identities."""

    def authorization_ids(self, server_sqid: str, tool_names: Iterable[str]) -> dict[str, str]:
        """Resolve public catalogue keys to primary-key authorization identities."""

        rows = self.named_for_server(server_sqid, tool_names).values_list("name", "pk")
        return {str(name): str(pk) for name, pk in rows}

    def named_for_server(self, server_sqid: str, tool_names: Iterable[str]) -> Any:
        """Select catalogue rows by their canonical server and tool keys."""

        server_model = apps.get_model("agents", "MCPServer")
        lookup = {f"server__{field}": value for field, value in server_model.public_id_lookup(server_sqid).items()}
        return self.model._base_manager.filter(**lookup, name__in=tool_names)

    def native_read_eligible_expression(self, queryset: models.QuerySet[Any]) -> models.Expression:
        """Whether a catalogue row is selectable by a native read-only runtime."""

        ineligible = models.Value(False, output_field=models.BooleanField())
        # Schema composition inspects the expression type on an empty queryset.
        if queryset.query.is_empty():
            return ineligible
        server = apps.get_model("agents", "MCPServer").objects.builtin(required=False)
        if server is None:
            return ineligible
        return models.Case(
            models.When(self.native_read_eligible_rule(server), then=models.Value(True)),
            default=ineligible,
            output_field=models.BooleanField(),
        )

    def native_read_eligible_rule(self, server: Any = None) -> models.Q:
        """Match approval-free, enabled, explicitly closed-world read tools in the live built-in registry."""

        server = server if server is not None else apps.get_model("agents", "MCPServer").objects.builtin(required=False)
        if server is None:
            return models.Q(pk__in=[])
        return self.model.invocation_rule(allows_approval=False) & self.native_tool_rule(server, restricted=True)

    def native_tool_rule(self, server: Any, *, restricted: bool = False) -> models.Q:
        """Match catalogue rows still offered by the live FastMCP server."""

        registered = async_to_sync(self.registered_native_tools)(restricted=restricted)
        return models.Q(server_id=server.pk, name__in=[tool.name for tool in registered])

    async def registered_native_tool(self, name: str, *, restricted: bool) -> Tool | None:
        """Resolve a live built-in tool and revalidate its native posture before execution."""

        server = await sync_to_async(mcp_server, thread_sensitive=True)()
        tool = await server.get_tool(name)
        return tool if tool is not None and self._native_tool_admitted(tool, restricted=restricted) else None

    async def registered_native_tools(self, *, restricted: bool) -> list[Tool]:
        """Read the live native registry and enforce the actor-only execution contract."""

        server = await sync_to_async(mcp_server, thread_sensitive=True)()
        registered = await server.list_tools(run_middleware=False)
        return sorted(
            (tool for tool in registered if self._native_tool_admitted(tool, restricted=restricted)),
            key=lambda tool: tool.name,
        )

    @staticmethod
    def _native_tool_admitted(tool: Tool, *, restricted: bool) -> bool:
        """Require actor execution, and keep restricted runtimes closed-world."""

        # The GraphQL tool compiler imports Django's auth backend, which needs the user model loaded.
        from angee.mcp.graphql import require_actor_tool

        actor_read_only = require_actor_tool(tool)
        if not restricted:
            return True
        annotations = tool.annotations
        return actor_read_only and annotations is not None and annotations.openWorldHint is False

    def sync_builtin(self) -> int:
        """Mirror the live built-in registry into its deterministic pinning catalogue.

        The FastMCP registry remains execution truth. ``MCPTool`` rows are only the
        grant/pinning catalogue used by agent selections and REBAC ids; this sync
        updates that projection, prunes tools no longer registered in code, binds
        their resource identities, and replaces the ``resource_reader`` bundle's
        generated-reader grants. Agent writes own bundle membership.
        """

        registered = sorted(async_to_sync(mcp_server().list_tools)(run_middleware=False), key=lambda tool: tool.name)
        tools = self.model._base_manager
        with system_context(reason="agents.builtin_tools.sync"), transaction.atomic():
            server = apps.get_model("agents", "MCPServer").objects.builtin(create=True)
            ledger = apps.get_model("resources", "Resource").objects
            addon = apps.get_app_config("agents")
            source = "builtin_tool_catalogue"
            ledger.bind_instance(addon=addon, xref="mcp_angee", instance=server, source=source)
            for tool in registered:
                row, _ = tools.update_or_create(
                    server_id=server.pk,
                    name=tool.name,
                    defaults={"description": str(tool.description or ""), "input_schema": dict(tool.parameters or {})},
                )
                ledger.bind_instance(addon=addon, xref=f"tool_{tool.name}", instance=row, source=source, replace=True)
            tools.filter(server=server).exclude(name__in=[tool.name for tool in registered]).delete()
            sync_resource_reader_grants(server, registered)
        return len(registered)


class MCPTool(AuditMixin, AngeeDataModel, concrete=True):
    """One tool an MCP server exposes; agents select the tools they may call."""

    system_written = ('create', 'update', 'delete')
    # Who wrote a catalogue row is its audit receipt: an account merge leaves it on the merged account.
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = dict.fromkeys(("created_by", "updated_by"), MergePolicy.KEEP)
    system_write_reasons = (
        "agents.builtin_tools.sync",
    )

    sqid_prefix = "mct_"
    server = models.ForeignKey("agents.MCPServer", on_delete=models.CASCADE, related_name="tools")
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    input_schema = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=True)
    requires_approval = models.BooleanField(default=False)
    """Whether invoking this tool must suspend for an owner decision."""

    objects = MCPToolManager()

    class Meta:
        """Django model options for MCP tools."""

        abstract = True
        ordering = ("server", "name")
        rebac_resource_type = "agents/tool_grant"
        constraints = (models.UniqueConstraint(fields=("server", "name"), name="uniq_agents_mcp_tool_name"),)

    @classmethod
    def invocation_rule(cls, *, allows_approval: bool) -> models.Q:
        """Select enabled catalogue rows the transport can invoke or ask to approve."""

        rule = models.Q(enabled=True)
        return rule if allows_approval else rule & models.Q(requires_approval=False)

    def __str__(self) -> str:
        """Return the tool's name."""

        return self.name


class AgentManager[AgentT: Agent](AngeeHistoryManager[AgentT]):
    """Own the current actor's chat-agent selection."""

    def create_from_template(
        self,
        template: AgentT,
        *,
        idempotency_key: str,
        name: str | None = None,
        actor: Any = None,
    ) -> AgentT:
        """Create one independently owned draft from approved template defaults."""

        actor = actor or instance_actor(template)
        owner_id = actor_user_id(to_subject_ref(actor)) if actor is not None else None
        if owner_id is None or template._state.adding or template.pk is None:
            raise ValidationError("A signed-in user and a saved template are required.")
        with actor_context(to_subject_ref(actor)), changeset(fresh=True), transaction.atomic():
            locked = self.model.system_queryset().lock_if_supported(no_key=True).get(pk=template.pk)
            # Admission must not bind the caller to the template's curated relation reads.
            copy(locked).require_access("comment", actor)
            if not locked.is_template:
                raise ValidationError("Select an agent template.")
            instance_name = locked.name if name is None else name.strip()
            max_length = self.model._meta.get_field("name").max_length
            if max_length is None:
                raise ImproperlyConfigured("Agent names require a maximum length.")
            if not instance_name or len(instance_name) > max_length:
                raise ValidationError({"name": f"Enter a name between 1 and {max_length} characters."})
            existing = changeset_model().objects.claim_created(
                f"agents.instantiate:{owner_id}:{locked.pk}",
                idempotency_key,
                values={"name": name},
                model=self.model,
                unavailable=ValidationError({"idempotency_key": "The created agent is unavailable."}),
            )
            if existing is not None:
                existing.require_access("write", actor)
                return existing

            with system_context(reason="agents.template.instantiate"):
                instance = self.create(
                    name=instance_name,
                    owner_id=owner_id,
                    description=locked.description,
                    instructions=locked.instructions,
                    model_id=locked.model_id,
                    runtime_class=locked.runtime_class,
                    workspace_template_id=locked.workspace_template_id,
                    resource_reader=False,
                )
                instance.skills.set(locked.skills.all())
                instance.mcp_tools.set(locked.mcp_tools.all())
                instance.mcp_servers.set(locked.mcp_servers.all())
            require_changeset().record_created(instance)
            instance.with_actor(actor)
            return instance

    def for_chat_connection(self, user: Any, public_id: str) -> AgentT:
        """Admit an active caller or a reader reconnecting to an existing session."""

        if is_authenticated(user) and user.is_active:
            agent = self.system_context(reason="agents.chat.connection").from_public_id(public_id)
            if agent is not None and (
                agent.with_actor(user).has_access("comment")
                or agent.sessions.with_actor(user).exists()
            ):
                return agent.with_actor(user)
        raise PermissionDenied("The agent conversation is unavailable.")

    def home_for_user(self, user: Any) -> AgentT | None:
        """Return the installed home assistant only to its callers or editors.

        Resource identity survives renaming and configuration edits. A specialist
        never becomes the home assistant merely because it was updated recently.
        """

        if not is_authenticated(user) or not user.is_active:
            return None
        for action in ("comment", "write"):
            agent = resolve_ledger_xref(
                HOME_AGENT_XREF, model=self.model, queryset=self.with_actor(user).with_action(action),
            )
            if agent is not None:
                return agent
        return None

    def callable_for_user(
        self, user: Any, *, owned_only: bool = False, reconnecting: bool = False,
    ) -> Iterator[AgentT]:
        """Yield ready agents the authenticated caller may open, most recent first."""

        candidates = self._chat_candidates(user).order_by("-updated_at", "-pk")
        if owned_only:
            if not is_authenticated(user):
                return
            candidates = candidates.filter(owner_id=user.pk)
        for agent in candidates:
            if agent.supports_chat_for(user, reconnecting=reconnecting):
                yield agent

    def _chat_candidates(self, user: Any) -> AngeeHistoryQuerySet[AgentT]:
        """Scope the catalogue before applying the selected runtime's availability policy."""

        if not is_authenticated(user) or not user.is_active:
            return self.none()
        return (
            self.with_actor(user).with_action("comment")
            .filter(is_template=False, runtime_status=RuntimeStatus.RUNNING)
        )

    def _callable_specialists(
        self, user: Any, *, agent_id: str | None = None, reconnecting: bool = False,
    ) -> Iterator[AgentT]:
        if not is_authenticated(user):
            return
        scoped = self._chat_candidates(user).exclude(user_id=user.pk).order_by("pk")
        candidates: Iterable[AgentT]
        if agent_id is None:
            candidates = scoped.iterator()
        else:
            candidate = scoped.from_public_id(agent_id)
            candidates = () if candidate is None else (candidate,)
        for agent in candidates:
            if agent.runs_in_process and agent.supports_chat_for(user, reconnecting=reconnecting):
                yield agent

    def specialist_page(self, user: Any, *, offset: int, limit: int) -> tuple[list[AgentT], int | None]:
        """Page the admitted specialists in stable order with one lookahead."""

        if offset < 0:
            raise ValidationError({"offset": "Enter a non-negative offset."})
        if not 1 <= limit <= MAX_SPECIALIST_LIMIT:
            raise ValidationError({"limit": f"Enter a limit between 1 and {MAX_SPECIALIST_LIMIT}."})
        end = offset + limit
        page = list(islice(self._callable_specialists(user), offset, end + 1))
        return page[:limit], end if len(page) > limit else None

    def specialist_for_user(self, user: Any, agent_id: str, *, reconnecting: bool = False) -> AgentT:
        """Resolve exactly one callable in-process specialist other than the caller."""

        agent = next(self._callable_specialists(user, agent_id=agent_id, reconnecting=reconnecting), None)
        if agent is None:
            raise PermissionDenied("The specialist is unavailable.")
        return agent

    def readable_model_handles(self, agents: Sequence[AgentT], *, actor: Any) -> dict[Any, str]:
        """Compute each agent's model handle in one actor-scoped catalogue read."""

        model_ids = {agent.model_id for agent in agents if agent.model_id is not None}
        if not model_ids:
            return {}
        rows = require_rebac_queryset(apps.get_model("agents", "InferenceModel"), actor=actor)
        readable = rows.in_bulk(model_ids)
        return {
            agent.pk: agent.runtime_backend.model_handle(readable[agent.model_id])
            for agent in agents if agent.model_id in readable
        }

    def readable_owner_names(self, agents: Sequence[AgentT], *, actor: Any) -> dict[Any, str]:
        """Batch the IAM-visible owner names for admitted chat targets by owner ID."""

        owner_ids = {agent.owner_id for agent in agents if agent.owner_id is not None}
        if not owner_ids:
            return {}
        owners = reader_queryset(get_user_model(), actor).filter(pk__in=owner_ids).only(
            "first_name", "last_name", "username",
        )
        return {owner.pk: name for owner in owners if (name := user_label(owner))}

    def chat_for_actor(self) -> AgentT | None:
        """Return the user's most recently updated callable agent, if any."""

        user_id = actor_user_id(current_actor())
        if user_id is None:
            return None
        user = get_user_model()._base_manager.filter(pk=user_id).first()
        return next(self.callable_for_user(user, owned_only=True), None)


class Agent(ServiceUserMixin, ResourceLoadMixin, OwnerMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """An agent definition (or, when ``is_template``, an agent template).

    The operator renders an agent into a workspace from ``workspace_template`` and a
    service from the template its ``runtime_class`` declares, writing the
    ``instructions`` into AGENTS.md/CLAUDE.md, the selected skills and MCP servers/tools
    into the workspace, and the model's API credential into the service. ``service`` and
    ``workspace`` hold the operator instance names once rendered.

    Ownership is transferable (:class:`~angee.base.models.ownership.OwnerMixin`). An agent
    installed before any user exists loads without an owner until an
    administrator transfers it, and deleting the owner clears it, leaving the
    agent to platform administrators.

    Deletion requires teardown and stopped turns on every Django collector path.
    Sessions and turns derive delete authority from this agent in the Zed schema.
    """

    rebac_grantable = {'viewer': 'share', 'commenter': 'share', 'editor': 'share', 'manager': 'share'}
    resource_class = AgentResource

    sqid_prefix = "agt_"
    service_user_prefix = "agent"
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    is_template = models.BooleanField(default=False, db_index=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="agent",
    )
    """Non-login user that authenticates, authorizes, and attributes this agent's actions."""
    instructions = models.TextField(blank=True)
    """The agent's system instructions, rendered into AGENTS.md/CLAUDE.md."""
    model = models.ForeignKey(
        "agents.InferenceModel",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="agents",
    )
    inference_credential = models.ForeignKey(
        "integrate.Credential",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    """Per-agent inference credential override. When set, the agent authenticates inference
    with this credential (e.g. a connected Anthropic OAuth account) instead of the one its
    model's provider integration carries; unset falls back to that catalogue chain."""
    skills = models.ManyToManyField("agents.Skill", blank=True, related_name="agents")
    mcp_servers = models.ManyToManyField("agents.MCPServer", blank=True, related_name="agents")
    mcp_tools = models.ManyToManyField("agents.MCPTool", blank=True, related_name="agents")
    resource_reader = models.BooleanField(default=True)
    """Enable the provisioned in-process reader bundle; false revokes membership on write."""
    runtime_class = ImplClassField(
        AgentRuntime,
        default="none",
    )
    """Registry key for the agent runtime — the program this agent renders into. The
    runtime owns its operator service template, how it consumes an inference credential
    as container env, and the model-handle convention; ``none`` renders no service
    (a workspace-only agent)."""
    workspace_template = models.ForeignKey(
        "integrate_vcs.Template",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    service_inputs = models.JSONField(default=dict, blank=True)
    workspace_inputs = models.JSONField(default=dict, blank=True)
    service = models.CharField(max_length=128, blank=True)
    """Operator service instance this agent records as its own; unique among agents when set."""
    workspace = models.CharField(max_length=128, blank=True)
    """Operator workspace instance this agent records as its own; unique among agents when set."""
    lifecycle = StateField(choices_enum=AgentLifecycle, default=AgentLifecycle.DRAFT)
    """Provision-pipeline position (:class:`AgentLifecycle`), set by the render flow."""
    runtime_status = StateField(
        choices_enum=RuntimeStatus,
        default=RuntimeStatus.STOPPED,
        status_display="dot",
    )
    """Observed run state (:class:`RuntimeStatus`) — the colored dot; ``ERROR`` pairs
    with ``last_error``. Set by the render flow; the daemon owns the live truth."""
    last_error = DiagnosticTextField(blank=True)
    """The reason ``runtime_status`` is ``ERROR`` — the last failed operation."""
    conflict_kind = StateField(
        choices_enum=OperatorInstanceKind, null=True, blank=True, db_index=False
    )
    """Kind of the conflicting instance: the one the daemon refused to create because it exists.

    Recorded with :attr:`conflict_name` from the daemon's own 409 report. Adopt,
    Replace and Deprovision act on it; it is cleared only where it is resolved —
    when this agent records the instance as its own (adopt, or teardown before a
    destroy), when a teardown completes, or when a rename makes a conflicting
    workspace's derived name stale."""
    conflict_name = models.CharField(max_length=128, blank=True)
    """The daemon-reported name of the conflicting instance; the operator owns naming."""

    _INSTANCE_FIELDS: ClassVar[Mapping[OperatorInstanceKind, str]] = {
        OperatorInstanceKind.WORKSPACE: "workspace",
        OperatorInstanceKind.SERVICE: "service",
    }
    """The field that records this agent's operator instance of each kind."""

    lifecycle_transitions = StateTransitions(
        lifecycle,
        {
            AgentLifecycle.DRAFT: [
                AgentLifecycle.PROVISIONING,
                AgentLifecycle.DEPROVISIONING,
                AgentLifecycle.DEPROVISIONED,
            ],
            AgentLifecycle.PROVISIONING: [
                AgentLifecycle.PROVISIONING,
                AgentLifecycle.READY,
                AgentLifecycle.DEPROVISIONING,
            ],
            AgentLifecycle.READY: [
                AgentLifecycle.PROVISIONING,
                AgentLifecycle.DEPROVISIONING,
            ],
            AgentLifecycle.DEPROVISIONING: [
                AgentLifecycle.DEPROVISIONING,
                AgentLifecycle.DEPROVISIONED,
            ],
            AgentLifecycle.DEPROVISIONED: [
                AgentLifecycle.PROVISIONING,
                AgentLifecycle.DEPROVISIONING,
                AgentLifecycle.DEPROVISIONED,
            ],
        },
    )

    objects = AgentManager()

    class Meta:
        """Django model options for agents."""

        abstract = True
        ordering = ("-updated_at",)
        rebac_resource_type = "agents/agent"
        # One operator instance is recorded by at most one agent, so no verb can
        # adopt or destroy an instance another agent records.
        constraints = (
            models.UniqueConstraint(
                fields=("workspace",), condition=~models.Q(workspace=""), name="uniq_agents_agent_workspace"
            ),
            models.UniqueConstraint(
                fields=("service",), condition=~models.Q(service=""), name="uniq_agents_agent_service"
            ),
        )

    def __str__(self) -> str:
        """Return the agent's name."""

        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Persist the agent, service-user label and resource-reader membership.

        Mirrors ``iam.User.save()``: the row save owns a small derived sync, and
        the manager performs the system-owned dependent write. A rename also clears
        a conflicting workspace: the daemon derived its name from the old agent name,
        so the next provision derives a fresh one.
        """

        creating = self._state.adding
        update_fields = kwargs.get("update_fields")
        names = None if update_fields is None else _update_field_names(update_fields)
        should_check_name = creating or names is None or "name" in names
        with transaction.atomic():
            persisted = None
            if not creating and should_check_name:
                persisted = type(self)._base_manager.filter(pk=self.pk).lock_if_supported(no_key=True).values(
                    "name", *_READER_POLICY_FIELDS,
                ).first()
            renamed = not creating and should_check_name and (persisted or {}).get("name") != self.name
            if renamed and self.conflict_kind == OperatorInstanceKind.WORKSPACE:
                self.conflict_kind = None
                self.conflict_name = ""
                if update_fields is not None:
                    kwargs["update_fields"] = {*_update_field_names(update_fields), "conflict_kind", "conflict_name"}
            super().save(*args, **kwargs)
            if creating or renamed:
                self.sync_service_user()
            # Explicit policy writes always reconcile; a full save only when it changed the policy.
            explicit = names is not None and bool({*_READER_POLICY_FIELDS, "user"} & names)
            if not (creating or explicit) and names is None and persisted is not None:
                after = type(self)._base_manager.filter(pk=self.pk).values(*_READER_POLICY_FIELDS).first()
                explicit = after != {field: persisted[field] for field in _READER_POLICY_FIELDS}
            if creating or explicit:
                # Read the persisted policy: a partial save can omit edited fields.
                sync_resource_reader_role(type(self)._base_manager.get(pk=self.pk))

    def principal_subject(self) -> SubjectRef:
        """Return the service user's REBAC subject for actions this agent performs.

        This is distinct from :attr:`owner`: the owner manages the agent definition,
        while the linked non-login user represents the running agent as an actor.
        """

        if self.user_id is None:
            raise ValueError("Agent has no service user and cannot act.")
        user: Any = self.user
        return to_subject_ref(user)

    def is_transient_inference_error(self, error: Exception) -> bool:
        """Classify with the bound inference provider, if this agent has a model."""

        with system_context(reason="agents.agent.inference_error"):
            model: Any = self.model
            if model is None:
                return False
            return bool(model.is_transient_error(error))

    @property
    def runtime_backend(self) -> AgentRuntime:
        """Return the :class:`~angee.agents.runtimes.AgentRuntime` this agent renders into.

        Resolved fresh from ``runtime_class`` per access (the runtime is stateless); it
        owns the service template, the credential→env mapping, and the model handle.
        """

        runtime_class = self.get_runtime_class_impl(default="none")
        return runtime_class()

    @property
    def expects_service(self) -> bool:
        """Whether this agent's runtime renders an operator service."""

        return self.runtime_backend.renders_service

    @property
    def runs_in_process(self) -> bool:
        """Whether this agent's runtime executes turns inside the worker."""

        return self.runtime_backend.runs_in_process

    @property
    def can_chat(self) -> bool:
        """Whether the configured runtime can accept chat."""

        runtime = self.runtime_backend
        if runtime.runs_in_process:
            return self.chat_blocker() is None
        return not self.is_template and self.runtime_status == RuntimeStatus.RUNNING and bool(self.service)

    def supports_chat_for(self, user: Any, *, reconnecting: bool = False) -> bool:
        """Check user admission and the runtime readiness appropriate to this operation."""

        if not self.runtime_backend.allows_chat_for(user):
            return False
        if reconnecting and self.runs_in_process:
            return self.chat_runtime_blocker() is None
        return self.can_chat

    def can_start_chat(self) -> bool:
        """Whether the actor may open a fresh conversation with the agent default."""

        return self.has_access('comment') and self.can_chat

    def require_inference_deployment(self, model: InferenceModel | None = None) -> InferenceDeploymentIdentity | None:
        """Check the selected runtime's binding, text use and optional approval lock."""

        role = self.runtime_backend.inference_approval_role
        if role is None and not self.runs_in_process:
            return None
        model = model if model is not None else self.model
        if model is None and self.model_id is not None:
            # An actor-scoped detail may cache the configured model as hidden.
            catalogue = apps.get_model("agents", "InferenceModel").system_queryset()
            model = catalogue.select_related("provider__vendor").filter(pk=self.model_id).first()
        if model is None:
            if role is not None:
                raise PermissionDenied(f"Select an approved model for {role}.")
            return None
        model.require_capability(TEXT_INFERENCE_MODEL_USES)
        if self.runs_in_process:
            backend = model.provider.backend
            if not backend.supports_native_chat:
                raise InferenceModelUnavailable("Select a provider that supports in-process inference.")
            if backend.requires_credential and self.inference_credential_for_runtime(model) is None:
                raise InferenceModelUnavailable("The selected model's provider requires a credential.")
        if role is None:
            return None
        return cast(InferenceDeploymentIdentity, model.require_approved(role, required=True))

    def chat_runtime_blocker(self) -> str | None:
        """Return a refusal for an unavailable in-process runtime."""

        if not self.runs_in_process:
            return "This agent runtime uses container ACP sessions."
        if self.is_template or self.runtime_status != RuntimeStatus.RUNNING:
            return "Agent is not running — provision it first."
        return None

    def chat_blocker(self, model: InferenceModel | None = None) -> str | None:
        """Return a refusal for chat with the effective deployment."""

        return self.chat_runtime_blocker() or self.inference_deployment_blocker(model)

    def inference_deployment_blocker(self, model: InferenceModel | None = None) -> str | None:
        """Project a safe validation reason for an unavailable deployment."""

        try:
            self.require_inference_deployment(model)
        except (PermissionDenied, InferenceModelUnavailable) as error:
            return str(error)
        except ValueError:
            return "The inference deployment approval policy is invalid."
        return None

    # --- Lifecycle verb eligibility -------------------------------------------
    # Each lifecycle verb owns one ``<verb>_blocker``. ``can_<verb>`` is its visibility
    # projection: the same blocker answered from this row's own columns
    # (``prerequisites=False``), so a list can select it without per-row queries. The
    # verb itself enforces the whole blocker, including the configuration it needs.

    @property
    def can_provision(self) -> bool:
        """Visibility projection of :meth:`provision_blocker`."""

        return self.provision_blocker(prerequisites=False) is None

    @property
    def can_adopt(self) -> bool:
        """Visibility projection of :meth:`adopt_blocker`."""

        return self.adopt_blocker(prerequisites=False) is None

    @property
    def can_replace(self) -> bool:
        """Visibility projection of :meth:`replace_blocker`."""

        return self.replace_blocker(prerequisites=False) is None

    @property
    def can_reprovision(self) -> bool:
        """Visibility projection of :meth:`reprovision_blocker`."""

        return self.reprovision_blocker(prerequisites=False) is None

    @property
    def can_deprovision(self) -> bool:
        """Visibility projection of :meth:`deprovision_blocker`."""

        return self.deprovision_blocker() is None

    @property
    def can_delete(self) -> bool:
        """Visibility projection of :meth:`delete_blocker`."""

        return self.delete_blocker() is None

    @classmethod
    def has_active_turns_expression(cls) -> models.Exists:
        """Project active execution across all sessions without exposing transcripts."""

        session_model = cls._meta.get_field("sessions").related_model
        if session_model is None or not issubclass(session_model, AgentSession):
            raise ImproperlyConfigured(f"{cls._meta.label}.sessions must target an AgentSession model.")
        return models.Exists(
            session_model.turn_model()
            .objects.system_context(reason="agents.agent.active_turns")
            .active()
            .filter(session__agent_id=models.OuterRef("pk"))
        )

    def delete_blocker(self, *, cascaded: bool = False) -> str | None:
        """Require teardown and stopped turns before deleting the agent and its sessions, wherever deletes start."""

        del cascaded
        if self.deprovision_blocker() is None:
            return "Deprovision this agent before deleting it."
        active = self.__dict__.get("_has_active_turns", None)
        if active is None:
            active = type(self).system_queryset().filter(self.has_active_turns_expression(), pk=self.pk).exists()
        if active:
            return "Stop all active turns before deleting this agent."
        return None

    def provision_blocker(self, *, prerequisites: bool = True) -> str | None:
        """Return why Provision may not start now, or ``None``."""

        if self.is_template:
            return "Instantiate or edit this template before provisioning."
        if blocker := self._in_progress_blocker() or self._conflict_blocker():
            return blocker
        if self.workspace or (
            str(self.lifecycle) == str(AgentLifecycle.READY) and str(self.runtime_status) != str(RuntimeStatus.ERROR)
        ):
            return "Agent is already provisioned — deprovision it first."
        return self._render_blocker() if prerequisites else None

    def adopt_blocker(self, *, prerequisites: bool = True) -> str | None:
        """Return why Adopt may not start now, or ``None``.

        Adopt needs a recorded conflicting instance, and the workspace template the
        daemon's report of it is verified against.
        """

        if blocker := self._in_progress_blocker():
            return blocker
        if self.conflict_kind is None:
            return "This agent records no conflicting operator instance to adopt."
        if prerequisites and self.workspace_template_id is None:
            return "Set a workspace template on this agent first."
        return None

    def replace_blocker(self, *, prerequisites: bool = True) -> str | None:
        """Return why Replace may not start now, or ``None``.

        Replace provisions afresh after its teardown, so it needs everything
        Provision needs; refusing up front means it never destroys an instance it
        cannot rebuild.
        """

        if blocker := self._in_progress_blocker():
            return blocker
        if self.conflict_kind is None:
            return "This agent records no conflicting operator instance to replace."
        return self._render_blocker() if prerequisites else None

    def reprovision_blocker(self, *, prerequisites: bool = True) -> str | None:
        """Return why Reprovision may not start now, or ``None``."""

        if blocker := self._in_progress_blocker():
            return blocker
        if not self.workspace:
            return "Agent isn't provisioned — provision it first."
        if blocker := self._conflict_blocker():
            return blocker
        if not self.runtime_backend.renders_service:
            return "This agent's runtime renders no service to reprovision."
        return self._render_blocker(needs_template=False) if prerequisites else None

    def deprovision_blocker(self) -> str | None:
        """Return why Deprovision has nothing to do, or ``None``.

        Teardown stays available from ``PROVISIONING`` and ``DEPROVISIONING``: a verb
        that stalled there leaves through Deprovision.
        """

        idle = str(self.lifecycle) in {str(AgentLifecycle.DRAFT), str(AgentLifecycle.DEPROVISIONED)}
        if idle and not (self.workspace or self.service or self.conflict_kind is not None):
            return "This agent has no operator instance to tear down."
        return None

    def _in_progress_blocker(self) -> str | None:
        """Refuse a verb while the lifecycle records another one under way."""

        if str(self.lifecycle) == str(AgentLifecycle.PROVISIONING):
            return "This agent is being provisioned; if that stalled, deprovision it to recover."
        if str(self.lifecycle) == str(AgentLifecycle.DEPROVISIONING):
            return "This agent is being torn down; deprovision it again to finish."
        return None

    def _conflict_blocker(self) -> str | None:
        """Refuse a render while a conflicting instance is recorded: the daemon would refuse it again."""

        if self.conflict_kind is None:
            return None
        label = OperatorInstanceKind(self.conflict_kind).label.lower()
        return (
            f"The operator already has {label} “{self.conflict_name}” for this agent: "
            "adopt it, replace it, or deprovision to clear the record."
        )

    def _render_blocker(self, *, needs_template: bool = True) -> str | None:
        """Return what a render of this agent still lacks, or ``None``."""

        if needs_template and not self.runs_in_process and self.workspace_template_id is None:
            return "Set a workspace template on this agent first."
        if blocker := self.inference_deployment_blocker():
            return blocker
        if not self.inference_credential_ready():
            return "Connect a usable inference credential to this agent's provider first."
        return None

    # --- Operator instances ----------------------------------------------------

    def provisioning_lock_key(self) -> LockKey:
        """Return the advisory lock key every lifecycle verb on this agent shares.

        It serialises the verbs' daemon work on one agent. It is advisory: the
        lifecycle transitions and the unique instance constraints stay authoritative.
        """

        return record_lock_key(self._meta.label_lower, self.pk, "provisioning")

    def instance_recorded_by(self, kind: OperatorInstanceKind, name: str) -> Agent | None:
        """Return another agent that records the operator ``kind`` instance ``name``, or ``None``.

        Rows are read unscoped: which agent records an instance is a fact about every
        agent, not about the rows the current actor can see.
        """

        field = self._INSTANCE_FIELDS[kind]
        return type(self)._base_manager.filter(**{field: name}).exclude(pk=self.pk).first()

    def records_instance(self, kind: OperatorInstanceKind, name: str) -> bool:
        """Whether this agent records the operator ``kind`` instance ``name`` as its own."""

        # The declared kind-to-field mapping selects the instance column.
        return bool(name) and getattr(self, self._INSTANCE_FIELDS[kind]) == name

    def workspace_identity_inputs(self) -> dict[str, str]:
        """Return the workspace template inputs that identify this agent's workspace.

        The daemon derives the workspace name from them and records them on the
        workspace, so its report of an existing workspace can be checked against them.
        """

        return {"agent_name": self.name}

    def conflicting_instance_blocker(self, status: WorkspaceStatus, *, template_ref: str | None) -> str | None:
        """Return why the conflicting instance is not this agent's to adopt or destroy, or ``None``.

        ``status`` is the daemon's report of the workspace involved: the conflicting
        workspace itself, or — for a conflicting service — the workspace this agent
        records. ``template_ref`` is the daemon's ref for this agent's workspace
        template. A conflicting workspace must have been rendered from that template
        with this agent's identity inputs. Every service mounting the workspace counts
        toward the instance: no more may mount it than this agent's runtime renders,
        and a conflicting service must be one of them. No workspace or mounting
        service may be recorded by another agent, and none may differ from one this
        agent already records, which recording it would overwrite.

        Limit: the daemon reports no provenance for a service (no template, no inputs),
        so a service counts as this agent's only by mounting the workspace verified here.
        """

        if self.conflict_kind == OperatorInstanceKind.WORKSPACE:
            if template_ref is None or status.template != template_ref:
                return (
                    f"Workspace “{status.name}” was rendered from template “{status.template}”, "
                    f"not this agent's “{template_ref or 'none'}”."
                )
            for key, value in self.workspace_identity_inputs().items():
                recorded = status.inputs.get(key, "")
                if recorded != value:
                    return f"Workspace “{status.name}” was rendered with {key} “{recorded}”, not “{value}”."
        elif self.conflict_name not in status.services:
            return f"Service “{self.conflict_name}” does not mount this agent's workspace “{status.name}”."
        renders = 1 if self.runtime_backend.renders_service else 0
        if len(status.services) > renders:
            return (
                f"Workspace “{status.name}” is mounted by {', '.join(status.services)}, "
                "more services than this agent's runtime renders."
            )
        instances = [(OperatorInstanceKind.SERVICE, service) for service in status.services]
        if self.conflict_kind == OperatorInstanceKind.WORKSPACE:
            instances.insert(0, (OperatorInstanceKind.WORKSPACE, status.name))
        for kind, name in instances:
            label = OperatorInstanceKind(kind).label.lower()
            # The declared kind-to-field mapping selects the column an adoption would overwrite.
            own = getattr(self, self._INSTANCE_FIELDS[kind])
            if own and own != name:
                return f"This agent already records {label} “{own}”, so it cannot also take over “{name}”."
            if other := self.instance_recorded_by(kind, name):
                return f"The operator {label} “{name}” is recorded by agent “{other.name}”."
        return None

    # --- Lifecycle transitions -------------------------------------------------

    @transition(
        lifecycle,
        source=[AgentLifecycle.DRAFT, AgentLifecycle.READY, AgentLifecycle.DEPROVISIONED],
        target=AgentLifecycle.PROVISIONING,
        on_success=save_state,
    )
    def mark_provisioning(self) -> None:
        """Enter the provision flow: lifecycle provisioning, run state reset to stopped.

        Not from ``PROVISIONING``: a second provision never runs over one under way.
        """

        self.runtime_status = cast(RuntimeStatus, RuntimeStatus.STOPPED)
        self.last_error = ""
        self.transition_fields = {"runtime_status", "last_error"}

    @transition(
        lifecycle,
        source=[AgentLifecycle.DRAFT, AgentLifecycle.READY, AgentLifecycle.DEPROVISIONED],
        target=AgentLifecycle.PROVISIONING,
        on_success=save_state,
    )
    def mark_adopting(self, *, workspace: str, service: str) -> None:
        """Record the verified conflicting instance as this agent's own and enter provisioning.

        One write records the workspace and service and clears the conflict, so no
        failure between them can forget the instance. The unique instance constraints
        refuse it when another agent records either.
        """

        self.workspace = workspace
        self.service = service
        self.conflict_kind = None
        self.conflict_name = ""
        self.runtime_status = cast(RuntimeStatus, RuntimeStatus.STOPPED)
        self.last_error = ""
        self.transition_fields = {
            "workspace",
            "service",
            "conflict_kind",
            "conflict_name",
            "runtime_status",
            "last_error",
        }

    @transition(
        lifecycle,
        source=AgentLifecycle.PROVISIONING,
        target=AgentLifecycle.PROVISIONING,
        on_success=save_state,
    )
    def mark_workspace_provisioned(self, *, workspace: str) -> None:
        """Record the workspace as soon as the operator creates it."""

        self.workspace = workspace
        self.last_error = ""
        self.transition_fields = {"workspace", "last_error"}

    @transition(
        lifecycle,
        source=AgentLifecycle.PROVISIONING,
        target=AgentLifecycle.PROVISIONING,
        on_success=save_state,
    )
    def mark_service_provisioned(self, *, service: str) -> None:
        """Record the service as soon as the operator creates it."""

        self.service = service
        self.last_error = ""
        self.transition_fields = {"service", "last_error"}

    @transition(
        lifecycle,
        source=AgentLifecycle.PROVISIONING,
        target=AgentLifecycle.PROVISIONING,
        on_success=save_state,
    )
    def mark_service_destroyed(self) -> None:
        """Forget the service as soon as the operator confirms it destroyed.

        A service recorded afterwards — usually under the same name — is then never
        mistaken for the destroyed one.
        """

        self.service = ""
        self.transition_fields = {"service"}

    @transition(
        lifecycle,
        source=AgentLifecycle.PROVISIONING,
        target=AgentLifecycle.READY,
        on_success=save_state,
    )
    def mark_provisioned(self, *, workspace: str, service: str = "") -> None:
        """Record the operator instance the provision flow rendered for this agent.

        The daemon owns the workspace/service lifecycle; the server-side provision
        flow renders them and calls this to persist the resulting instance names, mark
        the lifecycle ``READY`` and the run state ``RUNNING``. Clears any prior error.
        ``service`` is optional — a workspace-only agent renders no service.
        """

        self.workspace = workspace
        self.service = service
        self.runtime_status = cast(RuntimeStatus, RuntimeStatus.RUNNING)
        self.last_error = ""
        self.transition_fields = {"workspace", "service", "runtime_status", "last_error"}

    @transition(
        lifecycle,
        source=[AgentLifecycle.DRAFT, AgentLifecycle.DEPROVISIONING, AgentLifecycle.DEPROVISIONED],
        target=AgentLifecycle.DEPROVISIONED,
        on_success=save_state,
    )
    def mark_deprovisioned(self) -> None:
        """Clear the operator instance after teardown: lifecycle deprovisioned, run state stopped.

        A completed teardown also resolves the recorded conflicting instance: it was
        either destroyed as this agent's own or left in place as not this agent's.
        """

        self.workspace = ""
        self.service = ""
        self.runtime_status = cast(RuntimeStatus, RuntimeStatus.STOPPED)
        self.last_error = ""
        self.conflict_kind = None
        self.conflict_name = ""
        self.transition_fields = {
            "workspace",
            "service",
            "runtime_status",
            "last_error",
            "conflict_kind",
            "conflict_name",
        }

    @transition(
        lifecycle,
        source=[
            AgentLifecycle.DRAFT,
            AgentLifecycle.PROVISIONING,
            AgentLifecycle.READY,
            AgentLifecycle.DEPROVISIONING,
            AgentLifecycle.DEPROVISIONED,
        ],
        target=AgentLifecycle.DEPROVISIONING,
        on_success=save_state,
    )
    def mark_deprovisioning(self, *, workspace: str = "", service: str = "") -> None:
        """Mark the agent as tearing down through the operator teardown flow.

        ``workspace``/``service`` record a verified conflicting instance as this agent's
        own in this same write — clearing the conflict, under the unique instance
        constraints — so the teardown only ever destroys instances this agent records.
        """

        self.last_error = ""
        transition_fields = {"last_error"}
        if workspace or service:
            self.workspace = workspace or self.workspace
            self.service = service or self.service
            self.conflict_kind = None
            self.conflict_name = ""
            transition_fields.update({"workspace", "service", "conflict_kind", "conflict_name"})
        self.transition_fields = transition_fields

    def mark_provision_failed(
        self,
        message: str,
        *,
        destroyed: Mapping[OperatorInstanceKind, str] | None = None,
        conflict_kind: OperatorInstanceKind | None = None,
        conflict_name: str = "",
    ) -> None:
        """Record a failed operation: run state ``ERROR`` (the red dot), reason kept.

        The failure lands on the run-state axis: ``last_error`` holds the reason and the
        dot turns red. ``destroyed`` maps each instance kind to the name the failed
        operation confirmed gone; a recorded name is blanked only while it is still
        that name, so the row never points at a torn-down instance and never forgets
        one recorded later or whose destroy did not succeed.
        ``conflict_kind``/``conflict_name`` record the conflicting instance the daemon
        reported; without them a recorded conflict is kept. Only the fields this
        changes are written. The lifecycle then follows the workspace, never stranding
        mid-flow: an agent left holding a workspace is still provisioned (``READY``),
        one holding none is a clean ``DRAFT`` retry. This deliberately bypasses the
        declared lifecycle graph because the target is data-dependent recovery state,
        not a user-visible lifecycle action.
        """

        transition_fields = {"runtime_status", "last_error"}
        for kind, name in (destroyed or {}).items():
            if name and self.records_instance(kind, name):
                field = self._INSTANCE_FIELDS[kind]
                setattr(self, field, "")
                transition_fields.add(field)
        if conflict_kind is not None:
            self.conflict_kind = conflict_kind
            self.conflict_name = conflict_name
            transition_fields.update({"conflict_kind", "conflict_name"})
        self.runtime_status = cast(RuntimeStatus, RuntimeStatus.ERROR)
        self.last_error = message[:2000]
        self.transition_fields = transition_fields
        self.lifecycle_transitions.force_state(
            self,
            cast(AgentLifecycle, AgentLifecycle.READY if self.workspace else AgentLifecycle.DRAFT),
            reason="agent provision failure reconciles lifecycle from persisted operator instance names",
        )

    def provision_workspace_inputs(self) -> dict[str, str]:
        """Resolve the ``agent-default`` workspace template inputs from this agent.

        The structured fields (name, instructions, MCP servers) are the source of
        truth, so they win over any same-named key in ``workspace_inputs`` (which
        carries template-specific extras only). All values are stringified — Copier
        and the daemon take string answers.
        """

        structured = {
            **self.workspace_identity_inputs(),
            "instructions": self.instructions,
            "mcp_json": json.dumps(self.mcp_config(), separators=(",", ":")),
        }
        merged = {**(self.workspace_inputs or {}), **structured}
        return {key: str(value) for key, value in merged.items()}

    _SERVICE_ENV_INDENT = "      "
    """Indent for spliced ``env:`` lines — must match the service templates' ``env:`` block."""

    def provision_service_inputs(self) -> dict[str, str]:
        """Resolve the structured service-template inputs from this agent.

        Carries the runtime model handle plus the runtime-owned auth env block. The
        secret *value* never appears here — only operator ``${secret.…}`` placeholders;
        the value is synced server-side. The runtime (not the provider) owns how the
        credential becomes env, because the same token feeds different env vars in
        different runtimes. ``service_inputs`` supplies template-specific extras
        (``permission_mode`` etc.) and loses to the structured keys.
        """

        structured: dict[str, str] = {}
        runtime = self.runtime_backend
        model: Any = self.model
        if model is not None:
            structured["model"] = runtime.model_handle(model)
        # Advertise auth only when the runtime renders a service and there is a usable secret
        # to sync — otherwise the rendered service would reference a ${secret.<name>} the
        # operator never gets, and a workspace-only runtime has no service container to read
        # it. This must agree with the readiness gate and the secret sync in the provision
        # flow (both also keyed on ``renders_service``).
        if runtime.renders_service and model is not None and self.inference_secret():
            credential = self.inference_credential_for_runtime()
            if credential is None:
                raise ValueError("Inference auth requires a credential.")
            structured["auth_env"] = self._service_env_lines(
                runtime.auth_env(
                    backend=model.provider.backend, credential=credential, secret_name=self.inference_secret_name(),
                )
            )
        # The MCP authorizations ride the container env too: one ``${secret.<name>}`` line per
        # credentialed server (the operator resolves it), which the service template renders
        # under the service env and ``.mcp.json`` reads via ``${ANGEE_MCP_AUTHORIZATION_<…>}``.
        mcp_env = {
            self.mcp_authorization_env(server): operator_secret_ref(secret_name)
            for server, secret_name in self._addressable_mcp_servers()
            if secret_name
        }
        if mcp_env:
            structured["mcp_env"] = self._service_env_lines(mcp_env)
        merged = {**(self.service_inputs or {}), **structured}
        return {key: str(value) for key, value in merged.items()}

    @classmethod
    def _service_env_lines(cls, env: Mapping[str, str]) -> str:
        """Return YAML ``env:`` lines a service template splices verbatim with ``| safe``.

        The provision answer channel is string-only, so the env block is rendered to
        text here (not a structured list the template loops). ``json.dumps`` double-quotes
        each value, and the shared indent must match the template's ``env:`` nesting.
        """

        return "\n".join(f"{cls._SERVICE_ENV_INDENT}{name}: {json.dumps(value)}" for name, value in env.items())

    def readable_model_handle(self, actor: Any) -> str:
        """Return the selected model handle when ``actor`` may read that model.

        Chat surfaces read the model through the actor's scope; without an actor
        no model is read. Only the service's own provisioning renders the selected
        model structurally.
        """

        return type(self).objects.readable_model_handles((self,), actor=actor).get(self.pk, "")

    def mcp_config(self) -> dict[str, Any]:
        """Return the ``.mcp.json`` document for this agent's reachable MCP servers.

        Each server renders its own entry (:meth:`MCPServer.config_entry`); this supplies
        the authorization env var (:meth:`mcp_authorization_env`) for a credentialed server
        and skips servers that aren't addressable. The header expands that env var, which
        the service env sets from the operator secret (:meth:`provision_service_inputs`) —
        the value rides the container env, never the file or the browser. See :meth:`mcp_secrets`.
        """

        servers = {
            server.name: server.config_entry(self.mcp_authorization_env(server) if secret_name else None)
            for server, secret_name in self._addressable_mcp_servers()
        }
        return {"mcpServers": servers}

    def _addressable_mcp_servers(self) -> Iterator[tuple[MCPServer, str]]:
        """Yield ``(server, secret_name)`` for each addressable MCP server, in row order.

        The single owner of "which servers this agent exposes, and the operator secret
        name each credentialed one uses" — so the rendered ``.mcp.json`` header
        (:meth:`mcp_config`) and the value synced under it (:meth:`mcp_secrets`) can't
        drift. ``secret_name`` is ``""`` for an uncredentialed server.
        """

        if self.runtime_backend.native_read_tools_only:
            return
        for server in self.mcp_servers.select_related("credential"):
            if not server.is_addressable:
                continue
            yield server, (self.mcp_secret_name(server) if server.credential_id else "")

    def mcp_secret_name(self, server: MCPServer) -> str:
        """Return the operator secret name holding one MCP server's authorization for this agent.

        Stable and scoped to the agent + server credential: the service env references it
        (``${secret.<name>}`` → the authorization env var) and the provision flow syncs the
        agent's authorization (:meth:`mcp_secrets`) under it (the value never appears in the
        file or the browser).
        """

        return f"agent-{self.sqid}-mcp-{server.require_credential().sqid}"

    def mcp_authorization_env(self, server: MCPServer) -> str:
        """Return the container env var carrying one MCP server's ``Authorization`` value for this agent.

        The rendered ``.mcp.json`` header reads it via the agent runtime's ``${VAR}``
        expansion; the service env sets it from the operator secret (:meth:`mcp_secret_name`),
        which the operator resolves into the container env. Keyed by the server credential so
        the env name and the ``.mcp.json`` reference can't drift, and unique per server in the
        agent's container. The sqid segment is upper-cased so the env name is portable across
        container runtimes/shells that reject or fold lowercase env names.
        """

        return f"ANGEE_MCP_AUTHORIZATION_{server.require_credential().sqid.upper()}"

    def mcp_secrets(self) -> dict[str, str]:
        """Return ``{secret_name: authorization}`` for every credentialed MCP server.

        The value is the whole ``Authorization`` header this agent presents to the server
        (:meth:`MCPServer.authorization_for`), the same one the in-process transport sends:
        a per-agent derived bearer for an internal, platform-verified server, or the
        credential's own authorization for an external one. Server-side only — the provision
        flow pushes these to the operator secret store so each server's ``${secret.<name>}``
        header resolves in the container; the raw internal-server secret never reaches a container.
        """

        secrets: dict[str, str] = {}
        for server, secret_name in self._addressable_mcp_servers():
            if not secret_name:
                continue
            secrets[secret_name] = server.authorization_for(self)
        return secrets

    def inference_secret_name(self) -> str:
        """Return the operator secret name holding this agent's inference token.

        Stable and agent-scoped — the provision inputs reference it and the
        (server-side) secret sync writes the credential value under it.
        """

        return f"agent-{self.sqid}-inference"

    def inference_secret(self) -> str:
        """Return the inference credential's secret value (API key or OAuth token), or ``""``.

        Server-side only — the value is pushed to the operator secret store under
        ``inference_secret_name()`` and never returned to the browser. An OAuth token
        near expiry is renewed first (:meth:`integrate.Credential.ensure_fresh`) so the value
        frozen into the provisioned service has its full lifetime ahead of it.
        """

        credential = self.inference_credential_for_runtime()
        if credential is None:
            return ""
        credential.ensure_fresh()
        return str(credential.secret_value())

    def provision_inference_secret(self) -> str:
        """Return the runtime-shaped inference secret payload synced to the operator store.

        The value the provision flow stores under :meth:`inference_secret_name`, that the
        service's ``${secret.<name>}`` auth placeholder resolves to in the container: the
        raw credential secret for most runtimes, or a runtime-built payload (OpenCode's
        base64 ``auth.json`` for an OAuth credential — see
        :meth:`~angee.agents.runtimes.AgentRuntime.auth_secret_value`). ``""`` when there is
        no credential to sync. Readiness still gates on :meth:`inference_secret` (the raw
        token), so an empty credential is refused before this richer payload is built.
        A runtime that renders no service has no container to consume the secret, so nothing
        is synced (kept in step with :meth:`provision_service_inputs`' auth-env block).
        """

        runtime = self.runtime_backend
        if not runtime.renders_service:
            return ""
        credential = self.inference_credential_for_runtime()
        if credential is None:
            return ""
        credential.ensure_fresh()
        return runtime.auth_secret_value(credential)

    def inference_credential_ready(self) -> bool:
        """Whether this agent can be provisioned with working inference auth.

        A model-less agent needs no inference credential, so it is always ready. A
        credential-less backend is ready only for an in-process runtime, where its default
        endpoint reaches the host directly. Every attached credential must yield a usable
        secret, and a service-rendering runtime must be able to consume its kind, so an
        unworkable pairing is refused here rather than degrading silently at run time.
        """

        if self.model_id is None:
            return True
        credential = self.inference_credential_for_runtime()
        runtime = self.runtime_backend
        if credential is None:
            model: Any = self.model
            return not model.provider.backend.requires_credential and not runtime.renders_service
        if not self.inference_secret():
            return False
        return not runtime.renders_service or runtime.supports_credential(credential)

    def inference_model(self, model: InferenceModel | None = None) -> AbstractAsyncContextManager[Model]:
        """Bind the selected model through its native provider and deployment policy."""

        model = model if model is not None else self.model
        if model is None:
            raise ValueError("An in-process agent requires an inference model.")
        self.require_inference_deployment(model)
        return model.bind(credential=self.inference_credential_for_runtime(model))

    def infer(self, prompt: str, *, output_schema: Mapping[str, Any], timeout: float) -> InferenceResult:
        """Ask this agent's own model once for an object under ``output_schema``, with no session or tools.

        The request carries the agent's instructions as a static instruction part
        and the current date (:func:`~angee.agents.context.render_current_date`) as a
        dynamic one, its runtime's request settings and ``timeout`` in seconds, and
        its deployment is checked just before it is sent. ``PermissionDenied`` or
        ``InferenceModelUnavailable`` says the agent cannot use its model (none
        selected, a deployment that is not approved, an unusable credential or an
        unsupported request); otherwise this raises what :meth:`InferenceModel.infer` raises.
        """

        model = self.model
        if model is None:
            raise InferenceModelUnavailable("Select an inference model for this agent.")
        self.require_inference_deployment(model)
        settings = cast(ModelSettings, {**(self.runtime_backend.model_settings(model) or {}), "timeout": timeout})
        static = self.instructions.strip()
        instructions = [InstructionPart(static)] if static else []
        instructions.append(InstructionPart(render_current_date(), dynamic=True))
        try:
            return model.infer(
                [ModelRequest.user_text_prompt(prompt)], output_schema=output_schema, instructions=instructions,
                settings=settings, credential=self.inference_credential_for_runtime(model),
            )
        except IntegrationError as error:
            raise InferenceModelUnavailable("The agent's inference credential cannot be used.") from error
        except UserError as error:
            raise InferenceModelUnavailable("The agent's model does not support this request.") from error

    def inference_credential_for_runtime(self, model: InferenceModel | None = None) -> Any:
        """Use the agent override within its configured provider and the catalogue otherwise."""

        default = self.model
        model = model if model is not None else default
        if self.inference_credential_id is not None and (
            model is None or model.pk == self.model_id
            or (default is not None and model.provider_id == default.provider_id)
        ):
            return self.inference_credential
        return model.credential if model is not None else None


class SessionRecorderManager[RecorderT: SessionRecorder](IntegrationManager[RecorderT]):
    """Provision each person's own recorder."""

    def ensure_own(self, user: Any, backend_class: str) -> RecorderT:
        """Return ``user``'s recorder over their private upload drive, creating both at first use.

        Creating integrations and choosing a storage backend are administrator
        rights. This narrow verb lends them for one private drive and one
        recorder that reads only that drive. The drive's slug names the pair, so
        the database keeps repeated and concurrent calls to one of each.
        """

        if not user.is_person:
            raise PermissionDenied("Importing conversations requires a person's account.")
        selector = cast("ImplClassField[Any]", self.model._meta.get_field("backend_class"))
        if not selector.has_key(backend_class) or not selector.resolve_class(backend_class).suffixes:
            raise ValidationError({"backend_class": "Choose an available session recorder."})
        slug = f"sessions-{backend_class.replace('_', '-')}-{public_id_for(type(user), user.pk)}"
        drives = apps.get_model("storage", "Drive")
        with system_context(reason="agents.recorder.ensure"):
            existing = self.filter(drive__slug=slug, owner_id=user.pk, backend_class=backend_class).first()
            if existing is not None:
                return existing
            default = drives.objects.configured_default()
            if default is None:
                raise ValidationError({"drive": "Configure a default storage drive before importing conversations."})
            source = self.build(backend_class=backend_class)
            label = f"{source.get_backend_class_impl().display_label()} sessions"
            try:
                with transaction.atomic():
                    drive = drives.objects.create(
                        backend_id=default.backend_id, slug=slug, name=label, prefix=f"drives/{slug}",
                        owner_id=user.pk, created_by_id=user.pk,
                    )
                    recorder = self.create(
                        vendor_id=source.vendor_id, owner_id=user.pk, created_by_id=user.pk, display_name=label,
                        backend_class=backend_class, drive_id=drive.pk, lifecycle=IntegrationLifecycle.DISCONNECTED,
                    )
                    recorder.connect()
            except IntegrityError:
                existing = self.filter(drive__slug=slug, owner_id=user.pk, backend_class=backend_class).first()
                if existing is None:
                    raise ValidationError({"drive": "The upload drive's name is already in use."}) from None
                return existing
            return recorder


class SessionRecorder(Bridge, inherits="integrate.Integration"):
    """Imports the conversations another tool recorded, from the files of one storage drive.

    The drive is filled by storage's own means: an upload, a Mount or a move.
    Every conversation belongs to the recorder's owner, who must be able to read
    the drive.
    """

    integration_create_mode: ClassVar[IntegrationCreateMode | None] = IntegrationCreateMode.FORM

    backend_class = ImplClassField(RecorderBackend, create_only=True)
    drive = models.ForeignKey("storage.Drive", on_delete=models.PROTECT, related_name="session_recorders")
    forgotten_sessions = models.JSONField(default=list, blank=True, editable=False)
    """External ids of conversations a person deleted. Their source files must not bring them back."""

    objects = SessionRecorderManager()

    class Meta:
        """Compose a native integration child with inherited access and lifecycle."""

        abstract = True
        verbose_name = "session recorder"
        rebac_resource_type = "agents/session_recorder"

    def sync_owner(self) -> Any:
        """Return the live owner whose storage access reads the drive and who keeps the conversations."""

        owner = self.owner
        if owner is None or not owner.is_active:
            raise PermissionDenied("Importing conversations requires an active recorder owner.")
        return owner

    def test_connection(self) -> str:
        """Check that the owner can read the drive."""

        with system_context(reason="agents.recorder.test"):
            drive, owner = self.drive, self.sync_owner()
        if not drive.with_actor(owner).has_access("read"):
            raise ValidationError({"drive": "The recorder's owner cannot read this drive."})
        return f"Reading {drive}."

    def sync(self) -> int | SyncDispatch:
        """Refuse a cycle without an owner before any file is opened."""

        self.sync_owner()
        return super().sync()

    def reimport(self) -> bool:
        """Read every file again and rebuild what it holds; return whether an import was queued now.

        A running import finishes first, and the next one starts the new pass.
        """

        streams = apps.get_model("integrate", "SyncStream").objects
        for stream in streams.current_for_bridge(self):
            streams.request_resync(stream)
        return self.request_sync()

    def refused_files(self) -> list[tuple[str, str]]:
        """Name the files the last import refused, each with its reason; a file the reader cannot see has no name."""

        refusals = [
            (str(failure.details.get("external_key", "")).partition("/")[0], str(failure.details.get("message", "")))
            for stream in self._open_sync_epochs
            for failure in stream.sync_failures(open_only=True)
        ]
        files = instances_from_public_ids(apps.get_model("storage", "File"), {key for key, _ in refusals})
        return [(files[key].filename if key in files else "", message) for key, message in refusals]

    def forget_session(self, external_id: str) -> None:
        """Keep a deleted conversation from returning with the next read of its file."""

        with system_context(reason="agents.recorder.forget"), transaction.atomic():
            row = type(self)._base_manager.select_for_update(of=("self",)).filter(pk=self.pk).first()
            if row is not None and external_id not in row.forgotten_sessions:
                row.forgotten_sessions = [*row.forgotten_sessions, external_id]
                row.save(update_fields=["forgotten_sessions", "updated_at"])


class _TranscriptBaseQuerySet[RowT: models.Model](ClosedUpdateQuerySet[RowT], AngeeUnscopedQuerySet[RowT]):
    """Keep Django relation and collector paths with generic transcript edits closed."""


_TranscriptBaseManager = AngeeUnscopedManager.from_queryset(_TranscriptBaseQuerySet)


def _matches_retained_context(record: AgentSession | AgentTurn, context: Mapping[str, Any]) -> bool:
    """Compare decoded JSON after the owning model has authorized the caller."""

    retained = (
        type(record)._base_manager.using(record._state.db)
        .filter(pk=record.pk).values_list("context", flat=True).first()
    )
    return retained == context


class AgentSessionQuerySet[SessionT: AgentSession](ClosedUpdateQuerySet[SessionT], AngeeHistoryQuerySet[SessionT]):
    """Keep conversation history with lifecycle writes restricted to the session owner."""


_AgentSessionManagerBase = AngeeHistoryManager.from_queryset(AgentSessionQuerySet)


INGEST_REASON = "agents.session.ingest"
HISTORY_MATCH_WINDOW = timedelta(seconds=2)
"""How far apart a prompt history and a transcript may date the same prompt."""


sweep_logger = logging.getLogger("angee.agents.sweep")
_CYCLES: dict[str, tuple[int, int | None]] = {"expired": (0, None), "sent": (0, None)}
"""Last visited and frozen upper pk per phase. The control task lock serializes this process's cycles."""


class AgentSessionManager[SessionT: AgentSession](_AgentSessionManagerBase[SessionT]):
    """Create conversations under the caller's native REBAC create gate."""

    def sweep_turns(self) -> dict[str, int]:
        """Expire abandoned claims and independently repair overdue heads."""
        counts: dict[str, int] = {}
        with system_context(reason="agents.session.sweep"):
            turns = self.model.turn_model()._base_manager
            earlier = turns.filter(
                session_id=models.OuterRef("session_id"),
                status=TurnStatus.PENDING,
                index__lt=models.OuterRef("index"),
            )
            active = turns.filter(session_id=models.OuterRef("session_id"), status__in=ACTIVE_TURN_STATUSES)
            heads = turns.filter(
                AgentTurn.dispatch_due_q(),
                ~models.Exists(earlier),
                ~models.Exists(active),
                status=TurnStatus.PENDING,
            ).exclude(session__status=SessionStatus.CLOSED)
            phases: tuple[tuple[str, models.QuerySet[Any], Callable[[SessionT, int], bool]], ...] = (
                ("expired", turns.filter(AgentTurn.expired_q()), lambda session, pk: session.expire_turn(pk)),
                ("sent", heads, lambda session, pk: session._reconcile_queue(resend=True)),
            )
            for name, candidates, visit in phases:
                try:
                    counts[name] = self._phase(name, candidates, visit)
                except Exception as error:
                    sweep_logger.exception("Agent turn sweep phase %s failed.", name)
                    if isinstance(error, InterfaceError) or (
                        isinstance(error, DatabaseError) and is_connection_lost(error)
                    ):
                        connection.close()
                        break
        return counts

    def _page(self, name: str, candidates: models.QuerySet[Any]) -> list[tuple[int, int]]:
        """Freeze the cycle's end so continuous arrivals cannot starve a skipped row."""
        cursor, upper = _CYCLES[name]
        with transaction.atomic(), database_timeout(TURN_SWEEP_STATEMENT_TIMEOUT), transaction.atomic():
            if upper is None:
                upper = candidates.aggregate(top=models.Max("pk"))["top"]
                if upper is None:
                    return []
                cursor = 0
            page = list(
                candidates.filter(pk__gt=cursor, pk__lte=upper)
                .order_by("pk")
                .values_list("pk", "session_id")[:TURN_SWEEP_PAGE]
            )
        _CYCLES[name] = (cursor, upper) if page else (0, None)
        return page

    def _phase(
        self,
        name: str,
        candidates: models.QuerySet[Any],
        visit: Callable[[SessionT, int], bool],
    ) -> int:
        """Give each candidate a short transaction and share the phase budget with its effects."""
        started = monotonic()
        end = started + TURN_SWEEP_PHASE_SECONDS
        visited = done = busy = failed = 0
        complete = False
        cursor = _CYCLES[name][0]
        with bounded_effects(end) as effects, statement_deadline(end):
            try:
                while monotonic() < end and (page := self._page(name, candidates)):
                    for pk, session_id in page:
                        if monotonic() >= end:
                            break
                        cursor = pk
                        visited += 1
                        try:
                            with (
                                atomic_with_lock_timeout(RECOVERY_LOCK_TIMEOUT),
                                database_timeout(
                                    min(TURN_SWEEP_STATEMENT_TIMEOUT, timedelta(seconds=max(0.001, end - monotonic())))
                                ),
                                transaction.atomic(),
                            ):
                                session = (
                                    self.model.system_queryset()
                                    .filter(pk=session_id)
                                    .lock_if_supported(
                                        skip_locked=True,
                                    )
                                    .first()
                                )
                                changed = session is not None and visit(session, pk)
                            done += changed
                            busy += not changed
                        except StatementDeadlineExceeded, InterfaceError:
                            raise
                        except OperationalError as error:
                            if is_connection_lost(error):
                                raise
                            if is_lock_timeout(error):
                                busy += 1
                            else:
                                failed += 1
                                sweep_logger.warning("Agent turn sweep %s skipped turn %s.", name, pk, exc_info=True)
                    _CYCLES[name] = (cursor, _CYCLES[name][1])
                complete = _CYCLES[name][1] is None
            except StatementDeadlineExceeded:
                pass
            except Exception:
                failed += 1
                raise
            finally:
                upper = _CYCLES[name][1]
                if upper is not None:
                    _CYCLES[name] = (cursor, upper)
                now = monotonic()
                sweep_logger.info(
                    "Agent turn sweep %s",
                    name,
                    extra=dict(
                        phase=name,
                        visited=visited,
                        done=done,
                        busy=busy,
                        failed=failed,
                        deadline_hit=now >= end,
                        effects_skipped=effects.skipped,
                        cursor=_CYCLES[name][0],
                        upper=upper,
                        cycle_complete=complete,
                        duration=now - started,
                    ),
                )
        return done

    def post_to_specialist(
        self, *, user: Any, agent_id: str, text: str, idempotency_key: str, session_id: str | None = None,
    ) -> AgentTurn:
        """Queue a specialist turn once for this actor and message key, optionally continuing their session."""

        agent = apps.get_model("agents", "Agent").objects.specialist_for_user(
            user, agent_id, reconnecting=session_id is not None,
        )
        turn_model = self.model.turn_model()
        with actor_context(user), changeset(fresh=True), transaction.atomic():
            session = None
            if session_id is not None:
                session = self.with_actor(user).with_action('comment').filter(
                    agent_id=agent.pk, user_id=user.pk,
                ).from_public_id(session_id)
                if session is None:
                    raise PermissionDenied("The conversation is unavailable.")
            existing = changeset_model().objects.claim_created(
                f"agents.message:{user.pk}",
                idempotency_key,
                values={"agent": agent_id, "session": session_id, "text": text},
                model=turn_model,
                unavailable=ValidationError({"idempotency_key": "The submitted turn is unavailable."}),
            )
            if existing is not None:
                existing.require_author(user)
                return existing

            if session is None:
                session = self.start(agent, user=user, context={}, actor=user)
            turn = session.post(text, actor=user)
            require_changeset().record_created(turn)
            return turn

    def specialist_result(
        self, *, user: Any, session_id: str, turn_id: str, offset: int, reference_offset: int,
    ) -> AgentResultPage:
        """Read the exact addressed turn through the caller's transcript scope."""

        session = self.with_actor(user).from_public_id(session_id)
        if session is None:
            raise PermissionDenied("The conversation or turn is unavailable.")
        turn = session.turns.with_actor(user).from_public_id(turn_id)
        if turn is None:
            raise PermissionDenied("The conversation or turn is unavailable.")
        return turn.public_result(user, offset=offset, reference_offset=reference_offset)

    def current_ids_for_agents(self, agents: Iterable[Agent], *, actor: Any = None) -> dict[Any, str]:
        """Return each admitted in-process agent's latest session the caller can resume."""

        actor = to_subject_ref(actor) if actor is not None else current_actor()
        if actor_user_id(actor) is None:
            return {}
        rows = (
            self.with_actor(actor).with_action('comment')
            .filter(agent_id__in=[agent.pk for agent in agents if agent.runs_in_process])
            .exclude(status=SessionStatus.CLOSED)
            .first_per_group("agent_id", order_by=("-updated_at", "-pk"), limit=1)
            .values_list("agent_id", "pk")
        )
        return {agent_id: public_id_for(self.model, pk) for agent_id, pk in rows}

    def current_id_for_agent(self, agent: Agent) -> str | None:
        """Return this actor's latest open session's public ID, if there is one."""

        return self.current_ids_for_agents((agent,)).get(agent.pk)

    def start(self, agent: Any, *, user: Any, context: Mapping[str, Any], actor: Any = None) -> Any:
        """Start an idle conversation with a callable, running in-process agent.

        The admission lock orders starts with teardown's session scan. Native
        ``no_key`` keeps this lifecycle barrier while allowing unrelated inserts
        referencing the agent, including tool/server selections.
        """

        actor = actor or instance_actor(agent)
        with transaction.atomic():
            # Serialize lifecycle updates while permitting unrelated FK inserts.
            locked = type(agent).system_queryset().lock_if_supported(no_key=True).get(pk=agent.pk)
            session = self.model(agent=locked, user=user)
            session.require_access("create", actor)
            blocker = locked.chat_blocker()
            if blocker:
                raise ValidationError({"agent": blocker})
            session.context = admitted_view_context(locked, context)
            # The proposed-row rule authorizes this specific edge. Starting a
            # session does not also grant write access to the Agent definition.
            session.sudo(reason="agents.session.start").save(force_insert=True)
            session.unsudo()
            with system_context(reason="agents.session.initial_access"):
                if user is not None:
                    session.system_grant_record_access("commenter", user)
                # The open session derives execution from its agent. This grant
                # can preserve inspection and the in-flight final batch after Close.
                session.system_grant_record_access("viewer", locked.principal_subject())
            return session

    def release(self, *, close: Collection[int] = (), stop: Collection[int] = ()) -> None:
        """Lock all affected open sessions in pk order, then close or stop and reconcile survivors once."""

        turns = self.model.turn_model()._base_manager
        closing = set(close)
        with system_context(reason="agents.session.release"), transaction.atomic():
            stopping = set(
                turns.filter(pk__in=stop, status__in=OPEN_TURN_STATUSES)
                .exclude(session_id__in=closing)
                .values_list("session_id", flat=True)
            )
            affected = (
                self.model.system_queryset().filter(pk__in=closing | stopping).exclude(status=SessionStatus.CLOSED)
            )
            with self.model.status_transitions.lock_rows(affected) as sessions:
                for session in sessions:
                    if session.pk in closing:
                        session._close_locked()
                    else:
                        with system_context(reason="agents.session.cancel_turn"):
                            selected = session.turns.system_context(reason="agents.session.cancel_turn")
                            session._stop_locked(selected.filter(pk__in=stop))
                for session in sessions:
                    if session.pk not in closing:
                        session._reconcile_queue()

    def close_for_agent_as_system(self, agent: Any) -> None:
        """Close an agent's sessions as part of its authorized in-process teardown."""

        with system_context(reason="agents.session.deprovision"):
            self.release(close=self.model.system_queryset().filter(agent=agent).values_list("pk", flat=True))

    def ingest(self, recorder: SessionRecorder, sessions: Iterable[RecordedSession], *, generation: int = 0) -> int:
        """Store recorded conversations; return how many changed.

        Conversations match by the recorder's external ids and turns by theirs.
        A turn whose journal grew takes the new updates. Within one pass over the
        files (``generation``) nothing stored is removed or rewritten: a truncated
        or rewritten source only adds what is new. A later pass rebuilds each
        conversation once from its files. One a person deleted stays deleted.
        """

        with system_context(reason=INGEST_REASON), transaction.atomic():
            return sum(
                self._ingest_one(recorder, recorded, generation)
                for recorded in self._news(recorder, sessions, generation)
            )

    def _news(
        self, recorder: SessionRecorder, sessions: Iterable[RecordedSession], generation: int,
    ) -> Iterator[RecordedSession]:
        """Drop the conversations of a prompt history whose last prompt is no later than the last turn stored.

        A session can hold a subagent's place with no turn yet, so turns are compared, not its activity.
        A history names every session ever held and gains a line with each prompt,
        so its unchanged majority is settled by one read per batch.
        """

        remaining = iter(sessions)
        while batch := list(islice(remaining, 500)):
            known = {
                external_id: latest
                for external_id, latest, oldest_pass in self.filter(
                    recorder_id=recorder.pk, external_id__in=[item.external_id for item in batch if item.prompts_only],
                ).values_list(
                    "external_id", models.Max("turns__started_at"), models.Min("turns__source_generation"),
                )
                if oldest_pass is not None and oldest_pass >= generation
            }
            for item in batch:
                stored = known.get(item.external_id)
                if stored is None or item.last_activity_at is None or stored < item.last_activity_at:
                    yield item

    def _recorded(self, recorder: SessionRecorder, external_id: str) -> SessionT | None:
        """Lock one stored conversation; refuse one kept for a previous owner of the recorder."""

        rows = self.filter(recorder_id=recorder.pk, external_id=external_id)
        session = rows.lock_if_supported().first()
        if session is not None and session.user_id != recorder.owner_id:
            raise SemanticError(
                "session_owner_changed",
                details={"message": "This conversation belongs to the recorder's former owner."},
            )
        return session

    def _record(self, recorder: SessionRecorder, external_id: str, **fields: Any) -> SessionT | None:
        """Create a conversation unless a person deleted it.

        Read the deletions after the row lookup: a deletion that lookup waited for has committed.
        """

        forgotten = (
            type(recorder)._base_manager.filter(pk=recorder.pk).values_list("forgotten_sessions", flat=True).get()
        )
        if external_id in forgotten:
            return None
        session = self.model(
            recorder_id=recorder.pk, user_id=recorder.owner_id, external_id=external_id,
            status=SessionStatus.CLOSED, **fields,
        )
        session.save(force_insert=True)
        return session

    def _ingest_one(self, recorder: SessionRecorder, recorded: RecordedSession, generation: int) -> bool:
        session = self._recorded(recorder, recorded.external_id)
        created = session is None
        if session is None:
            if not recorded.turns:
                return False
            parent = None
            if recorded.parent_external_id:
                # A subagent's file can be read before its parent's: hold the parent's place.
                parent = self._recorded(recorder, recorded.parent_external_id) or self._record(
                    recorder, recorded.parent_external_id,
                    workspace_path=recorded_text(recorded.workspace_path)[:1024],
                    started_at=recorded.started_at, last_activity_at=recorded.last_activity_at,
                )
                if parent is None:
                    return False
            session = self._record(recorder, recorded.external_id, parent=parent)
            if session is None:
                return False
        elif recorded.prompts_only and session.turns.exclude(kind=TurnKind.PROMPT).exists():
            return False
        turns_changed = session._ingest_turns(recorded.turns, generation)
        return session._describe_recording(recorded, usage=turns_changed) or turns_changed or created


class AgentSession(ImmutableFieldsMixin, AuditMixin, AngeeDataModel, concrete=True):
    """Runtime-neutral conversation with one execution slot and an ordered queue.

    The sweep repairs lost deliveries and ends abandoned claims without
    ever running the same turn twice. Stop holds the slot until acknowledgement
    or committed expiry. Close also cancels the waiting queue.
    Delete authority derives from the agent, independently of the session's user.
    """

    sqid_prefix = "ase_"
    # The user is the session's owner: an account merge moves it to the account kept (merge_contract).
    immutable_write_reasons = {"user_id": ("delete.retain", "merge")}
    immutable_fields = ("agent_id", "user_id", "recorder_id", "external_id", "parent_id")
    merge_contract_references = frozenset({"user"})
    # Who started and last wrote the session are its audit receipts.
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = dict.fromkeys(("created_by", "updated_by"), MergePolicy.KEEP)
    rebac_grantable = {'viewer': 'share', 'commenter': 'share'}
    agent: models.ForeignKey[Any, Any] = models.ForeignKey(
        "agents.Agent", on_delete=models.CASCADE, null=True, blank=True, related_name="sessions",
    )
    """The agent that answers. ``None`` for a conversation a recorder imported, which only its files extend."""
    recorder = models.ForeignKey(
        "agents.SessionRecorder", on_delete=models.CASCADE, null=True, blank=True, editable=False,
        related_name="sessions",
    )
    external_id = models.CharField(max_length=255, blank=True, default="", db_default="", editable=False)
    """The conversation's identity in the tool that recorded it."""
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, editable=False, related_name="subsessions",
    )
    """The recorded conversation that started this one as a subagent."""
    started_at = models.DateTimeField(null=True, blank=True, editable=False)
    """When the recorded conversation began. ``created_at`` is when it was imported."""
    last_activity_at = models.DateTimeField(null=True, blank=True, editable=False)
    workspace_path = models.CharField(max_length=1024, blank=True, default="", db_default="", editable=False)
    """The directory the recorded tool worked in."""
    vcs_ref = models.CharField(max_length=255, blank=True, default="", db_default="", editable=False)
    # Creator attribution outlives participation and does not transfer.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=retained_set_null, related_name="+",
    )
    model_override = models.ForeignKey(
        "agents.InferenceModel", on_delete=models.PROTECT, null=True, blank=True, editable=False, related_name="+",
    )
    disabled_tools = models.ManyToManyField("agents.MCPTool", blank=True, editable=False, related_name="+")
    title = models.CharField(max_length=200, blank=True)
    context = models.JSONField(default=dict, blank=True)
    """The view from which this conversation was started, independent of its turns."""
    status = StateField(choices_enum=SessionStatus, default=SessionStatus.IDLE)
    replay_state = models.JSONField(default=list, blank=True)
    usage = models.JSONField(default=dict, blank=True)
    last_error = DiagnosticTextField(blank=True)

    status_transitions = StateTransitions(
        status,
        {
            SessionStatus.IDLE: [SessionStatus.IDLE, SessionStatus.RUNNING, SessionStatus.CLOSED, SessionStatus.ERROR],
            SessionStatus.RUNNING: [
                SessionStatus.RUNNING,
                SessionStatus.IDLE,
                SessionStatus.AWAITING_APPROVAL,
                SessionStatus.CLOSED,
                SessionStatus.ERROR,
            ],
            SessionStatus.AWAITING_APPROVAL: [
                SessionStatus.IDLE,
                SessionStatus.RUNNING,
                SessionStatus.CLOSED,
                SessionStatus.ERROR,
            ],
            SessionStatus.ERROR: [
                SessionStatus.ERROR,
                SessionStatus.IDLE,
                SessionStatus.RUNNING,
                SessionStatus.CLOSED,
            ],
        },
    )

    objects = AgentSessionManager()
    _angee_base: ClassVar[models.Manager[Self]] = _TranscriptBaseManager()

    @classmethod
    def merge_contract(cls, reference: Any, rows: models.QuerySet[Any], *, survivor: models.Model) -> None:
        """Hand a merged account's sessions to the account kept, as the session owner's write.

        Sessions close their collection to generic edits; this owner write
        still meets the ``user`` identity's admitted ``merge`` reason.
        """

        del reference
        cast("ClosedUpdateQuerySet[Any]", rows).owner_update(user=survivor, **auto_now_stamps(cls, timezone.now()))

    @classmethod
    def turn_model(cls) -> type[AgentTurn]:
        """Return this session's configured turn model, enforcing the execution contract."""

        model = cls._meta.get_field("turns").related_model
        if model is None or not issubclass(model, AgentTurn):
            raise ImproperlyConfigured(f"{cls._meta.label}.turns must target an AgentTurn model.")
        return model

    class Meta:
        """Django model options for persisted agent sessions."""

        abstract = True
        ordering = ("-updated_at", "sqid")
        rebac_resource_type = "agents/session"
        constraints = (
            models.CheckConstraint(
                condition=models.Q(agent__isnull=False, recorder__isnull=True, external_id="")
                | (models.Q(agent__isnull=True, recorder__isnull=False) & ~models.Q(external_id="")),
                name="agents_session_one_origin",
            ),
            # No verb that posts, claims, configures, shares or sweeps accepts a closed conversation.
            models.CheckConstraint(
                condition=models.Q(recorder__isnull=True) | models.Q(status=SessionStatus.CLOSED),
                name="agents_session_recorded_closed",
            ),
            models.UniqueConstraint(
                fields=("recorder", "external_id"), condition=models.Q(recorder__isnull=False),
                name="uniq_agents_session_recorder_external_id",
            ),
        )
        indexes = (
            models.Index(
                fields=("recorder", "-last_activity_at"), condition=models.Q(recorder__isnull=False),
                name="agents_session_recorded",
            ),
        )

    def __str__(self) -> str:
        """Return the session title or its agent name."""

        return self.title or (self.external_id if self.recorded else str(self.agent))

    @property
    def recorded(self) -> bool:
        """Whether a recorder imported this conversation, so no agent here can continue it."""

        return self.agent_id is None

    def _describe_recording(self, recorded: RecordedSession, *, usage: bool) -> bool:
        """Take the source's facts: its latest names, and the widest span of time seen."""

        values: dict[str, Any] = {
            "title": recorded.title or self.title or next((turn.prompt for turn in recorded.turns if turn.prompt), ""),
            "workspace_path": recorded.workspace_path or self.workspace_path,
            "vcs_ref": recorded.vcs_ref or self.vcs_ref,
        }
        for name, value in values.items():
            limit = cast("models.CharField[Any, Any]", self._meta.get_field(name)).max_length
            text = recorded_text(value)
            values[name] = (" ".join(text.split()) if name == "title" else text)[:limit]
        starts = [at for at in (self.started_at, recorded.started_at) if at is not None]
        ends = [at for at in (self.last_activity_at, recorded.last_activity_at) if at is not None]
        values |= {"started_at": min(starts, default=None), "last_activity_at": max(ends, default=None)}
        if usage:
            total: dict[str, int] = {}
            for counted in self.turns.values_list("usage", flat=True):
                for key, count in counted.items():
                    total[key] = total.get(key, 0) + count
            values["usage"] = total
        changed = [name for name, value in values.items() if getattr(self, name) != value]
        for name in changed:
            setattr(self, name, values[name])
        if changed:
            self.save(update_fields=[*changed, "updated_at"])
        return bool(changed)

    def _ingest_turns(self, turns: Sequence[RecordedTurn], generation: int) -> bool:
        """Extend stored turns and append new ones, under the session lock. Return whether anything changed.

        A turn an earlier pass wrote is replaced. One the source no longer tells,
        though it covers that time, was a misreading and goes; one from before or
        after what the source still holds stays.
        """

        incoming = {turn.external_id: turn for turn in turns}
        times = [turn.started_at for turn in turns if turn.started_at is not None]
        prompts: list[AgentTurn] = []
        misread: list[int] = []
        changed = rebuilding = False
        last = 0
        for stored in self.turns.order_by("index").iterator(chunk_size=50):
            last = stored.index
            turn = incoming.pop(stored.external_id, None)
            outdated = stored.source_generation < generation
            rebuilding = rebuilding or outdated
            if turn is not None:
                write = stored._replace_recording if outdated else stored._extend_recording
                changed = write(turn, generation) or changed
            elif stored.kind == TurnKind.PROMPT:
                prompts.append(stored)
            elif outdated and stored.started_at is not None and times and min(times) <= stored.started_at <= max(times):
                misread.append(stored.pk)
        if misread:
            self.turns.filter(pk__in=misread).delete()
            changed = True
        if not incoming:
            return changed
        # A prompt can be repeated word for word, so each turn replaces only the nearest entry it matches.
        unmatched = {stored.pk: stored for stored in prompts}
        for turn in incoming.values():
            matches = [stored for stored in unmatched.values() if stored._is_prompt_of(turn)]
            if matches:
                del unmatched[min(matches, key=lambda stored: stored._distance_to(turn)).pk]
        replaced = [stored.pk for stored in prompts if stored.pk not in unmatched]
        if replaced:
            self.turns.filter(pk__in=replaced).delete()
        model = self.turn_model()
        self.turns.bulk_create([
            model(
                session=self, index=index, external_id=turn.external_id, kind=turn.kind, prompt=turn.prompt,
                status=TurnStatus.COMPLETED, started_at=turn.started_at, updates=turn.updates, text=turn.text,
                usage=turn.usage, model_name=turn.model_name[:255], source_generation=generation,
            )
            for index, turn in enumerate(incoming.values(), last + 1)
        ], batch_size=20)
        if prompts or rebuilding:
            self._order_by_time()
        return True

    def _order_by_time(self) -> None:
        """Place new turns among those already stored: a history's prompts, or an earlier pass's turns.

        New indexes start after every stored one, so no intermediate state repeats an index.
        """

        rows = list(self.turns.order_by("index").only("pk", "index", "started_at"))
        earliest = datetime.min.replace(tzinfo=UTC)
        ordered = sorted(rows, key=lambda turn: (turn.started_at or earliest, turn.index))
        if ordered == rows:
            return
        for index, turn in enumerate(ordered, rows[-1].index + 1):
            turn.index = index
            turn.save(update_fields=["index", "updated_at"])

    def validate_record_access_subject(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Check the open state again under the native record-access lock."""

        super().validate_record_access_subject(relation, subject)
        if self.status == SessionStatus.CLOSED:
            raise ValidationError("Closed conversations cannot be shared.")

    def matches_context(self, *, agent: Agent, context: Mapping[str, Any], actor: Any) -> bool:
        """Match the retained JSON object to a workflow subject without revealing it."""

        self.require_access("read", actor)
        return self.agent_id == agent.pk and _matches_retained_context(self, context)

    @property
    def effective_model(self) -> InferenceModel | None:
        """Return the conversation selection, inheriting the agent default when unset."""

        if self.model_override_id is not None or self.recorded:
            return self.model_override
        return self.agent.model

    def require_inference_deployment(self) -> InferenceDeploymentIdentity | None:
        """Check and identify the deployment to which this conversation sends inference."""

        if self.recorded:
            raise ValidationError(RECORDED_SESSION_MESSAGE)
        model = self.effective_model
        deployment = self.agent.require_inference_deployment(model)
        return deployment or (model.deployment_identity() if model is not None else None)

    def chat_blocker(self) -> str | None:
        """Check availability of the agent runtime and this conversation's deployment."""

        return RECORDED_SESSION_MESSAGE if self.recorded else self.agent.chat_blocker(self.effective_model)

    def may_configure(self, actor: Any) -> bool:
        """Whether this actor may configure an open conversation."""

        return (
            not self.recorded and self.status != SessionStatus.CLOSED and self.with_actor(actor).has_access('write')
        )

    def may_select_model(self, actor: Any) -> bool:
        """Whether the actor may redirect model inference within this conversation."""

        return self.may_configure(actor) and self.agent.with_actor(actor).has_access("write__model")

    def readable_model(self, actor: Any, *, inherited: bool = False) -> InferenceModel | None:
        """Read the selected model through the caller's catalogue scope."""

        if self.recorded:
            return None
        model_id = self.agent.model_id if inherited or self.model_override_id is None else self.model_override_id
        if model_id is None:
            return None
        rows = require_rebac_queryset(apps.get_model("agents", "InferenceModel"), actor=actor)
        return rows.filter(pk=model_id).first()

    def selectable_models(self, actor: Any) -> Iterator[InferenceModel]:
        """Project readable, callable catalogue models that pass the runtime's policy."""

        if not self.may_select_model(actor):
            return
        model = apps.get_model("agents", "InferenceModel")
        rows = model.objects.callable_catalogue(actor, TEXT_INFERENCE_MODEL_USES)
        for model in rows.order_by("name", "pk"):
            if self.agent.chat_blocker(model) is None:
                yield model

    def _lock_configuration(self, actor: Any) -> Self:
        locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
        locked.require_access('write', actor)
        if locked.status == SessionStatus.CLOSED:
            raise ValidationError("Closed conversations cannot be configured.")
        if locked.turns.system_context(reason="agents.session.configure").open().exists():
            raise ValidationError("Wait for open turns to finish before changing conversation settings.")
        return locked

    def select_model(self, model_id: str | None, *, actor: Any) -> None:
        """Select a usable catalogue model, or resume inheriting the agent default."""

        with transaction.atomic():
            locked = self._lock_configuration(actor)
            locked.agent.require_access("write__model", actor)
            model_type = apps.get_model("agents", "InferenceModel")
            model = locked.readable_model(actor, inherited=True) if model_id is None else instance_from_public_id(
                model_type, model_id, queryset=require_rebac_queryset(model_type, actor=actor),
            )
            if model is None:
                raise ValidationError("Select an available inference model.")
            if blocker := locked.agent.chat_blocker(model):
                raise ValidationError(blocker)
            locked.model_override = model if model_id is not None else None
            locked.sudo(reason="agents.session.select_model").save(update_fields=["model_override", "updated_at"])
            self.refresh_from_db()

    def disabled_tool_ids(self) -> models.QuerySet[Any]:
        """Read the mask structurally, independently of catalogue read grants."""

        return self.disabled_tools.system_context(reason="agents.session.tool_mask").values_list("pk", flat=True)

    def tool_choices(self, actor: Any) -> list[tuple[Any, bool]]:
        """Return eligible tools and their enabled preference for a session editor."""

        if not self.may_configure(actor):
            return []
        disabled = set(self.disabled_tool_ids())
        return [(tool, tool.pk not in disabled) for tool in session_tool_catalogue(self)]

    def set_tool_enabled(self, tool_id: str, enabled: bool, *, actor: Any) -> None:
        """Apply one subtractive tool preference under the session row lock."""

        with transaction.atomic():
            locked = self._lock_configuration(actor)
            tool = session_tool_catalogue(locked).from_public_id(tool_id)
            if tool is None:
                raise ValidationError("Select an eligible tool.")
            with system_context(reason="agents.session.set_tool_enabled"):
                if enabled:
                    locked.disabled_tools.remove(tool)
                else:
                    locked.disabled_tools.add(tool)
                publish_change(locked, action="update", update_fields=("disabled_tools",))

    def post(
        self,
        text: str,
        *,
        context: Mapping[str, Any] = MappingProxyType({}),
        actor: Any = None,
        admission: AdmissionBinding | None = None,
        output_schema: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        """Queue a prompt with this message's view context under the posting actor.

        ``output_schema``, an object JSON schema, makes the agent end the turn with a
        matching object instead of text.

        Context must be an object; omission retains no view context and never
        inherits the session's starting view. Broker failure leaves the turn pending.
        An admission binding restricts when this turn may start. It never grants access.
        A keyed user prompt owns a fresh creation receipt for this user and session.
        Replays require the original author's current read access and leave the queue alone.
        """

        actor = actor or instance_actor(self)
        if idempotency_key is not None:
            user_id = actor_user_id(to_subject_ref(actor)) if actor is not None else None
            if user_id is None:
                raise PermissionDenied("A keyed prompt requires a user.")
            if admission is not None:
                raise ValueError("A keyed prompt cannot have a workflow admission binding.")
        if not isinstance(context, Mapping):
            raise ValidationError({"context": "Message context must be an object."})
        with (
            actor_context(actor) if idempotency_key is not None else nullcontext(),
            changeset(fresh=True) if idempotency_key is not None else nullcontext(),
            transaction.atomic(),
        ):
            if idempotency_key is not None:
                existing = changeset_model().objects.claim_created(
                    f"agents.prompt:{user_id}:{self.pk}",
                    idempotency_key,
                    values={"text": text, "context": dict(context), "output_schema": output_schema},
                    model=self.turn_model(),
                    unavailable=ValidationError({"idempotency_key": "The submitted message is unavailable."}),
                )
                if existing is not None:
                    existing.require_author(actor)
                    return existing
            prompt = text.strip()
            if not prompt:
                raise ValidationError({"text": "A message is required."})
            object_schema = isinstance(output_schema, Mapping) and output_schema.get("type") == "object"
            if output_schema is not None and not object_schema:
                raise ValidationError({"output_schema": "The output schema must be a JSON schema of type object."})
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            actor = locked.require_access('comment', actor)
            if session_blocker := SESSION_POST_BLOCKERS.get(locked.status):
                raise ValidationError({"session": session_blocker})
            if agent_blocker := locked.chat_blocker():
                raise ValidationError({"agent": agent_blocker})
            next_index = int(locked.turns.with_actor(actor).aggregate(last=models.Max("index"))["last"] or 0) + 1
            turn = self.turn_model()(
                session=locked, index=next_index, prompt=prompt,
                context=admitted_view_context(locked.agent, context, session=locked),
                output_schema=None if output_schema is None else dict(output_schema),
            )
            if admission is not None:
                target = generic_target(admission.governor)
                turn.admission_content_type = target.content_type
                turn.admission_object_id = target.object_id
                turn.admission_generation = admission.generation
                turn.admission_deadline = admission.deadline.replace(microsecond=0)
            turn.require_access("create", actor)
            turn.sudo(reason="agents.turn.post").save(force_insert=True)
            turn.unsudo()
            if not locked.title:
                locked.title = prompt[:type(self).title.field.max_length]
                locked.sudo(reason="agents.session.first_title").save(update_fields=["title", "updated_at"])
            locked._reconcile_queue()
            self.refresh_from_db()
            if idempotency_key is not None:
                require_changeset().record_created(turn)
        return turn

    def close(self, *, actor: Any = None) -> None:
        """Request Stop and close atomically. Neither Close nor the sweep dispatches closed queues."""

        actor = actor or instance_actor(self)
        with transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            actor = copy(locked).require_access("write", actor)
            with actor_context(actor) if actor is not None else nullcontext():
                locked._close_locked()
            self.refresh_from_db()

    def _close_locked(self) -> None:
        """Stop all open turns without projecting an intermediate state or sending a delivery."""
        with system_context(reason="agents.session.close"):
            turns = self.turns.system_context(reason="agents.session.close")
            self._stop_locked(turns.open(), closing=True)
            if self.status != SessionStatus.CLOSED:
                self.mark_closed()

    def _stop_locked(self, turns: AgentTurnQuerySet[AgentTurn], *, closing: bool = False) -> None:
        """Lock by primary key, then apply Stop in queue order before choosing a head."""
        with self.turn_model().status_transitions.lock_rows(turns) as locked:
            for current in sorted(locked, key=lambda turn: turn.index):
                if current.status == TurnStatus.PENDING:
                    current.mark_canceled()
                elif current.status == TurnStatus.RUNNING:
                    current.mark_stopping()
                elif current.status == TurnStatus.AWAITING_APPROVAL:
                    self._finish_turn(current, TurnStatus.CANCELED, project=not closing)

    def stop_turns(self, turn_ids: Collection[int], *, actor: Any = None) -> None:
        """Request Stop for these turns together and reconcile the queue once."""
        actor = actor or instance_actor(self)
        with transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            actor = copy(locked).require_access("write", actor)
            with (
                actor_context(actor) if actor is not None else nullcontext(),
                system_context(reason="agents.session.cancel_turn"),
            ):
                turns = locked.turns.system_context(reason="agents.session.cancel_turn")
                locked._stop_locked(turns.filter(pk__in=turn_ids))
                locked._reconcile_queue()
            self.refresh_from_db()

    def cancel_turn(self, turn: Any, *, actor: Any = None) -> None:
        """Request Stop for one turn. Already issued tools cannot be recalled."""
        self.stop_turns([turn.pk], actor=actor)
        turn.refresh_from_db()

    def claim_turn(self, *, expected_turn_id: int | None = None) -> TurnClaim | None:
        """Claim the same head after locking its governor, then this session, then the turn."""

        turns = self.turn_model()._base_manager
        with system_context(reason="agents.session.claim"), transaction.atomic():
            # Read only immutable identity before taking any agents lock.
            target = (
                turns.filter(session_id=self.pk, status=TurnStatus.PENDING)
                .order_by("index")
                .only("pk", *ADMISSION_FIELDS)
                .first()
            )
            if target is not None and expected_turn_id not in (None, target.pk):
                target = None
            admitted = None
            if target is not None and target.governed:
                try:
                    with atomic_with_lock_timeout(TURN_ADMISSION_LOCK_TIMEOUT):
                        admitted = target.governor_admits(lock=True)
                except OperationalError as error:
                    if sqlstate(error) == DEADLOCK_DETECTED:
                        logger.exception("Agent turn %s admission lock-order violation.", target.pk)
                    if not is_lock_timeout(error):
                        raise
                    logger.info("Agent turn %s waits for its busy governor. Repair will resend it.", target.pk)
                    return None

            locked = type(self).system_queryset(lock=("self",)).filter(pk=self.pk).first()
            if locked is None or locked.status == SessionStatus.CLOSED or locked.turns.active().exists():
                return None
            turn = locked.turns.lock_if_supported().filter(status=TurnStatus.PENDING).order_by("index").first()
            if turn is None:
                if locked.status in (SessionStatus.RUNNING, SessionStatus.AWAITING_APPROVAL):
                    locked.mark_idle()
                self.refresh_from_db()
                return None

            if target is None or turn.pk != target.pk:
                locked._reconcile_queue()
                self.refresh_from_db()
                return None

            refusal = ""
            started_at = None
            if turn.governed and admitted is not True:
                refusal = AdmissionRefusal.REVOKED if turn.bound else AdmissionRefusal.UNVERIFIED
            elif turn.governed:
                # Sample after all lock waits. The instant that passed the deadline check is the claim start.
                started_at = (
                    turns.filter(AgentTurn.admission_open_q(), pk=turn.pk, status=TurnStatus.PENDING)
                    .values_list(Now(), flat=True)
                    .first()
                )
                if started_at is None:
                    refusal = AdmissionRefusal.DEADLINE
            if refusal:
                logger.info("Agent turn %s was refused admission (%s).", turn.pk, refusal)
                turn.mark_canceled(refusal=refusal)
                locked._reconcile_queue()
                self.refresh_from_db()
                return None

            token = uuid4()
            if drain.draining():
                return None
            turn.mark_running(token=token, started_at=started_at)
            locked.mark_running()
            try:
                with system_context(reason="agents.session.principal"):
                    principal = locked.agent.principal_subject()
                blocker = locked.chat_blocker()
            except ValueError:
                logger.error("Agent session %s has no service user. Turn %s failed.", locked.pk, turn.pk)
                blocker = TURN_RUNTIME_FAILURE_MESSAGE
            if blocker:
                locked._finish_turn(turn, TurnStatus.FAILED, error=blocker)
                locked._reconcile_queue()
                self.refresh_from_db()
                return None

            self.refresh_from_db()
            return TurnClaim(
                turn_id=turn.pk,
                session_id=locked.pk,
                attempt=turn.attempt,
                token=token,
                principal=principal,
                journal_start=len(turn.updates or []),
                turn=turn,
            )

    def settle_turn(
        self,
        claim: TurnClaim,
        outcome: TurnOutcome | None = None,
        *,
        stopped: TurnStopped | None = None,
        journal: JournalBatch | None = None,
        usage: Mapping[str, int] | None = None,
        recovery: JournalRecovery | None = None,
        rejection: JournalResult | None = None,
    ) -> SettleResult:
        """Commit the final batch and outcome together while the claim still owns its turn."""

        with system_context(reason="agents.session.settle"), transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).filter(pk=self.pk).first()
            if locked is None:
                return SettleResult.REFUSED
            current = (
                locked.turns.lock_if_supported()
                .order_by("pk")
                .filter(pk=claim.turn_id, attempt=claim.attempt, claim_token=claim.token)
                .first()
            )
            if current is None or not claim.owns(current) or current.status not in CLAIMED_TURN_STATUSES:
                return SettleResult.REFUSED
            if not type(current).claim_is_live(claim):
                return SettleResult.REFUSED

            if usage is None:
                usage = outcome.usage if outcome else {}
            authorized = _executor_may_write(current, claim) and rejection is not JournalResult.DENIED
            merged = current.merge_journal(claim, journal) if journal is not None and authorized else None
            if recovery is not None and merged is not None:
                merged = current._recover_journal(merged, recovery)
            if current.status == TurnStatus.STOPPING:
                locked._finish_turn(current, TurnStatus.CANCELED, usage=usage, updates=merged)
                disposition = SettleResult.ACKNOWLEDGED
                answer = None
            else:
                result, error = _decide(
                    outcome,
                    stopped,
                    authorized=authorized,
                    journal_failed=rejection in (JournalResult.CONFLICT, JournalResult.UNSAVED)
                    or (journal is not None and merged is None),
                    governed=current.governed,
                )
                answer = outcome if result == TurnStatus.COMPLETED else None
                locked._finish_turn(
                    current,
                    result,
                    usage=usage,
                    updates=merged,
                    answer=answer,
                    error=error,
                )
                disposition = SettleResult.SETTLED
            locked._reconcile_queue()
            self.refresh_from_db()

            if journal_logger.isEnabledFor(logging.INFO):
                updates = current.updates
                content = answer is not None or merged is not None
                transaction.on_commit(
                    lambda: _log_settle(claim, disposition, content=content, size=jsonb_text_size(updates)), robust=True
                )
            return disposition

    def _finish_turn(
        self,
        current: AgentTurn,
        result: TurnStatus,
        *,
        usage: Mapping[str, int] | None = None,
        updates: list[Any] | None = None,
        answer: TurnOutcome | None = None,
        error: str = "",
        project: bool = True,
    ) -> None:
        """Leave the active state, account usage and project this locked session once.

        Save content before the status transition so an untransportable journal
        cannot suppress the terminal notification. The caller holds both locks
        in one transaction and owns dispatch.
        """

        settling = usage is not None
        usage = dict(usage or {})
        fields: list[str] = []
        if result == TurnStatus.COMPLETED:
            assert answer is not None
            current.text = storable_json(answer.text)
            current.output = storable_json(answer.output)
            fields.extend(("text", "output"))
        if result != TurnStatus.CANCELED:
            current.error = storable_json(error)
            fields.append("error")
        if usage or result != TurnStatus.CANCELED:
            current.usage = usage
            fields.append("usage")
        if result == TurnStatus.FAILED and not settling:
            # Expiry has no runner payload to isolate from the status notification.
            current.transition_fields = set(fields)
        elif updates is not None or fields:
            current._save_content(updates, *fields)
        {
            TurnStatus.COMPLETED: current.mark_completed,
            TurnStatus.FAILED: current.mark_failed,
            TurnStatus.CANCELED: current.mark_canceled,
        }[result]()

        fields = []
        if usage:
            total = dict(self.usage or {})
            for key, value in usage.items():
                total[key] = total.get(key, 0) + value
            self.usage = total
            fields.append("usage")
        if answer is not None:
            self.replay_state = storable_json(answer.replay_state)
            fields.append("replay_state")
        if fields:
            self.save(update_fields=[*fields, "updated_at"])
        if project and self.status != SessionStatus.CLOSED:
            if result == TurnStatus.FAILED:
                self.mark_error(current.error)
            else:
                self.mark_idle()

    def expire_turn(self, turn_id: int) -> bool:
        """End an expired claim after locking its turn. The caller holds the session lock."""
        with system_context(reason="agents.session.sweep"):
            current = (
                self.turns.system_context(reason="agents.session.sweep")
                .filter(pk=turn_id, status__in=CLAIMED_TURN_STATUSES)
                .lock_if_supported(skip_locked=True)
                .first()
            )
            if current is None or not type(current)._base_manager.filter(AgentTurn.expired_q(), pk=turn_id).exists():
                return False
            if current.status == TurnStatus.STOPPING:
                self._finish_turn(current, TurnStatus.CANCELED)
            else:
                self._finish_turn(current, TurnStatus.FAILED, error=turn_recovery_message(governed=current.governed))
            self._reconcile_queue()
            return True

    def _reconcile_queue(self, *, resend: bool = False) -> bool:
        """Reserve only the oldest pending identity under this session lock.

        Read the head without skipping locked rows. A conditional update waits for
        that exact head.
        """
        if self.status == SessionStatus.CLOSED:
            return False
        with system_context(reason="agents.session.dispatch"):
            turns = self.turns.system_context(reason="agents.session.dispatch")
            if turns.active().exists():
                return False
            pending = turns.filter(status=TurnStatus.PENDING).order_by("index")
            pk = pending.values_list("pk", flat=True).first()
            if pk is None:
                return False
            deadline = effect_deadline.get()
            if deadline is not None and deadline.remaining("publish") is None:
                return False
            due = AgentTurn.dispatch_due_q() if resend else models.Q(dispatched_at__isnull=True)
            reserved = (
                self.turn_model()
                ._base_manager.filter(
                    due,
                    pk=pk,
                    status=TurnStatus.PENDING,
                )
                .owner_update(dispatched_at=Now())
                == 1
            )
        if reserved:
            enqueue_task(RUN_SESSION_TASK, kwargs={"session_id": self.pk, "turn_id": pk}, robust=True)
        return reserved

    @transition(
        status,
        source=[SessionStatus.IDLE, SessionStatus.RUNNING, SessionStatus.AWAITING_APPROVAL, SessionStatus.ERROR],
        target=SessionStatus.RUNNING,
        on_success=save_state,
    )
    def mark_running(self) -> None:
        """Project active turn execution onto the session."""

        self.last_error = ""
        self.transition_fields = {"last_error"}

    @transition(
        status,
        source=[SessionStatus.IDLE, SessionStatus.RUNNING, SessionStatus.AWAITING_APPROVAL, SessionStatus.ERROR],
        target=SessionStatus.IDLE,
        on_success=save_state,
    )
    def mark_idle(self) -> None:
        """Project a parked session awaiting its next user turn."""

        self.last_error = ""
        self.transition_fields = {"last_error"}

    @transition(
        status,
        source=SessionStatus.RUNNING,
        target=SessionStatus.AWAITING_APPROVAL,
        on_success=save_state,
    )
    def mark_awaiting_approval(self) -> None:
        """Project a suspended tool approval onto the session."""

    @transition(
        status,
        source=[SessionStatus.IDLE, SessionStatus.RUNNING, SessionStatus.AWAITING_APPROVAL, SessionStatus.ERROR],
        target=SessionStatus.CLOSED,
        on_success=save_state,
    )
    def mark_closed(self) -> None:
        """Mark the conversation closed after its open turns have been canceled."""

    @transition(
        status,
        source=[SessionStatus.IDLE, SessionStatus.RUNNING, SessionStatus.AWAITING_APPROVAL, SessionStatus.ERROR],
        target=SessionStatus.ERROR,
        on_success=save_state,
    )
    def mark_error(self, message: str) -> None:
        """Project a session-level runtime error."""

        self.last_error = message
        self.transition_fields = {"last_error"}


def _lock_turn_sessions(turn_model: type[AgentTurn], turn_ids: Collection[int]) -> None:
    """Acquire the stored parents in domain order before the collector gates any turns."""
    session_ids = turn_model._base_manager.filter(pk__in=turn_ids).values_list("session_id", flat=True)
    sessions = turn_model.session.field.related_model.system_queryset(lock=("self",))
    list(sessions.filter(pk__in=sorted(set(session_ids))).order_by("pk").values_list("pk", flat=True))


class AgentTurnQuerySet[TurnT: AgentTurn](ClosedUpdateQuerySet[TurnT], AngeeHistoryQuerySet[TurnT]):
    """Turn scopes shared by session execution and transport callers."""

    def delete(self) -> tuple[int, dict[str, int]]:
        """Freeze the caller-visible targets before acquiring their parent locks."""
        with transaction.atomic(using=self.db):
            ids = list(self.order_by().values_list("pk", flat=True))
            _lock_turn_sessions(self.model, ids)
            return super(AgentTurnQuerySet, self.filter(pk__in=ids)).delete()

    def open(self) -> Self:
        """Select unfinished turns, including pending work and claimed execution."""

        return self.filter(status__in=OPEN_TURN_STATUSES)

    def active(self) -> Self:
        """Select claimed work, including a turn parked on approval."""

        return self.filter(status__in=ACTIVE_TURN_STATUSES)


_AgentTurnManager = AngeeHistoryManager.from_queryset(AgentTurnQuerySet)


class AgentTurn(ImmutableFieldsMixin, AuditMixin, AngeeDataModel, concrete=True):
    """One prompt-to-response cycle with append-only ACP updates."""

    system_written = ('update',)
    system_write_reasons = (
        LEASE_REASON,
        "agents.turn.runtime",
        "agents.turn.post",
        "agents.session.claim",
        "agents.session.dispatch",
        "agents.session.sweep",
        "agents.session.settle",
        "agents.session.close",
        "agents.session.cancel_turn",
        "agents.session.execute",
        "agents.session.deprovision",
        INGEST_REASON,
    )
    system_fields = (
        "index", "context", "status", "updates", "text", "output", "usage", "error", "kind", "external_id",
        "model_name", "source_generation",
    )

    sqid_prefix = "atn_"
    immutable_fields = (
        "session_id", "index", "created_by_id", "prompt", "context", "output_schema", "kind", "external_id",
        *ADMISSION_FIELDS,
    )
    immutable_write_reasons = dict.fromkeys(("index", "prompt", "kind"), (INGEST_REASON,))
    # Who asked and who last wrote are the turn's receipts: an account merge leaves them on the merged account.
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = dict.fromkeys(("created_by", "updated_by"), MergePolicy.KEEP)
    session = models.ForeignKey("agents.AgentSession", on_delete=models.CASCADE, related_name="turns")
    index = models.PositiveIntegerField()
    kind = StateField(
        choices_enum=TurnKind, default=TurnKind.EXCHANGE, db_default=TurnKind.EXCHANGE, editable=False,
    )
    external_id = models.CharField(max_length=255, blank=True, default="", db_default="", editable=False)
    """A recorded turn's identity in its source."""
    model_name = models.CharField(max_length=255, blank=True, default="", db_default="", editable=False)
    """The model a recorded turn's source names; it need not be in this catalogue."""
    source_generation = models.PositiveIntegerField(default=0, db_default=0, editable=False)
    """The pass over a recorder's files (its stream's generation) that last wrote this recorded turn."""
    prompt = models.TextField()
    """What was asked, or the summary a compaction continued from."""
    context = models.JSONField(default=dict, blank=True, editable=False)
    """Server-retained view context supplied when this message was posted."""
    status = StateField(choices_enum=TurnStatus, default=TurnStatus.PENDING)
    attempt = models.PositiveIntegerField(default=0, db_default=0)
    claim_token = models.UUIDField(null=True, blank=True, editable=False)
    started_at = models.DateTimeField(null=True, blank=True, editable=False)
    """When the claim started, or when a recorded turn was prompted."""
    deadline_at = models.DateTimeField(null=True, blank=True, editable=False)
    dispatched_at = models.DateTimeField(null=True, blank=True, editable=False)
    """Last delivery reservation as a pending head. Retained after claim."""
    admission_content_type = models.ForeignKey(
        "contenttypes.ContentType",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
        db_index=False,
    )
    admission_object_id = models.BigIntegerField(null=True, blank=True, editable=False)
    admission_generation = models.BigIntegerField(null=True, blank=True, editable=False)
    admission_deadline = models.DateTimeField(null=True, blank=True, editable=False)
    """A whole second. The turn must start strictly before it in database time."""
    admission_refusal = models.CharField(
        max_length=10,
        choices=AdmissionRefusal.choices,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    """Why admission canceled this turn. Blank for every other cancellation."""
    updates = models.JSONField(default=list, blank=True)
    """Raw forensic journal. Operational readers use effective_updates()."""
    text = models.TextField(blank=True)
    output_schema = models.JSONField(null=True, blank=True, editable=False)
    """An object JSON schema the turn's answer must match; ``None`` asks for text."""
    output = models.JSONField(null=True, blank=True)
    """The answer under ``output_schema``; ``text`` shows it as formatted JSON."""
    usage = models.JSONField(default=dict, blank=True)
    error = DiagnosticTextField(blank=True)

    status_transitions = StateTransitions(
        status,
        {
            TurnStatus.PENDING: [TurnStatus.RUNNING, TurnStatus.CANCELED],
            TurnStatus.RUNNING: [TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.STOPPING],
            TurnStatus.STOPPING: [TurnStatus.CANCELED],
            TurnStatus.AWAITING_APPROVAL: [TurnStatus.CANCELED],
        },
    )

    objects = _AgentTurnManager()
    _angee_base: ClassVar[models.Manager[Self]] = _TranscriptBaseManager()

    class Meta:
        """Django model options for agent turns."""

        abstract = True
        ordering = ("session", "index")
        rebac_resource_type = "agents/turn"
        constraints = (
            models.UniqueConstraint(fields=("session", "index"), name="uniq_agents_turn_session_index"),
            models.UniqueConstraint(
                fields=("session", "external_id"), condition=~models.Q(external_id=""),
                name="uniq_agents_turn_session_external_id",
            ),
            models.UniqueConstraint(
                fields=("session",),
                condition=models.Q(status__in=ACTIVE_TURN_STATUSES),
                name="uniq_agents_turn_active_session",
            ),
            models.CheckConstraint(
                condition=~models.Q(status__in=CLAIMED_TURN_STATUSES)
                | models.Q(
                    attempt__gte=1,
                    claim_token__isnull=False,
                    started_at__isnull=False,
                    deadline_at__isnull=False,
                ),
                name="agents_turn_claim_columns",
            ),
        )
        indexes = (
            models.Index(
                fields=("id",), condition=models.Q(status__in=CLAIMED_TURN_STATUSES), name="agents_turn_claimed"
            ),
            models.Index(fields=("id",), condition=models.Q(status=TurnStatus.PENDING), name="agents_turn_pending"),
        )

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Lock the stored parent before REBAC checks the collected turn."""
        with transaction.atomic():
            _lock_turn_sessions(type(self), [self.pk])
            return super().delete(*args, **kwargs)

    def lock_for_delete(self, *, queryset: models.QuerySet[models.Model] | None = None) -> Self | None:
        """Lock the session then the turn, as claim, Stop, settlement and expiry do."""
        sessions = type(self).session.field.related_model.system_queryset(lock=("self",))
        if sessions.filter(pk=self.session_id).first() is None:
            return None
        return super().lock_for_delete(queryset=queryset)

    def _is_prompt_of(self, turn: RecordedTurn) -> bool:
        """Whether a transcript's turn is the one this history entry names, by its words or its time."""

        if turn.kind != TurnKind.EXCHANGE:
            return False
        return self.prompt.strip() == turn.prompt.strip() or self._distance_to(turn) <= HISTORY_MATCH_WINDOW

    def _distance_to(self, turn: RecordedTurn) -> timedelta:
        """How far apart this turn and a source turn were prompted; the maximum when either time is unknown."""

        if self.started_at is None or turn.started_at is None:
            return timedelta.max
        return abs(self.started_at - turn.started_at)

    def _extend_recording(self, turn: RecordedTurn, generation: int) -> bool:
        """Take a source turn that continues this one; keep the stored turn when it does not."""

        stored = self.updates or []
        if len(turn.updates) < len(stored) or not json_equal(stored, turn.updates[:len(stored)]):
            return False
        return self._write_recording(turn, generation)

    def _replace_recording(self, turn: RecordedTurn, generation: int) -> bool:
        """Take a source turn as a later pass reads it, whatever an earlier one stored."""

        return self._write_recording(turn, generation, prompt=turn.prompt, kind=turn.kind, started_at=turn.started_at)

    def _write_recording(self, turn: RecordedTurn, generation: int, **facts: Any) -> bool:
        """Store what differs and the pass that read it. Return whether the recording itself changed."""

        journal = {
            "updates": turn.updates, "text": turn.text, "usage": turn.usage, "model_name": turn.model_name[:255],
        }
        values = facts | journal
        changed = [name for name in facts if getattr(self, name) != facts[name]]
        changed += [name for name in journal if not json_equal(getattr(self, name), journal[name])]
        for name in changed:
            setattr(self, name, values[name])
        if changed or self.source_generation != generation:
            self.source_generation = generation
            self.save(update_fields=[*changed, "source_generation", "updated_at"])
        return bool(changed)

    @staticmethod
    def live_q(now: models.Expression = Now()) -> models.Q:
        """The shared database-time deadline predicate for a live claim."""
        return models.Q(GreaterThan(ComparableInstant("deadline_at"), ComparableInstant(now)))

    @classmethod
    def live_claim_status(cls, claim: TurnClaim) -> str | None:
        """Read the exact claim and remember expiry even if the database clock later steps back."""
        row = (
            cls._base_manager.filter(claim.identity(), status__in=CLAIMED_TURN_STATUSES)
            .annotate(live=models.ExpressionWrapper(cls.live_q(), output_field=models.BooleanField()))
            .order_by("pk")
            .values_list("status", "live")
            .first()
        )
        if row is None:
            return None
        status, live = row
        return status if claim.observe_liveness(live=live) else None

    @classmethod
    def claim_is_live(cls, claim: TurnClaim) -> bool:
        """Check database time and prior expiry after acquiring the identity locks."""
        return cls.live_claim_status(claim) is not None

    @property
    def governed(self) -> bool:
        """Even a partial binding requires a decision."""
        return any(getattr(self, name) is not None for name in ADMISSION_FIELDS)

    @property
    def bound(self) -> bool:
        """Only a complete binding can be verified."""
        return all(getattr(self, name) is not None for name in ADMISSION_FIELDS)

    @staticmethod
    def admission_open_q(now: models.Expression = Now()) -> models.Q:
        """No admission deadline, or one strictly after the current whole second in database time."""
        return models.Q(admission_deadline__isnull=True) | models.Q(admission_deadline__gt=TruncSecond(now, tzinfo=UTC))

    def governor_admits(self, *, lock: bool) -> bool | None:
        """Ordinary turns return None. Every answering receiver must explicitly admit a bound turn."""
        if not self.governed:
            return None
        if not self.bound:
            return False
        from angee.agents.signals import turn_admission

        assert self.admission_content_type_id is not None  # A complete binding includes its governor type.
        governor = ContentType.objects.get_for_id(self.admission_content_type_id).model_class()
        if governor is None:
            return False
        responses = turn_admission.send(
            sender=governor,
            object_id=self.admission_object_id,
            generation=self.admission_generation,
            lock=lock,
        )
        answers = [answer for _, answer in responses if answer is not None]
        return bool(answers) and all(answer is True for answer in answers)

    @staticmethod
    def expired_q(now: models.Expression = Now()) -> models.Q:
        """Select claims whose database deadline has elapsed."""
        return models.Q(
            LessThanOrEqual(ComparableInstant("deadline_at"), ComparableInstant(now)),
            status__in=CLAIMED_TURN_STATUSES,
        )

    @classmethod
    @contextmanager
    def _keeper_transaction(cls, claims: Sequence[TurnClaim], *, read_only: bool = False) -> Iterator[models.Q]:
        """Guard exact attempts and own the transaction for writes and local timeouts."""
        if system_write_reason(cls._base_manager.all()) != LEASE_REASON:
            raise PermissionDenied("Only the turn keeper's system scope can inspect leases.")
        if connection.in_atomic_block or not connection.get_autocommit():
            raise RuntimeError("The turn keeper must own its transaction in autocommit mode.")

        exact = reduce(or_, (claim.identity() for claim in claims))
        if read_only and connection.vendor == "sqlite":
            # An explicit transaction would reserve the writer for a single SELECT.
            yield exact
            return
        with (
            transaction.atomic(durable=True),
            database_timeout(TURN_LEASE_IDLE_TIMEOUT, setting="idle_in_transaction_session_timeout", restore=False),
        ):
            yield exact

    @classmethod
    def stop_requests(cls, claims: Sequence[TurnClaim]) -> set[tuple[int, int]]:
        """Read Stop for the sampled attempts without locking rows or changing their deadlines."""
        if not claims:
            return set()
        with (
            cls._keeper_transaction(claims, read_only=True) as exact,
            database_timeout(TURN_STOP_POLL_TIMEOUT, restore=False),
        ):
            stopped = cls._base_manager.filter(exact, status=TurnStatus.STOPPING)
            return set(stopped.order_by().values_list("pk", "attempt"))

    @classmethod
    def renew_claims(cls, claims: Sequence[TurnClaim]) -> dict[tuple[int, int], tuple[Renewal, timedelta | None]]:
        """Renew an exact batch without waiting for row locks. Return only committed lease observations."""
        if len(claims) > TURN_LEASE_BATCH or len({claim.key for claim in claims}) != len(claims):
            raise ValueError(f"At most {TURN_LEASE_BATCH} distinct (turn, attempt) pairs per renewal.")
        if not claims:
            return {}
        rows = cls._base_manager.all()
        committed: dict[tuple[int, int], tuple[Renewal, timedelta | None]] = {}
        with (
            cls._keeper_transaction(claims) as exact,
            database_timeout(RECOVERY_LOCK_TIMEOUT, setting="lock_timeout", restore=False),
            database_timeout(TURN_LEASE_STATEMENT_TIMEOUT, restore=False),
            transaction.atomic(),
        ):
            running = rows.filter(cls.live_q(), exact, status=TurnStatus.RUNNING)
            locked = set(
                running.order_by("pk").lock_if_supported(skip_locked=True, no_key=True).values_list("pk", flat=True)
            )
            # A checkpoint or a settlement probe can retire an attempt after the keeper took its snapshot.
            locked.difference_update(claim.turn_id for claim in claims if claim.expired)
            if locked:
                running.filter(pk__in=locked).owner_update(
                    deadline_at=Least(Now() + TURN_LEASE, models.F("started_at") + task_claim_lease())
                )
            current = {
                pk: (attempt, token, status, deadline, now, live)
                for pk, attempt, token, status, deadline, now, live in rows.filter(
                    pk__in={claim.turn_id for claim in claims}
                )
                .order_by()
                .values_list(
                    "pk",
                    "attempt",
                    "claim_token",
                    "status",
                    "deadline_at",
                    Now(),
                    models.ExpressionWrapper(cls.live_q(), output_field=models.BooleanField()),
                )
            }
            results = {
                claim.key: claim.classify_renewal(current.get(claim.turn_id), locked=claim.turn_id in locked)
                for claim in claims
            }
            # A rollback-only savepoint can exit without raising. Publish its nonempty batch only on commit.
            transaction.on_commit(lambda: committed.update(results))
        if not committed:
            raise transaction.TransactionManagementError("The turn lease renewal did not commit.")
        return committed

    @staticmethod
    def dispatch_due_q() -> models.Q:
        """Match a missing or overdue head reservation, both at selection and at repair."""
        return models.Q(dispatched_at__isnull=True) | models.Q(dispatched_at__lte=Now() - TURN_DISPATCH_AGE)

    @classmethod
    def has_persistence_validation(cls, *, reason: str | None) -> bool:
        """Our additional check only governs inserts. Hydrate updates for any composed validator."""
        return cls.validate_persistence is not AgentTurn.validate_persistence

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        super().validate_persistence(previous, fields=fields, reason=reason)
        if previous is None and not self.accepts_system_reason(reason):
            raise ValidationError("Actor turn creation must use AgentSession.post().")

    def merge_journal(self, claim: TurnClaim, batch: JournalBatch) -> list[Any] | None:
        """Extend the journal only when every overlapping offset holds the same JSON value.

        A lost acknowledgement may leave a committed prefix. Compare numbers by
        value across jsonb round trips and keep booleans distinct from numbers.
        """

        stored = self.updates or []
        if not claim.journal_start <= batch.start <= len(stored):
            return None
        # The worker already froze these values with storable_json. Request body limits apply only at ingress.
        values = [json.loads(item) for item in batch.items]
        overlap = stored[batch.start :]
        if len(overlap) > len(values) or not all(json_equal(kept, value) for kept, value in zip(overlap, values)):
            return None
        return [*stored, *values[len(overlap) :]]

    def _recover_journal(self, updates: list[Any], recovery: JournalRecovery) -> list[Any] | None:
        """Bisect rejected writes past the verified overlap. Only the final save may commit."""
        start = len(self.updates)
        if not any("toolCallId" in item for item in updates[start:]):
            return None

        def accepts(end: int) -> bool:
            # Exercise the same save path, discarding its callbacks and the probe instance.
            try:
                with transaction.atomic():
                    probe = copy(self)
                    probe.updates = updates[:end]
                    probe.save(update_fields=["updates", "updated_at"])
                    transaction.set_rollback(True)
            except PERMANENT_DATA_ERRORS:
                return False
            return True

        good = start
        while good < len(updates) and monotonic() < recovery.until:
            if accepts(len(updates)):
                return updates
            bad = len(updates)
            while good + 1 < bad and monotonic() < recovery.until:
                middle = (good + bad) // 2
                if accepts(middle):
                    good = middle
                else:
                    bad = middle
            if good + 1 != bad:
                break
            item = updates[good]
            if "toolCallId" not in item:
                del updates[good]
                continue
            minimal = minimal_tool_update(item)
            # A short rejected value can be smaller than the omission marker.
            growth = jsonb_text_size(minimal) - jsonb_text_size(item)
            if growth > 0 and jsonb_text_size(updates) + growth > recovery.max_bytes:
                minimal.pop("rawInput" if "title" in item else "rawOutput")
            if minimal == item:
                break
            updates[good] = minimal
        return updates[:good] if good > start else None

    def _save_content(self, updates: list[Any] | None, *fields: str) -> None:
        """Prove all written content under the turn lock before acknowledging or changing status.

        A nested savepoint inside save() can roll back while its caller's
        transaction commits. The in-memory field would still hold the attempted write.
        """
        expected = {name: getattr(self, name) for name in fields}
        start = len(self.updates)
        if updates is not None:
            self.updates = updates
            fields = ("updates", *fields)
        self.save(update_fields=[*fields, "updated_at"])
        stored = type(self)._base_manager.values(*fields).get(pk=self.pk)
        if updates is not None:
            journal = stored.pop("updates")
            if len(journal) != len(updates) or not json_equal(journal[start:], updates[start:]):
                raise OperationalError("Agent turn journal suffix was not confirmed.")
        if expected and not json_equal(stored, expected):
            raise OperationalError("Agent turn settlement content was not confirmed.")

    @classmethod
    def append_journal(
        cls, claim: TurnClaim, batch: JournalBatch, *, opening: str | None = None,
    ) -> JournalResult:
        """Persist progress. Admission additionally proves a new opening and an owned commit."""
        strict = opening is not None
        owns = not connection.in_atomic_block and connection.get_autocommit()
        if strict and not owns:
            raise transaction.TransactionManagementError("Opening a tool call requires an owned transaction.")
        committed = False

        def mark_committed() -> None:
            nonlocal committed
            committed = True

        actor = current_actor()
        if actor is None or to_subject_ref(actor) != claim.principal:
            raise PermissionDenied("Only the claim's executor may append runtime updates.")
        try:
            with transaction.atomic(durable=strict):
                if owns:
                    transaction.on_commit(mark_committed)
                probe = cls._base_manager.only("pk").get(pk=claim.turn_id)
                with lock_binding_targets([probe]) as rows:
                    locked = cast(Self, rows[0])
                    if (
                        not claim.owns(locked)
                        or locked.status not in CLAIMED_TURN_STATUSES
                        or not cls.claim_is_live(claim)
                    ):
                        return JournalResult.LOST
                    if not _executor_may_write(locked, claim):
                        return JournalResult.DENIED
                    position = batch.start + len(batch.items) - 1
                    if strict and (not batch.items or position < len(locked.updates or [])):
                        return JournalResult.INVALID
                    merged = locked.merge_journal(claim, batch)
                    if merged is None:
                        return JournalResult.CONFLICT
                    if opening is not None and not is_fresh_opening(merged, position, opening):
                        return JournalResult.INVALID
                    if len(merged) != len(locked.updates or []):
                        locked.sudo(reason="agents.turn.runtime")._save_content(merged)
                    result = JournalResult.RUNNING if locked.status == TurnStatus.RUNNING else JournalResult.STOPPED
            if owns and not committed:
                if strict:
                    raise OpeningCommitUnconfirmed("The tool opening commit was not confirmed.")
                raise OperationalError("Agent turn journal commit was not confirmed.")
            return result
        except cls.DoesNotExist:
            return JournalResult.LOST
        except PERMANENT_DATA_ERRORS:
            logger.exception("Agent turn %s attempt %s could not store a journal batch.", claim.turn_id, claim.attempt)
            return JournalResult.UNSAVED

    @staticmethod
    def _opens_call(update: dict[str, Any]) -> bool:
        """Legacy streams can start with an in-progress patch and no proposal."""
        return update.get("sessionUpdate") == "tool_call" or (
            update.get("sessionUpdate") == "tool_call_update" and update.get("status") == "in_progress"
        )

    @classmethod
    def _last_tool_updates(cls, updates: list[dict[str, Any]]) -> dict[str, tuple[str, bool]]:
        """Last non-null status and its outcome, ignoring unsolicited terminal results."""
        calls: dict[str, tuple[str, bool]] = {}
        for update in updates:
            if (tool := cls._tool_update(update)) and (tool[0] in calls or cls._opens_call(update)):
                calls[tool[0]] = tool[1], tool[3]
        return calls

    def effective_updates(self, updates: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Append stable read-time outcomes to the supplied or actor-visible journal."""
        if updates is None and "updates" in self.get_deferred_fields():
            return []
        journal = (self.updates or []) if updates is None else updates
        if self.status not in ENDED_TURN_STATUSES:
            return journal
        effective = journal.copy()
        for call, (status, _) in self._last_tool_updates(journal).items():
            if status in ("pending", "in_progress"):
                unknown = status == "in_progress" or self.status != TurnStatus.COMPLETED
                effective.append({
                    "sessionUpdate": "tool_call_update", "toolCallId": call, "status": "failed",
                    "rawOutput": TOOL_RESULT_UNKNOWN if unknown else TOOL_NOT_APPLIED,
                    **({"_meta": {TOOL_OUTCOME_META: TOOL_OUTCOME_UNKNOWN}} if unknown else {}),
                })
        return effective

    def has_unknown_effects(self, effective: list[dict[str, Any]]) -> bool:
        """Whether a call's effective last result is unconfirmed."""
        return any(unknown for _, unknown in self._last_tool_updates(effective).values())

    def public_updates(self, actor: Any, *, after: int = 0) -> Iterator[tuple[int, dict[str, Any]]]:
        """Publish opaque tool progress and outcomes at effective offsets, then settled answer text."""
        self.require_access("read", actor)
        effective = self.effective_updates(self._retained_updates())
        projected = self._project_updates(actor, effective, after=after, inspection=False)
        for _, position, update in projected:
            yield position, update

    def acp_projection(
        self, actor: Any, *, after: int = 0,
    ) -> tuple[bool, list[tuple[int, int, dict[str, Any]]], str | None, str | None]:
        """Return inspection, visible updates, authorized failure and any separate effect notice."""
        actor = self.require_access("read", actor)
        inspection = self.has_access("read__updates")
        effective = self.effective_updates(self._retained_updates())
        failure = notice = None
        if self.status == TurnStatus.FAILED:
            failure = (self.error or TURN_FAILURE_MESSAGE) if self.has_access("read__error") else TURN_FAILURE_MESSAGE
            if self.has_unknown_effects(effective):
                failure = f"{failure} {TURN_EFFECT_UNKNOWN_NOTE}"
        elif self.status in ENDED_TURN_STATUSES and self.has_unknown_effects(effective):
            notice = TURN_EFFECT_UNKNOWN_NOTE
        projected = self._project_updates(actor, effective, after=after, inspection=inspection)
        return inspection, list(projected), failure, notice

    def _project_updates(
        self, actor: Any, updates: list[dict[str, Any]], *, after: int, inspection: bool,
    ) -> Iterator[tuple[int, int, dict[str, Any]]]:
        calls: dict[str, str] = {}
        for thinking, group in groupby(
            enumerate(updates), key=lambda item: item[1].get("sessionUpdate") == "agent_thought_chunk",
        ):
            if thinking:
                if inspection:
                    yield from self._thought_run(group, after=after)
                continue
            for position, raw in group:
                tool = self._tool_update(raw)
                if tool is None:
                    continue
                call, status, published, unknown = tool
                opening = call not in calls
                if opening and not self._opens_call(raw):
                    continue
                safe_id = calls.setdefault(call, message_id(self.sqid, f"tool:{position}"))
                if position < after:
                    continue
                update: dict[str, Any] = {
                    "sessionUpdate": "tool_call" if opening else "tool_call_update",
                    "toolCallId": safe_id,
                    "status": status,
                }
                if inspection:
                    tool_fields = ("title", "name", "kind", "rawInput", "rawOutput", "content", "locations")
                    update.update({key: raw[key] for key in tool_fields if key in raw})
                if opening and not isinstance(update.get("title"), str):
                    update["title"] = "Tool"
                if unknown:
                    update["_meta"] = {TOOL_OUTCOME_META: TOOL_OUTCOME_UNKNOWN}
                elif sources := self._public_sources(published, actor):
                    update["_meta"] = {PUBLIC_SOURCES_META: sources}
                yield position, position, update

        if self.status == TurnStatus.COMPLETED and self.text and after <= len(updates):
            yield len(updates), len(updates), {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": self.text},
            }

    @staticmethod
    def _thought_run(
        entries: Iterator[tuple[int, dict[str, Any]]], *, after: int,
    ) -> Iterator[tuple[int, int, dict[str, Any]]]:
        """Coalesce one contiguous run, retaining its identity across delivery batches."""

        start = end = None
        chunks: list[str] = []
        for position, update in entries:
            if start is None:
                start = position
            if position < after:
                continue
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text":
                text = content.get("text")
                if isinstance(text, str) and text:
                    chunks.append(text)
                    end = position
        if start is not None and end is not None:
            yield start, end, {
                "sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "".join(chunks)},
            }

    def _retained_updates(self) -> list[dict[str, Any]]:
        """Read the unredacted forensic journal for an already authorized projection."""

        return type(self)._base_manager.using(self._state.db).values_list("updates", flat=True).get(pk=self.pk)

    @staticmethod
    def _tool_update(update: dict[str, Any]) -> tuple[str, str, Any, bool] | None:
        """Parse tool progress and source metadata explicitly published by a completed call."""

        kind = update.get("sessionUpdate")
        call = update.get("toolCallId")
        status = update.get("status")
        if kind not in ("tool_call", "tool_call_update") or not isinstance(call, str):
            return None
        if status not in ("pending", "in_progress", "completed", "failed"):
            return None
        metadata = update.get("_meta")
        sources = metadata.get(PUBLIC_SOURCES_META) if status == "completed" and isinstance(metadata, dict) else None
        unknown = isinstance(metadata, dict) and metadata.get(TOOL_OUTCOME_META) == TOOL_OUTCOME_UNKNOWN
        return call, status, sources, unknown

    @staticmethod
    def _source_references(references: Any) -> list[tuple[EvidenceReference, str]]:
        """Parse the record identity and associated label from published source metadata."""

        return [
            (EvidenceReference(model=ref["model"], id=ref["id"]), ref["label"])
            for ref in references
            if isinstance(ref, dict) and all(isinstance(ref.get(key), str) for key in ("model", "id", "label"))
        ] if isinstance(references, list) else []

    @classmethod
    def _public_sources(cls, value: Any, actor: Any) -> dict[str, list[dict[str, Any]]]:
        """Keep only deliberately published link fields and readable record identities."""

        if not isinstance(value, dict):
            return {}
        candidates = cls._source_references(value.get("references"))
        query_links = value.get("queries")
        queries: list[tuple[dict[str, Any], list[EvidenceReference]]] = []
        if isinstance(query_links, list):
            for link in query_links:
                if not (
                    isinstance(link, dict)
                    and isinstance(link.get("resource"), str)
                    and isinstance(link.get("label"), str)
                    and ("route" not in link or isinstance(link["route"], str))
                    and isinstance(link.get("filter"), dict)
                ):
                    continue
                try:
                    requires = get_type_adapter(list[EvidenceReference]).validate_python(link.get("requires_read"))
                except PydanticValidationError:
                    continue
                if requires:
                    queries.append((
                        {key: link[key] for key in ("resource", "route", "filter", "label") if key in link},
                        requires,
                    ))

        evidence = [reference for reference, _ in candidates]
        evidence.extend(reference for _, requires in queries for reference in requires)
        visible = set(readable_evidence(evidence, actor, ignore_missing_models=True))
        sources = {
            "references": [
                {"model": ref.model, "id": ref.id, "label": label}
                for ref, label in candidates if ref in visible
            ],
            "queries": [link for link, requires in queries if visible.issuperset(requires)],
        }
        return {key: links for key, links in sources.items() if links}

    def require_author(self, actor: Any) -> None:
        """Require both current transcript read access and original posting identity."""

        actor = self.require_access("read", actor)
        if actor is None or self.created_by_id is None or actor_user_id(to_subject_ref(actor)) != self.created_by_id:
            raise PermissionDenied("This operation requires the turn author.")

    def public_result(self, actor: Any, *, offset: int, reference_offset: int) -> AgentResultPage:
        """Give the author settled answer text and readable record references, with independent paging."""

        self.require_author(actor)
        if offset < 0:
            raise ValidationError({"offset": "Enter a non-negative offset."})
        if reference_offset < 0:
            raise ValidationError({"reference_offset": "Enter a non-negative reference offset."})
        session = RecordRef.from_model(type(self).session.field.related_model, self.session_id)
        reference = AgentResultReference(
            model=session.model_label, id=session.public_id, label="Specialist conversation",
        )
        effective = self.effective_updates(self._retained_updates()) if self.status in ENDED_TURN_STATUSES else []
        notice = TURN_EFFECT_UNKNOWN_NOTE if self.has_unknown_effects(effective) else None
        if self.status != TurnStatus.COMPLETED:
            return AgentResultPage(str(self.status), None, None, None, [reference], notice=notice)

        end = offset + AGENT_RESULT_TEXT_CHARS
        source_end = reference_offset + AGENT_RESULT_REFERENCE_LIMIT
        sources = list(islice(
            self._public_result_references(actor, reference, effective),
            reference_offset,
            source_end + 1,
        ))
        return AgentResultPage(
            status=str(self.status),
            text=self.text[offset:end],
            text_total_chars=len(self.text),
            next_offset=end if end < len(self.text) else None,
            notice=notice,
            references=[reference, *sources[:AGENT_RESULT_REFERENCE_LIMIT]],
            next_reference_offset=source_end if len(sources) > AGENT_RESULT_REFERENCE_LIMIT else None,
        )

    def _public_result_references(
        self, actor: Any, session: AgentResultReference, effective: list[dict[str, Any]],
    ) -> Iterator[AgentResultReference]:
        """Carry only record links, whose model and id preserve their read proof."""

        session_key = EvidenceReference(model=session["model"], id=session["id"]).named_record
        candidates: dict[tuple[str, str], tuple[EvidenceReference, str]] = {}
        for update in effective:
            tool = self._tool_update(update)
            if tool is not None and isinstance(sources := tool[2], dict):
                for ref, label in self._source_references(sources.get("references")):
                    if ref.named_record != session_key:
                        candidates.setdefault(ref.named_record, (ref, label))
        labels = dict(candidates.values())
        for ref in readable_evidence(list(labels), actor, ignore_missing_models=True):
            yield AgentResultReference(model=ref.model, id=ref.id, label=labels[ref].strip()[:SOURCE_LABEL_MAX_CHARS])

    def matches_context(self, context: Mapping[str, Any], *, actor: Any) -> bool:
        """Let the current author verify the turn's subject without exposing its context."""

        self.require_author(actor)
        return _matches_retained_context(self, context)

    def tool_progress(self, *, actor: Any) -> tuple[tuple[str | None, str | None], ...]:
        """Include unnamed historical updates in the author's progress without assigning a tool key."""

        self.require_author(actor)
        saved = type(self)._base_manager.using(self._state.db).only("status", "updates").get(pk=self.pk)
        return tuple(
            (
                call.title,
                TOOL_OUTCOME_UNKNOWN
                if (call.field_meta or {}).get(TOOL_OUTCOME_META) == TOOL_OUTCOME_UNKNOWN
                else call.status,
            )
            for call in map(ToolCallUpdate.model_validate, saved._folded_tool_calls())
        )

    def view_in_effect(self) -> dict[str, Any]:
        """Return the view this conversation last attached, up to and including this turn.

        The web chat attaches a view to a prompt only when it differs from the one it last sent, so a
        prompt without a view inherits the latest earlier one of its conversation. The value is the
        retained ``context`` as posted; a caller decides how far it applies (``readable_viewed_record``).
        """

        if self.context:
            return dict(self.context)
        earlier = (
            type(self).objects.system_context(reason="agents.turn.view_in_effect")
            .filter(session_id=self.session_id, index__lt=self.index)
            .exclude(context={})
            .order_by("-index")
            .values_list("context", flat=True)
            .first()
        )
        return dict(earlier or {})

    def tool_calls(self, *names: str) -> tuple[ToolCall, ...]:
        """Return named ACP calls in call order, optionally selecting by tool key (``title``).

        Only selected calls are validated. An untitled opening can supply
        progress but cannot identify a tool for grounding.
        """

        return tuple(
            ToolCall.model_validate(call)
            for call in self._folded_tool_calls()
            if call.get("title") and (not names or call["title"] in names)
        )

    def _folded_tool_calls(self) -> Iterable[dict[str, Any]]:
        """Fold the effective journal from each proposal or historical standalone opening.

        ACP reads a null or omitted field as unchanged.
        """

        calls: dict[str, dict[str, Any]] = {}
        for update in self.effective_updates():
            ident = update.get("toolCallId")
            if not isinstance(ident, str):
                continue
            if self._opens_call(update) or (update.get("sessionUpdate") == "tool_call_update" and ident in calls):
                provided = {key: value for key, value in update.items() if value is not None}
                calls.setdefault(ident, {}).update(provided)
        return calls.values()

    def change_related_records(self) -> tuple[RecordRef, ...]:
        """Name the session without loading its guarded relation, including on delete."""

        model = type(self).session.field.related_model
        return (RecordRef.from_model(model, self.session_id),)

    def delete_blocker(self, *, cascaded: bool = False) -> str | None:
        """Refuse deletion of claimed work, including work parked on approval, wherever the delete started."""

        del cascaded
        return ACTIVE_TURN_DELETE_MESSAGE if self.status in ACTIVE_TURN_STATUSES else None

    @transition(
        status,
        source=TurnStatus.PENDING,
        target=TurnStatus.RUNNING,
        on_success=save_state,
    )
    def mark_running(self, *, token: UUID, started_at: datetime | None = None) -> None:
        """Claim this pending turn and stamp its lease in the same update.

        Governed claims use the database instant admitted under lock.
        Ordinary claims take database time in this update.
        A second update would make PostgreSQL recheck the unchanged creator
        FK at commit while creator deletion can be waiting for this session.
        """

        self.attempt += 1
        self.claim_token = token
        start = started_at or Now()
        self.started_at = start
        self.deadline_at = start + min(TURN_LEASE, task_claim_lease())
        self.error = ""
        self.transition_fields = {"error", "attempt", "claim_token", "started_at", "deadline_at"}

    @transition(status, source=TurnStatus.RUNNING, target=TurnStatus.COMPLETED, on_success=save_state)
    def mark_completed(self) -> None:
        """Publish completion separately from the answer and journal."""

        self.transition_fields = {"updated_at"}

    @transition(status, source=TurnStatus.RUNNING, target=TurnStatus.FAILED, on_success=save_state)
    def mark_failed(self) -> None:
        """Publish failure with any companion fields prepared by the session."""

    @transition(status, source=TurnStatus.RUNNING, target=TurnStatus.STOPPING, on_success=save_state)
    def mark_stopping(self) -> None:
        """Stop this claim without extending its existing deadline."""

        self.deadline_at = Least(models.F("deadline_at"), Now() + TURN_STOP_GRACE)
        self.transition_fields = {"deadline_at"}

    @transition(
        status,
        source=[TurnStatus.PENDING, TurnStatus.STOPPING, TurnStatus.AWAITING_APPROVAL],
        target=TurnStatus.CANCELED,
        on_success=save_state,
    )
    def mark_canceled(self, *, refusal: str = "") -> None:
        """Cancel this turn, recording a refusal only when admission denied the start."""

        self.admission_refusal = refusal
        self.transition_fields = {"updated_at", "admission_refusal"} if refusal else {"updated_at"}
