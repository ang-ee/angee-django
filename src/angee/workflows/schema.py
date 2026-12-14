"""Execution resources, monitor-readable authoring and manager-backed actions."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db.models import F, Prefetch
from django.db.models.lookups import IsNull
from rebac.graphql.strawberry_django import optimize
from rebac.resources import model_for_resource_type
from strawberry import auto
from strawberry.scalars import JSON
from strawberry_django.auth.utils import get_current_user
from strawberry_django.optimizer import OptimizerStore
from strawberry_django.queryset import run_type_get_queryset

from angee.base.implementations import resolve_all_impl_classes
from angee.base.models.base import record_display_label
from angee.base.models.identity import public_id_for
from angee.base.permissions import relation_read_queryset, require_rebac_queryset
from angee.base.prefetch import prefetched
from angee.decisions.schema import DecisionType
from angee.graphql.actions import (
    ActionResult,
    action_guard,
    authorized_action_target,
    authorized_permission_target,
)
from angee.graphql.capabilities import permission_expression, permissions_field
from angee.graphql.data.hasura import (
    AngeeHasuraWriteBackend,
    declared_hasura_resource_fields,
    hasura_model_resource,
    optimize_selection,
)
from angee.graphql.ids import PublicID, optional_public_id, require_instance_for_id
from angee.graphql.impl import ImplChoice
from angee.graphql.node import AngeeNode
from angee.graphql.related_counts import RelatedCount
from angee.graphql.relations import (
    RECORD_REFERENCE_READ,
    RecordReferenceNode,
    actor_scoped_to_many,
    actor_scoped_to_one,
    record_reference_targets,
)
from angee.graphql.subscriptions import changes
from angee.iam.identity import user_public_id
from angee.iam.schema import UserType
from angee.provenance.evidence import readable_evidence
from angee.workflows.definition import Body, Definition, DefinitionInvalid, Issue
from angee.workflows.managers import StepRunQuerySet
from angee.workflows.models import RunGraphNode
from angee.workflows.states import RunOrigin, StepRunStatus, WaitingKind
from angee.workflows.steps import Step
from angee.workflows.timeline import RECORD_RUN_LIMIT, TimelineSelection, run_summary, waits_prefetch
from angee.workflows.triggers import DelegationTarget

strawberry.enum(cast(Any, RunOrigin))
strawberry.enum(cast(Any, StepRunStatus))
strawberry.enum(cast(Any, WaitingKind))

Workflow = apps.get_model("workflows", "Workflow")
WorkflowVersion = apps.get_model("workflows", "WorkflowVersion")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")
StepRun = apps.get_model("workflows", "StepRun")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRecord = apps.get_model("workflows", "StepRecord")
StepWatch = apps.get_model("workflows", "StepWatch")
Decision = apps.get_model("decisions", "Decision")
Trigger = apps.get_model("workflows", "Trigger")
TriggerEvent = apps.get_model("workflows", "TriggerEvent")
_RUN_POLICY_VERSION = WorkflowRun.policy_version_prefetch()
# Load the explicit run queryset before its custom policy relation can load an implicit run.
_STEP_POLICY_VERSION: list[str | Prefetch] = ["run", WorkflowRun.policy_version_prefetch("run__")]
_RUN_LABEL = {"_workflow_name": F("version__workflow__name")}
_REPROCESS_DETAIL_DESCRIPTION = (
    "Per-record execution-plan projection for detail forms; costs queries for each selected step."
)


_GRAPH_STEP_RUNS = "_graph_step_runs"
_NOTE_ATTEMPTS = "_note_attempts"


def _note_attempt_rows() -> Any:
    """The attempt columns a note read needs, in attempt order; the step's read rule already admitted them."""
    return StepAttempt.system_queryset().only("step_run_id", "number", "notes").order_by("number")


def _note_attempts(info: strawberry.Info) -> Prefetch:
    """Read the listed steps' own attempt notes once."""
    return Prefetch("attempts", queryset=_note_attempt_rows(), to_attr=_NOTE_ATTEMPTS)


def _reused_note_attempts(info: strawberry.Info) -> Prefetch:
    """A reprocessed row reuses another row's result, so its notes are that row's attempts'."""
    return Prefetch("reused_from__attempts", queryset=_note_attempt_rows(), to_attr=_NOTE_ATTEMPTS)


def _graph_step_runs(info: strawberry.Info) -> Prefetch:
    """Read the listed runs' declared node rows once, with what their selected step fields need."""
    actor = get_current_user(info)
    rows = cast("StepRunQuerySet[Any]", require_rebac_queryset(StepRun, actor=actor)).nodes()
    return Prefetch(
        "step_runs", queryset=optimize(rows, info, store=OptimizerStore.with_hints(only=["run_id"])),
        to_attr=_GRAPH_STEP_RUNS,
    )


def _run_graphs(info: strawberry.Info) -> Prefetch:
    """Read the listed runs' topologies once for the reader."""
    return WorkflowRun.graphs_prefetch(get_current_user(info))


def _map_steps(info: strawberry.Info) -> Prefetch:
    """Optimize the selected map items under the same reader as their parent list."""
    rows = require_rebac_queryset(StepRun, actor=get_current_user(info))
    return Prefetch(
        "_map_steps",
        queryset=optimize(rows, info, store=OptimizerStore.with_hints(only=["run_id", "node_key"])),
        to_attr="_readable_map_steps",
    )


def _run_waits(info: strawberry.Info) -> Prefetch:
    """Read the listed runs' waiting rows once, with the questions the reader may read."""
    return waits_prefetch(get_current_user(info))


def _run_cancel(info: strawberry.Info) -> Prefetch:
    """Read the listed runs' cancel facts once for the reader."""
    return WorkflowRun.cancel_prefetch(get_current_user(info))


@strawberry_django.type(Workflow)
class WorkflowType(AngeeNode):
    """Workflow identity with draft fields governed by native REBAC redaction."""

    display_name: str = strawberry_django.field(resolver=AngeeNode.display_name, only=["name"])
    key: auto
    name: auto
    description: auto
    subject_model: auto
    permissions = permissions_field(('read', "write", 'comment', 'publish'))

    @strawberry_django.field(only=["id"])
    def editable_fields(self) -> list[str]:
        """Project which identity fields the workflow still lets a person change."""

        return cast(list[str], cast(Any, self).editable_fields)
    draft: JSON | None
    draft_revision: int | None
    layout: JSON | None

    published: WorkflowVersionType | None = actor_scoped_to_one("published")


@strawberry_django.type(WorkflowVersion)
class WorkflowVersionType(AngeeNode):
    """The immutable graph selected by an admitted run."""

    display_name: str = strawberry_django.field(resolver=AngeeNode.display_name, only=["number"])
    number: auto
    document: JSON
    content_hash: auto
    created_at: auto
    published_by: UserType | None = actor_scoped_to_one("published_by")
    workflow: WorkflowType | None = actor_scoped_to_one("workflow")

    @strawberry_django.field(only=["document"])
    def input_schema(self) -> JSON | None:
        """Project the definition's admission contract for manual start forms.

        A published graph whose step classes are no longer registered has no
        contract and cannot be started; it projects null instead of failing the list.
        """
        try:
            return cast(Any, self).definition.input_schema
        except ImproperlyConfigured:
            return None


@strawberry_django.type(WorkflowRun)
class WorkflowRunType(RecordReferenceNode):
    """Execution state, admission and result visible through the run's policy."""

    display_name: str = strawberry_django.field(
        resolver=AngeeNode.display_name, annotate=_RUN_LABEL, only=["version_id"],
    )
    workflow_name: str = strawberry_django.field(annotate=_RUN_LABEL, only=["version_id"])
    """The run's workflow by name, readable with the run, as its own name carries it."""
    version: WorkflowVersionType | None = actor_scoped_to_one("version")
    parent_step: StepRunType | None = actor_scoped_to_one("parent_step")
    reprocess_of: WorkflowRunType | None = actor_scoped_to_one("reprocess_of")
    trigger_event: TriggerEventType | None = actor_scoped_to_one("trigger_event")
    records: list[StepRecordType] = actor_scoped_to_many("records")
    step_runs: list[StepRunType] = actor_scoped_to_many("step_runs")
    run_as: UserType | None = actor_scoped_to_one("run_as")
    status: auto
    origin: RunOrigin
    @strawberry_django.field(only=["input", "version_id"], prefetch_related=[_RUN_POLICY_VERSION])
    def input(self, info: strawberry.Info) -> JSON | None:
        """Keep non-reference input and check each source's declared model read policy.

        Null when the reader may not see the input: an unreadable reference or a
        retained step whose implementation is gone occupies the whole input.
        """
        run = cast(Any, self)
        definition = run.policy_version.definition
        readable = readable_evidence(definition.input_evidence(run.input), get_current_user(info))
        return definition.redacted_input(run.input, {(ref.model.lower(), ref.id) for ref in readable})
    output: JSON
    outcome: auto
    outcome_label: str = strawberry_django.field(
        only=["outcome", "version_id"], prefetch_related=[_RUN_POLICY_VERSION],
    )
    outcome_reads_as: str = strawberry_django.field(
        only=["outcome", "version_id"], prefetch_related=[_RUN_POLICY_VERSION],
    )
    """How a reader takes the run's result: ``success``, ``neutral`` or ``attention``, as the workflow declares it."""
    error: str | None
    failure_reason: str | None = strawberry_django.field(only=["outcome", "error", "output"])

    @strawberry_django.field(
        only=["status", "outcome", "error", "output", "version_id"],
        prefetch_related=[_RUN_POLICY_VERSION, _run_waits],
    )
    def summary(self) -> str:
        """Where the run stands in one line of words: its outcome, or what it waits on and how far it is."""
        return run_summary(self)

    permissions = permissions_field(("write",))
    hold: str | None = strawberry_django.field(annotate={"_hold": WorkflowRun.hold_expression()})
    request_key: auto
    created_at: auto
    updated_at: auto
    finished_at: auto
    stopped_at: auto

    @strawberry_django.field(
        only=["version_id", "status", "stopped_at"], prefetch_related=[_RUN_POLICY_VERSION, _run_graphs],
    )
    def graph(self, info: strawberry.Info) -> WorkflowRunGraph | None:
        """Read the run's bounded topology; its nodes name their step rows in ``graph_step_runs``.

        A run list reads every run's topology once. Null when the reader can no
        longer read the run, for example once it was unshared after the list was
        read; the rest of the list still resolves.
        """
        return cast("WorkflowRunGraph | None", cast(Any, self).graph(get_current_user(info)))

    @strawberry_django.field(prefetch_related=[_graph_step_runs])
    def graph_step_runs(self, info: strawberry.Info) -> list[StepRunType]:
        """The run's declared node rows, which its graph's nodes name by ``step_run_id``.

        A run list reads every run's rows once, with what the selected step fields
        need; a run read another way reads its own rows the same way.
        """
        rows = prefetched(cast(Any, self), _GRAPH_STEP_RUNS, lambda: _graph_step_runs(info))
        return cast(list[StepRunType], rows)

    @strawberry_django.field(only=["status", "stopped_at"], prefetch_related=[_run_cancel])
    def can_cancel(self, info: strawberry.Info) -> bool:
        """Project the model's viewer-specific cancellation predicate, read once for a run list."""
        return bool(cast(Any, self).can_cancel(get_current_user(info)))

    @strawberry_django.field(only=["status", "version_id"])
    def can_reprocess(self, info: strawberry.Info) -> bool:
        """Project the model's viewer-specific replacement admission predicate."""
        return bool(cast(Any, self).can_reprocess(get_current_user(info)))

    subject_model: str | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_model, only=["subject_content_type_id", "subject_object_id"],
        annotate=RECORD_REFERENCE_READ,
    )
    subject_id: PublicID | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_id, only=["subject_content_type_id", "subject_object_id"],
        annotate=RECORD_REFERENCE_READ,
    )
    subject_label: str | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_label, only=["subject_content_type_id", "subject_object_id"],
        annotate=RECORD_REFERENCE_READ,
        prefetch_related=[record_reference_targets],
    )


@strawberry.type
class StepNoteType:
    """Reader-facing outcome notes, validated by the step context."""

    tone: str
    message: str
    attempt: int
    kind: str = ""
    data: JSON | None = None


@strawberry.type
class StepOutputSizeType:
    """How big a step's answer is, without sending it: ``items`` counts its list, ``fields`` its fields."""

    kind: str
    count: int


@strawberry_django.type(StepRun)
class StepRunType(AngeeNode):
    """A node's retained execution and wait state; transitions use actions."""

    display_name: str = strawberry_django.field(
        resolver=AngeeNode.display_name,
        only=["node_key", "map_index", "input", "run_id"], prefetch_related=_STEP_POLICY_VERSION,
    )
    label: str = strawberry_django.field(
        only=["node_key", "map_index", "input", "run_id"], prefetch_related=_STEP_POLICY_VERSION,
    )
    run: WorkflowRunType | None = actor_scoped_to_one("run")
    child_runs: list[WorkflowRunType] = actor_scoped_to_many("child_runs")
    awaited_run: WorkflowRunType | None = actor_scoped_to_one("awaited_run")
    decision: DecisionType | None = actor_scoped_to_one("decision")
    attempts: list[StepAttemptType] = actor_scoped_to_many("attempts")
    records: list[StepRecordType] = actor_scoped_to_many("records")
    watches: list[StepWatchType] = actor_scoped_to_many("watches")
    node_key: auto
    node_label: str = strawberry_django.field(only=["node_key", "run_id"], prefetch_related=_STEP_POLICY_VERSION)
    rank: auto
    map_index: auto
    is_mapped: bool = strawberry_django.field(only=["node_key"])
    is_map: bool = strawberry_django.field(only=["node_key", "run_id"], prefetch_related=_STEP_POLICY_VERSION)
    map_total: int = strawberry_django.field(
        only=["node_key", "run_id"], annotate={"_map_total": StepRun.map_total_expression()},
        prefetch_related=_STEP_POLICY_VERSION,
    )
    map_settled: int = strawberry_django.field(annotate={"_map_settled": StepRun.map_settled_expression()})
    status: auto
    waiting_kind: auto
    wait_reason: auto
    attempt: auto
    page_index: auto
    retries: auto
    dispatches: auto
    deadline_at: auto
    wake_at: auto
    dispatched_at: auto
    input: JSON
    output: JSON
    failure_reason: str | None = strawberry_django.field(
        only=["status"], annotate={"_failure_reason": StepRun.failure_reason_expression()},
    )
    outcome: auto
    outcome_label: str = strawberry_django.field(
        only=["node_key", "outcome", "run_id"], prefetch_related=_STEP_POLICY_VERSION,
    )
    state: JSON
    hold: str | None = strawberry_django.field(annotate={"_hold": StepRun.hold_expression()})
    created_at: auto
    updated_at: auto

    @strawberry_django.field(only=["output"])
    def output_size(self) -> StepOutputSizeType | None:
        """The answer's size for a list of items: its list's length (its own, or its one list field's), else its
        field count; ``None`` for a scalar or an empty answer. The answer itself is read one item at a time."""
        output = cast(Any, self).output
        if isinstance(output, list):
            return StepOutputSizeType(kind="items", count=len(output))
        if not isinstance(output, dict) or not output:
            return None
        lists = [value for value in output.values() if isinstance(value, list)]
        if lists:
            return StepOutputSizeType(kind="items", count=len(lists[0]))
        return StepOutputSizeType(kind="fields", count=len(output))

    @strawberry_django.field(only=["reused_from_id"], prefetch_related=[_note_attempts, _reused_note_attempts])
    def notes(self) -> list[StepNoteType]:
        """Every attempt's notes in order, each told with its attempt number; a reused row reads the row that ran."""
        step = cast(Any, self)
        own = getattr(step, _NOTE_ATTEMPTS)
        ran = step.reused_from if not own and step.reused_from_id is not None else step
        return [
            StepNoteType(**note, attempt=attempt.number)
            for attempt in getattr(ran, _NOTE_ATTEMPTS) for note in attempt.notes
        ]

    @strawberry_django.field(only=["node_key", "run_id"], prefetch_related=_map_steps)
    def map_steps(self, info: strawberry.Info) -> list[StepRunType]:
        """Map item execution stays beneath its authored parent in the timeline."""
        return prefetched(cast(Any, self), "_readable_map_steps", partial(_map_steps, info))

    @strawberry_django.field(
        only=["status", "waiting_kind", "node_key", "run_id"], prefetch_related=_STEP_POLICY_VERSION,
    )
    def can_retry(self, info: strawberry.Info) -> bool:
        """Project the same model rule checked by the retry action."""
        return bool(cast(Any, self).can_retry(get_current_user(info)))

    @strawberry_django.field(
        only=["status", "node_key", "run_id"], prefetch_related=_STEP_POLICY_VERSION,
        description=_REPROCESS_DETAIL_DESCRIPTION,
    )
    def can_reprocess_from(self, info: strawberry.Info) -> bool:
        """Per-record action check for a detail form; queries execution policy for each step."""
        return bool(cast(Any, self).can_reprocess_from(get_current_user(info)))

    @strawberry_django.field(
        only=["status", "node_key", "run_id"], prefetch_related=_STEP_POLICY_VERSION,
        description=_REPROCESS_DETAIL_DESCRIPTION,
    )
    def reprocess_reruns(self) -> list[str]:
        """Per-record execution-plan preview for a detail confirmation; queries each step's run."""
        return list(cast(Any, self).reprocess_reruns)

    @strawberry_django.field(
        only=["status", "node_key", "run_id"], prefetch_related=_STEP_POLICY_VERSION,
        description=_REPROCESS_DETAIL_DESCRIPTION,
    )
    def reprocess_requires_duplicate_acknowledgement(self) -> bool:
        """Per-record duplicate-effect check for a detail confirmation; queries each step's run."""
        return bool(cast(Any, self).reprocess_requires_duplicate_acknowledgement)

    @strawberry_django.field(
        only=["node_key", "page_index", "run_id"],
        annotate={"_effect_started": lambda info: StepRun.effect_started_expression()},
        prefetch_related=_STEP_POLICY_VERSION,
    )
    def requires_duplicate_acknowledgement(self) -> bool:
        """Read the step owner's current-page effect marker predicate."""
        return bool(cast(Any, self).requires_duplicate_acknowledgement)


@strawberry_django.type(StepAttempt)
class StepAttemptType(AngeeNode):
    """One claim's timing, effect marker, failure and operator acknowledgment."""

    display_name: str = strawberry_django.field(resolver=AngeeNode.display_name, only=["number"])
    step_run: StepRunType | None = actor_scoped_to_one("step_run")
    number: auto
    page_index: auto
    started_at: auto
    finished_at: auto
    result: auto
    error: str | None
    stacktrace: str | None
    effect_started_at: auto

    @strawberry_django.field(only=["notes", "number"])
    def notes(self) -> list[StepNoteType]:
        """This attempt's reader-facing notes."""
        attempt = cast(Any, self)
        return [StepNoteType(**note, attempt=attempt.number) for note in attempt.notes]

    @strawberry_django.field(only=["acknowledged_by_id"])
    def acknowledged_by(self) -> PublicID | None:
        """Return the operator's public identity without exposing a user row."""
        return optional_public_id(user_public_id(cast(Any, self).acknowledged_by_id))


@strawberry.type
class WorkflowRunGraphOutcome:
    """A frozen outcome label attached to a graph port."""

    outcome: str
    label: str


@strawberry.type
class WorkflowRunGraphStatusCount:
    """Exact item cardinality in one execution state."""

    status: StepRunStatus
    count: int


@strawberry.type
class WorkflowRunGraphBody:
    """A map's published body step, read-only: its step, its config and the form that config fills."""

    step: str
    step_label: str
    config: JSON | None
    """Null unless the reader can read the run's version; a record the reader cannot read is nulled in it."""
    config_schema: JSON | None


@strawberry.type
class WorkflowRunGraphNode:
    """Published topology composed with one summary row and complete item counts."""

    item_counts: list[WorkflowRunGraphStatusCount]
    item_attempts: int
    plan: str

    @strawberry.field
    def step_run_id(self) -> PublicID | None:
        """Name this node's step row among the run's ``graph_step_runs``; null before the node ran."""
        row = cast(RunGraphNode, self).step_run
        return optional_public_id(row.sqid if row is not None else None)

    @strawberry.field
    def key(self) -> str:
        """Expose the definition owner's node identity."""
        return cast(RunGraphNode, self).node.key

    @strawberry.field
    def label(self) -> str:
        """Expose the published node label."""
        return cast(RunGraphNode, self).node.label

    @strawberry.field
    def step_label(self) -> str:
        """Expose the definition owner's implementation label."""
        return cast(RunGraphNode, self).node.step_label

    @strawberry.field
    def rank(self) -> int:
        """Expose deterministic execution order."""
        return cast(RunGraphNode, self).node.rank

    @strawberry.field
    def body_key(self) -> str | None:
        """Identify the optional item execution node."""
        return cast(RunGraphNode, self).node.body_key

    @strawberry.field
    def body(self, info: strawberry.Info) -> WorkflowRunGraphBody | None:
        """The step a map runs for each item, as its version published it; null for other nodes.

        Its config and form follow the version's own read, as ``WorkflowVersionType.document`` does,
        and each record the config names that the reader cannot read reads as null.
        """
        node = cast(RunGraphNode, self)
        body = node.node.body
        if body is None:
            return None
        config = schema = None
        actor = get_current_user(info)
        run = node.run
        versions = relation_read_queryset(WorkflowVersion, WorkflowVersion._default_manager.all())
        if run is not None and versions.filter(pk=run.version_id).exists():
            definition = run.policy_version.definition
            readable = readable_evidence(list(definition.body_config_evidence(node.node.key)), actor)
            config, schema = definition.redacted_body_config(
                node.node.key, {(ref.model.lower(), ref.id) for ref in readable})
        return WorkflowRunGraphBody(step=body.step, step_label=body.step_label, config=config, config_schema=schema)

    @strawberry.field
    def outcomes(self) -> list[WorkflowRunGraphOutcome]:
        """Expose the definition owner's named ports as a typed collection."""
        return [WorkflowRunGraphOutcome(outcome=key, label=label)
                for key, label in cast(RunGraphNode, self).node.outcomes.items()]


@strawberry.type
class WorkflowRunGraphEdge:
    """One published route with its retained execution evidence."""

    source: str
    outcome: str
    target: str
    taken: bool
    item_count: int | None = strawberry.field(
        description=(
            "Items a taken edge carried: into a map, the items it admitted; otherwise the length of the "
            "source's `items` output list. Null when not taken or not known."
        ),
    )


@strawberry.type
class WorkflowRunGraph:
    """Frozen topology with actor-scoped execution resources and item summaries."""

    nodes: list[WorkflowRunGraphNode]
    edges: list[WorkflowRunGraphEdge]


@strawberry_django.type(StepWatch)
class StepWatchType(RecordReferenceNode):
    """A waiting step's reference, visible through its execution read policy."""

    step_run: StepRunType | None = actor_scoped_to_one("step_run")

    record_model: str | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_model, only=["content_type_id", "object_id"],
        annotate=RECORD_REFERENCE_READ,
    )
    record_id: PublicID | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_id, only=["content_type_id", "object_id"],
        annotate=RECORD_REFERENCE_READ,
    )


@strawberry_django.type(StepRecord)
class StepRecordType(RecordReferenceNode):
    """A step's labeled reference to a record, governed by its execution policy."""

    display_name: str = strawberry_django.field(resolver=AngeeNode.display_name, only=["label"])
    run: WorkflowRunType | None = actor_scoped_to_one("run")
    step_run: StepRunType | None = actor_scoped_to_one("step_run")
    operation: auto
    label: auto
    created_at: auto

    record_model: str | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_model, only=["content_type_id", "object_id"],
        annotate=RECORD_REFERENCE_READ,
    )
    record_id: PublicID | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_id, only=["content_type_id", "object_id"],
        annotate=RECORD_REFERENCE_READ,
    )


@strawberry.type
class TriggerGrantType:
    """One direct source grant held by a workflow principal."""

    resource_type: str
    resource_id: str
    relation: str
    relation_label: str
    target_kind: str
    target_label: str | None


@strawberry.type
class TriggerEnablePreviewType:
    """The source grants and workflow monitor readers disclosed before enabling."""

    grants: list[str]
    run_readers: list[str]


@strawberry_django.type(Trigger)
class TriggerType(AngeeNode):
    """A workflow's editable event admission policy and server-owned activation."""

    display_name: str = strawberry_django.field(
        resolver=AngeeNode.display_name, only=["source", "model_label", "recurrence"],
    )
    workflow: WorkflowType | None = actor_scoped_to_one("workflow")
    source: auto
    model_label: auto
    source_model: str = strawberry_django.field(only=["source", "model_label"])
    condition: JSON
    recurrence: auto
    recurrence_start: auto
    recurrence_zone: auto
    enabled: auto
    enabled_at: auto
    next_occurrence_at: auto
    disabled_reason: auto

    @strawberry_django.field
    def enable_preview(self, info: strawberry.Info) -> TriggerEnablePreviewType | None:
        """Show expected grants and inherited run readers only to eligible enablers."""
        preview = Trigger.objects.enable_preview(cast(Any, self), actor=get_current_user(info))
        return (TriggerEnablePreviewType(grants=list(preview.grants), run_readers=list(preview.run_readers))
                if preview is not None else None)

    @strawberry_django.field
    def grants(self, info: strawberry.Info) -> list[TriggerGrantType]:
        """List live direct tuples; reveal a target label only through readable rows."""
        actor = get_current_user(info)
        rows = cast(Any, self).granted_relationships(actor=actor)
        targets = [DelegationTarget.from_stored({
            "resource_type": str(row.resource_type), "resource_id": str(row.resource_id),
            "relation": str(row.relation),
        }) for row in rows]
        labels: dict[tuple[str, str], str] = {}
        for resource_type in sorted({str(row.resource_type) for row in rows}):
            model = model_for_resource_type(resource_type)
            if model is None or not model._meta.managed:
                continue
            visible = model.objects.with_actor(actor)
            ids = [str(row.resource_id) for row in rows if row.resource_type == resource_type]
            for target in visible.filter(pk__in=ids):
                labels[(resource_type, str(target.pk))] = record_display_label(target)
        return [
            TriggerGrantType(
                resource_type=target.resource.resource_type, resource_id=str(target.resource.resource_id),
                relation=target.relation, relation_label=target.relation_label(),
                target_kind=target.target_kind(),
                target_label=labels.get((target.resource.resource_type, str(target.resource.resource_id))),
            )
            for target in targets
        ]

    @strawberry_django.field
    def can_edit(self, info: strawberry.Info) -> bool:
        """Expose the permission owner's current write decision to authoring forms."""
        return bool(cast(Any, self).with_actor(get_current_user(info)).has_access("write"))


@strawberry_django.type(TriggerEvent)
class TriggerEventType(RecordReferenceNode):
    """Durable admission evidence with a started run until that run is pruned."""

    trigger: TriggerType | None = actor_scoped_to_one("trigger")
    started_run: WorkflowRunType | None = actor_scoped_to_one("started_run")
    occurs_at: auto
    changed_at: auto
    evaluated_at: auto
    admitted_at: auto
    skipped_at: auto
    rejection: auto

    record_model: str | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_model, only=["record_content_type_id", "record_object_id"],
        annotate=RECORD_REFERENCE_READ,
    )
    record_id: PublicID | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_id, only=["record_content_type_id", "record_object_id"],
        annotate=RECORD_REFERENCE_READ,
    )


_WORKFLOW_RESOURCE = hasura_model_resource(
    WorkflowType,
    model=Workflow,
    filterable=["id", "name", "key", "subject_model", "can_start", "is_published"],
    record_search_fields=("name", "key"),
    sortable=["key", "name", "created_at"],
    aggregatable=["id"],
    # A workflow starts in the Studio: its key, name and description; the graph is the draft the Studio saves.
    insertable=["key", "name", "description", "subject_model"],
    # The subject model stays updatable only until the first version; the model refuses it after.
    updatable=["name", "description", "subject_model"],
    delete=False,
    filter_expressions={
        "can_start": partial(permission_expression, name="comment"),
        "is_published": IsNull(F("published_id"), False),
    },
)
_VERSION_RESOURCE = hasura_model_resource(
    WorkflowVersionType,
    model=WorkflowVersion,
    filterable=["id", "workflow", "number"],
    sortable=["number", "created_at"],
    aggregatable=["id"],
    insert=False,
    update=False,
    delete=False,
)
_RUN_RESOURCE = hasura_model_resource(
    WorkflowRunType,
    model=WorkflowRun,
    filterable=[
        "id",
        "version__workflow__name",
        "version",
        "version__workflow",
        "version__workflow__key",
        "parent_step",
        "parent_step__run",
        "run_as",
        "status",
        "origin",
        "outcome",
        "reprocess_of",
        "trigger_event",
        "created_at",
        "finished_at",
        "hold",
        "is_incident",
    ],
    record_search_fields=("version__workflow__name", "version__workflow__key"),
    filter_expressions={"hold": WorkflowRun.hold_expression(), "is_incident": WorkflowRun.incident_expression()},
    record_ref_filters=("subject_model", "subject_id"),
    record_ref_requires_read=True,
    sortable=["created_at", "updated_at", "finished_at", "status"],
    aggregatable=["id"],
    groupable=["status", "origin", "outcome", "version__workflow", "version__workflow__name"],
    insert=False,
    update=False,
    delete=False,
)
_STEP_RESOURCE = hasura_model_resource(
    StepRunType,
    model=StepRun,
    filterable=[
        "id",
        "run",
        "decision",
        "awaited_run",
        "node_key",
        "map_index",
        "status",
        "waiting_kind",
        "hold",
        "outcome",
    ],
    record_search_fields=("node_key",),
    sortable=["rank", "created_at", "node_key", "map_index", "deadline_at", "wake_at"],
    aggregatable=["id"],
    groupable=["status", "waiting_kind"],
    filter_expressions={"hold": StepRun.hold_expression()},
    insert=False,
    update=False,
    delete=False,
)
_ATTEMPT_RESOURCE = hasura_model_resource(
    StepAttemptType,
    model=StepAttempt,
    filterable=["id", "step_run", "number", "result", "acknowledged_by"],
    sortable=["number", "started_at", "finished_at"],
    aggregatable=["id"],
    insert=False,
    update=False,
    delete=False,
)
_RECORD_RESOURCE = hasura_model_resource(
    StepRecordType,
    model=StepRecord,
    filterable=["id", "run", "step_run", "operation", "label"],
    record_search_fields=("label",),
    record_ref_filters=("record_model", "record_id"),
    record_ref_requires_read=True,
    sortable=["created_at", "label"],
    aggregatable=["id"],
    insert=False,
    update=False,
    delete=False,
)
_WATCH_RESOURCE = hasura_model_resource(
    StepWatchType,
    model=StepWatch,
    filterable=["id", "step_run"],
    sortable=["id"],
    aggregatable=["id"],
    insert=False,
    update=False,
    delete=False,
)
_TRIGGER_INSERT = (
    "workflow",
    "source",
    "model_label",
    "condition",
    "recurrence",
    "recurrence_start",
    "recurrence_zone",
    *declared_hasura_resource_fields(Trigger, "hasura_insertable_fields"),
)
_TRIGGER_UPDATE = (
    "source",
    "model_label",
    "condition",
    "recurrence",
    "recurrence_start",
    "recurrence_zone",
    *declared_hasura_resource_fields(Trigger, "hasura_updatable_fields"),
)
_TRIGGER_RESOURCE = hasura_model_resource(
    TriggerType,
    model=Trigger,
    filterable=[
        "id",
        "workflow",
        "source",
        "model_label",
        "enabled",
        *declared_hasura_resource_fields(Trigger, "hasura_filterable_fields"),
    ],
    record_search_fields=("model_label",),
    sortable=["created_at", "updated_at"],
    aggregatable=["id"],
    insertable=_TRIGGER_INSERT,
    updatable=_TRIGGER_UPDATE,
    write_backend=AngeeHasuraWriteBackend(
        Trigger,
        public_id_fields=tuple(
            name
            for name in dict.fromkeys((*_TRIGGER_INSERT, *_TRIGGER_UPDATE))
            if Trigger._meta.get_field(name).is_relation
        ),
    ),
)
_TRIGGER_EVENT_RESOURCE = hasura_model_resource(
    TriggerEventType,
    model=TriggerEvent,
    filterable=["id", "trigger", "started_run", "admitted_at", "skipped_at"],
    record_ref_filters=("record_model", "record_id"),
    record_ref_requires_read=True,
    sortable=["occurs_at", "changed_at", "evaluated_at", "admitted_at"],
    aggregatable=["id"],
    insert=False,
    update=False,
    delete=False,
)


def _start_manual_run(
    info: strawberry.Info, workflow_id: Any, record: Any, input: Any, request_key: str,
) -> "ActionResult":
    """One manual start under the workflow's start scope; the subject is checked against its model."""
    workflow = authorized_permission_target(info, Workflow, workflow_id, 'comment')
    run = WorkflowRun.objects.start(
        workflow, actor=get_current_user(info), subject=record, input=input, request_key=request_key,
    )
    return ActionResult(ok=True, message=f"{workflow.name} started", id=run.sqid)


@strawberry.input
class WorkflowRunSubjectInput:
    """The actor-readable record a manual run works on."""

    model: str
    id: PublicID


@strawberry.type
class WorkflowActionMutation:
    """Operator requests whose authorization and transitions belong to managers."""

    @strawberry.mutation
    @action_guard("Start workflow failed.", camel_case_keys=False)
    def start_workflow_run(
        self, info: strawberry.Info, workflow_id: PublicID, subject: WorkflowRunSubjectInput,
        input: JSON, request_key: str,
    ) -> ActionResult:
        """Admit or replay a manual run through the start and record read scopes."""
        record = authorized_permission_target(info, apps.get_model(subject.model), subject.id, "read")
        return _start_manual_run(info, workflow_id, record, input, request_key)

    @strawberry.mutation
    @action_guard("Start workflow failed.", camel_case_keys=False)
    def start_workflow_run_without_subject(
        self, info: strawberry.Info, workflow_id: PublicID, input: JSON, request_key: str,
    ) -> ActionResult:
        """Admit or replay a manual run of a workflow that works on no record, as its Studio's Run starts it."""
        return _start_manual_run(info, workflow_id, None, input, request_key)

    @strawberry.mutation
    @action_guard("Enable trigger failed.")
    def enable_workflow_trigger(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Enable through its policy owner as the requesting workflow author."""
        trigger = authorized_action_target(info, Trigger, id, "write")
        Trigger.objects.enable(trigger, actor=get_current_user(info))
        return ActionResult(ok=True, message="Trigger enabled.", id=trigger.sqid)

    @strawberry.mutation
    @action_guard("Disable trigger failed.")
    def disable_workflow_trigger(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Stop capturing future changes through the trigger lifecycle owner."""
        trigger = authorized_action_target(info, Trigger, id, "write")
        Trigger.objects.disable(trigger, actor=get_current_user(info))
        return ActionResult(ok=True, message="Trigger disabled.", id=trigger.sqid)

    @strawberry.mutation
    @action_guard("Revoke trigger grant failed.")
    def revoke_workflow_trigger_grant(
        self, info: strawberry.Info, id: PublicID, resource_type: str, resource_id: str, relation: str,
    ) -> ActionResult:
        """Revoke one source grant through the same workflow write gate as enable."""
        trigger = authorized_action_target(info, Trigger, id, "write")
        current = Trigger.objects.revoke_grant(
            trigger, actor=get_current_user(info),
            resource_type=resource_type, resource_id=resource_id, relation=relation,
        )
        return ActionResult(
            ok=True, message=current.disabled_reason or "Trigger grant revoked.", id=trigger.sqid,
        )

    @strawberry.mutation
    @action_guard("Cancel run failed.")
    def cancel_workflow_run(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Cancel one authorized run's open work through the execution owner."""
        run = authorized_action_target(info, WorkflowRun, id, "cancel")
        result = WorkflowRun.objects.cancel(run, actor=get_current_user(info))
        return ActionResult(ok=True, message=result.message)

    @strawberry.mutation
    @action_guard("Reprocess run failed.")
    def reprocess_workflow_run(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Start a replacement for a terminal run as the requesting operator."""
        run = authorized_action_target(info, WorkflowRun, id, "write")
        replacement = WorkflowRun.objects.reprocess(run, actor=get_current_user(info))
        return ActionResult(ok=True, message="Run reprocessed.", id=replacement.sqid)

    @strawberry.mutation
    @action_guard("Reprocess run failed.")
    def reprocess_workflow_run_from_step(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Start a replacement for a terminal run from one of its visible steps as the requesting operator."""
        step_run = authorized_permission_target(info, StepRun, id, "read")
        run = authorized_action_target(info, WorkflowRun, step_run.run.sqid, "write")
        replacement = WorkflowRun.objects.reprocess(run, actor=get_current_user(info), from_node=step_run.node_key)
        return ActionResult(ok=True, message="Run reprocessed from the step.", id=replacement.sqid)

    @strawberry.mutation
    @action_guard("Reprocess run failed.")
    def reprocess_workflow_run_from_step_accepting_duplicate(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Explicitly acknowledge a possible duplicate effect before reprocessing from a step."""
        step_run = authorized_permission_target(info, StepRun, id, "read")
        run = authorized_action_target(info, WorkflowRun, step_run.run.sqid, "write")
        replacement = WorkflowRun.objects.reprocess(
            run, actor=get_current_user(info), from_node=step_run.node_key, accept_duplicate=True,
        )
        return ActionResult(ok=True, message="Run reprocessed with duplicate risk acknowledged.", id=replacement.sqid)

    @strawberry.mutation
    @action_guard("Retry step failed.")
    def retry_step(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Retry a visible step when the operator may write its owning run."""
        step_run = authorized_permission_target(info, StepRun, id, "read")
        authorized_action_target(info, WorkflowRun, step_run.run.sqid, "write")
        StepRun.objects.retry_step(step_run, actor=get_current_user(info))
        return ActionResult(ok=True, message="Step retried.")

    @strawberry.mutation
    @action_guard("Retry step failed.")
    def retry_step_accepting_duplicate(self, info: strawberry.Info, id: PublicID, attempt: int) -> ActionResult:
        """Acknowledge the reviewed attempt's possible duplicate effect before retrying."""
        step_run = authorized_permission_target(info, StepRun, id, "read")
        authorized_action_target(info, WorkflowRun, step_run.run.sqid, "write")
        StepRun.objects.retry_step(
            step_run,
            actor=get_current_user(info),
            accept_duplicate=True,
            expected_attempt=attempt,
        )
        return ActionResult(ok=True, message="Step retried with duplicate risk acknowledged.")


@strawberry.type
class WorkflowStepChoice(ImplChoice):
    """Shared implementation metadata plus step-owned palette and outcome facts."""

    internal: bool
    outcomes: JSON
    input_schema: JSON | None = strawberry.field(
        description="Accepted input; null when only a configured node knows it.",
    )
    output_schema: JSON | None = strawberry.field(
        description="Produced output; null when only a configured node knows it.",
    )
    schema_depends_on_config: bool = strawberry.field(
        description="True when a node's config changes its input or output; a configured node has the exact contract.",
    )
    example: JSON = strawberry.field(
        description="The smallest node of this step that a draft saves: its key and its default config.",
    )

    @classmethod
    def from_step(cls, step: type[Step]) -> WorkflowStepChoice:
        """Build common metadata and workflow facts from one resolved class."""
        choice = step.choice()
        outcomes, _ = Definition.node_outcomes(
            step.key, Body(step=step.key, config=choice.defaults.get("config", {})), [], implementation=step,
        )
        return cls.from_choice(
            choice, internal=step.internal, outcomes=outcomes,
            input_schema=step.unconfigured_schema("input_schema"),
            output_schema=step.unconfigured_schema("output_schema"),
            schema_depends_on_config=step.schema_depends_on_config,
            example={"step": step.key, "config": choice.defaults.get("config", {})},
        )


@strawberry.input
class WorkflowStepConfiguration:
    """One client node identity and the step configuration whose outcomes it needs."""

    node: str
    step: str
    config: JSON


@strawberry.experimental.pydantic.type(model=Issue, all_fields=True)
class WorkflowIssue:
    """Typed projection of the document owner's located diagnostic."""

    path: JSON


@strawberry.type
class WorkflowConfiguredOutcomes:
    """Configured outcomes associated with their stable client node identity."""

    node: str
    outcomes: JSON
    issues: list[WorkflowIssue]
    input_schema: JSON | None = strawberry.field(description="The node's input schema under its config.")
    output_schema: JSON | None = strawberry.field(description="The node's output schema under its config.")


@strawberry.type
class WorkflowStudioQuery:
    """Monitor-readable adapters over the rowless implementation and step owners."""

    @strawberry.field
    def workflow_step_choices(
        self, info: strawberry.Info, id: PublicID, offset: int = 0, limit: int | None = None,
        category: str | None = None, search: str | None = None,
    ) -> list[WorkflowStepChoice]:
        """Offer registered steps in key order, including internal metadata for retained nodes.

        ``offset`` and ``limit`` page the list for a bounded reader, ``category`` keeps one palette
        group, and ``search`` keeps steps whose key, label, category or summary contains it, ignoring
        case; Studio reads it whole.
        """
        authorized_permission_target(info, Workflow, id, 'read')
        needle = (search or "").strip().casefold()

        def wanted(step: type[Step]) -> bool:
            choice = step.choice()
            if category is not None and choice.category != category:
                return False
            text = " ".join((choice.key, choice.label, choice.category, choice.summary)).casefold()
            return needle in text

        steps = sorted((step for step in resolve_all_impl_classes(Step) if wanted(step)), key=lambda step: step.key)
        end = None if limit is None else offset + max(limit, 0)
        return [WorkflowStepChoice.from_step(step) for step in steps[max(offset, 0):end]]

    @strawberry.field
    def workflow_step_outcomes(
        self,
        info: strawberry.Info,
        id: PublicID,
        configurations: list[WorkflowStepConfiguration],
    ) -> list[WorkflowConfiguredOutcomes]:
        """Project each unfinished node through actor-scoped resolution and its owner."""
        authorized_permission_target(info, Workflow, id, 'read')
        return [
            WorkflowConfiguredOutcomes(
                node=node,
                outcomes=cast(JSON, outcomes),
                issues=cast(list[WorkflowIssue], issues),
                input_schema=cast(JSON, input_schema),
                output_schema=cast(JSON, output_schema),
            )
            for node, outcomes, issues, input_schema, output_schema in Workflow.objects.authoring_outcomes(
                [{"node": entry.node, "step": entry.step, "config": entry.config}
                 for entry in configurations],
                actor=get_current_user(info),
            )
        ]


def _count(number: int, noun: str) -> str:
    """``1 node`` or ``2 nodes``: a count for a one-line summary."""
    return f"{number} {noun}{'' if number == 1 else 's'}"


@strawberry.type
class WorkflowDraftAcknowledgement:
    """Whether the draft saved, its revision, a one-line summary, and its diagnostics.

    A blocked save is ``ok: false`` with the unchanged revision and the blocking issues.
    """

    ok: bool
    revision: int
    summary: str
    diagnostics: list[WorkflowIssue]


@strawberry.type
class WorkflowPublication:
    """Published version facts needed to refresh the authoring projection."""

    number: int
    dependents: list[str]
    document: JSON


@strawberry.type
class WorkflowStudioMutation:
    """Thin explicit authoring submissions; managers retain all write policy."""

    @strawberry.mutation
    def save_workflow_draft(
        self,
        info: strawberry.Info,
        id: PublicID,
        draft: JSON,
        layout: JSON,
        expected_revision: int,
        node_keys: JSON | None = None,
    ) -> WorkflowDraftAcknowledgement:
        """Save the authored document and layout against the observed revision."""
        workflow = authorized_permission_target(info, Workflow, id, "write")
        try:
            saved = Workflow.objects.save_draft(
                workflow,
                draft=draft,
                layout=layout,
                expected_revision=expected_revision,
                node_keys=node_keys,
                actor=get_current_user(info),
            )
        except DefinitionInvalid as blocked:
            return WorkflowDraftAcknowledgement(
                ok=False, revision=expected_revision,
                summary=f"Not saved: {_count(len(blocked.issues), 'issue')} must be fixed first.",
                diagnostics=cast(list[WorkflowIssue], blocked.issues),
            )
        nodes = draft.get("nodes") if isinstance(draft, dict) else None
        results = draft.get("results") if isinstance(draft, dict) else None
        return WorkflowDraftAcknowledgement(
            ok=True, revision=saved.revision,
            summary=f"Saved revision {saved.revision}: {_count(len(nodes or {}), 'node')}, "
            f"{_count(len(results or []), 'result')}, {_count(len(saved.issues), 'issue')} to fix before publishing.",
            diagnostics=cast(list[WorkflowIssue], saved.issues),
        )

    @strawberry.mutation
    def publish_workflow(self, info: strawberry.Info, id: PublicID, expected_revision: int) -> WorkflowPublication:
        """Publish the saved revision through its publication owner; the workflow-wide editor role cannot."""
        workflow = authorized_permission_target(info, Workflow, id, "publish")
        published = Workflow.objects.publish(
            workflow,
            expected_revision=expected_revision,
            actor=get_current_user(info),
        )
        return WorkflowPublication(
            number=published.version.number,
            dependents=list(published.dependents),
            document=published.version.document,
        )


_RESOURCES = (
    _WORKFLOW_RESOURCE,
    _VERSION_RESOURCE,
    _RUN_RESOURCE,
    _STEP_RESOURCE,
    _ATTEMPT_RESOURCE,
    _RECORD_RESOURCE,
    _WATCH_RESOURCE,
    _TRIGGER_RESOURCE,
    _TRIGGER_EVENT_RESOURCE,
)

@strawberry.input
class TimelineRecordInput:
    model: str
    id: PublicID


@dataclass
class _TimelineRuns:
    """Every record's runs in one timeline selection, read once by the first ``runs`` resolve."""

    run_ids: tuple[int, ...]
    rows: dict[int, Any] | None = None

    def read(self, info: strawberry.Info) -> dict[int, Any]:
        """The selection's runs oldest first; the native optimizer loads the selected fields once."""
        if self.rows is None:
            rows = WorkflowRun.objects.with_actor(get_current_user(info)).filter(pk__in=self.run_ids)
            selected = run_type_get_queryset(rows.order_by("created_at", "pk"), WorkflowRunType, info)
            self.rows = {run.pk: run for run in optimize_selection(selected, info)}
        return self.rows


@strawberry.type
class RecordTimelineType:
    record_model: str
    record_id: PublicID
    decisions: list[DecisionType]
    run_ids: strawberry.Private[tuple[int, ...]]
    selection_runs: strawberry.Private[_TimelineRuns]

    @strawberry.field
    def runs(self, info: strawberry.Info) -> list[WorkflowRunType]:
        """The record's runs and their readable ancestors, oldest first.

        Every record of the selection shares one read of the run model list, so the
        native optimizer loads the selected run fields, including each run's
        ``graph_step_runs``, once for the whole selection.
        """
        if not self.run_ids:
            return []
        own = set(self.run_ids)
        return [run for pk, run in self.selection_runs.read(info).items() if pk in own]


@strawberry.type
class RecordTimelineSelectionType:
    records: list[RecordTimelineType]
    open_decision_count: int
    has_runs: bool


@strawberry.type
class RecordTimelineQuery:
    @strawberry_django.field
    def record_timeline(
        self, info: strawberry.Info, records: list[TimelineRecordInput], include_runs: bool = True,
        run_limit: int = RECORD_RUN_LIMIT, run: str | None = None,
    ) -> RecordTimelineSelectionType:
        """One read for a record or selection, through the record and run owners.

        ``run`` names one run to list with the first record whatever its age: the one a
        reader opened, which may be older than the newest ``run_limit``.
        """
        if len(records) > 100:
            raise ValidationError("A timeline selection accepts at most 100 records.")
        actor = get_current_user(info)
        concerned = []
        for reference in records:
            model = apps.get_model(reference.model)
            record = require_instance_for_id(model, str(reference.id), queryset=model.objects.with_actor(actor))
            concerned.append(record)
        named = require_instance_for_id(
            WorkflowRun, run, queryset=WorkflowRun.objects.with_actor(actor),
        ) if run else None
        selection = TimelineSelection(concerned, actor, run_limit=run_limit, run=named)
        runs = list(selection.runs) if include_runs else []
        selection_runs = _TimelineRuns(tuple(run.pk for run in runs))
        result = []
        for target, selected_runs, decisions in selection.entries(runs):
            canonical = target.content_type.model_class()
            assert canonical is not None
            result.append(RecordTimelineType(
                record_model=canonical._meta.label,
                record_id=PublicID(public_id_for(canonical, target.object_id)),
                decisions=decisions,
                run_ids=tuple(run.pk for run in selected_runs),
                selection_runs=selection_runs,
            ))
        return RecordTimelineSelectionType(
            records=result,
            open_decision_count=selection.open_decision_count,
            has_runs=bool(runs) if include_runs else selection.runs.exists(),
        )


def related_counts() -> tuple[RelatedCount, ...]:
    """The runs that worked on a record, a run's asked decisions and a decision's asking run.

    Each reads like its Related group's rows: the run owner's ``about`` selection
    the record timeline lists (its newest ``RECORD_RUN_LIMIT`` runs), and the steps
    whose readable decision or run the run and decision pages list.
    """

    return (
        RelatedCount(
            "workflows.runs", lambda record: WorkflowRun.objects.about(record, limit=RECORD_RUN_LIMIT),
            limit=RECORD_RUN_LIMIT,
        ),
        RelatedCount("workflows.decisions", lambda run: StepRun.objects.filter(
            run=run, decision_id__in=Decision.objects.all().scoped().values("pk"),
        ), target="workflows.WorkflowRun"),
        RelatedCount("workflows.run", lambda decision: StepRun.objects.filter(
            decision=decision, run_id__in=WorkflowRun.objects.all().scoped().values("pk"),
        ), target="decisions.Decision"),
    )


schemas = {
    "console": {
        "query": [WorkflowStudioQuery, RecordTimelineQuery, *(resource.query for resource in _RESOURCES)],
        "mutation": [WorkflowStudioMutation, WorkflowActionMutation, _WORKFLOW_RESOURCE.mutation,
                     _TRIGGER_RESOURCE.mutation],
        "subscription": [changes(WorkflowRun, field="workflowRunChanged"), changes(StepRun, field="stepRunChanged")],
        "types": [
            RunOrigin,
            WorkflowType,
            WorkflowVersionType,
            WorkflowRunType,
            StepRunType,
            StepAttemptType,
            StepRecordType,
            StepWatchType,
            TriggerEnablePreviewType,
            TriggerType,
            TriggerEventType,
            *(type_ for resource in _RESOURCES for type_ in resource.types),
        ],
    },
}
"""Console-only execution reads and operator mutations composed by the schema owner."""
