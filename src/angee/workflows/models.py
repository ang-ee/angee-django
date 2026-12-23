"""Abstract definitions and retained workflow execution rows."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import DatabaseError, models, router, transaction
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce, Concat, Length, Now, Substr
from django.db.models.lookups import IsNull
from django.utils.functional import cached_property
from django_compose.models import Composable
from rebac import system_context, to_subject_ref
from rebac.models import active_relationship_model

from angee.base.exceptions import exception_text
from angee.base.fields.implementation import ImplClassField
from angee.base.fields.relations import RetainedGenericRelation
from angee.base.fields.state import StateField
from angee.base.fields.text import DiagnosticTextField, ModelLabelField
from angee.base.models.append_only import AppendOnlyModel, AppendOnlyQuerySet
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import public_id_for
from angee.base.models.merge_references import MergePolicy
from angee.base.models.ownership import OwnerMixin
from angee.base.models.persistence import PersistenceMixin
from angee.base.models.refs import RecordRefMixin
from angee.base.models.roles import role_anchor
from angee.base.models.timestamps import update_fields_with_auto_now
from angee.base.permissions import actor_user_id, require_rebac_queryset, user_subject_ref
from angee.base.prefetch import InstancePrefetch, ReaderBatch, ReaderMemo
from angee.base.querysets import row_lock_paths
from angee.base.refs import RecordRef, generic_pointer_model
from angee.base.serialization import canonical_json, strip_null_bytes
from angee.base.signals import publish_change
from angee.graphql.mixins import ImplementationChoicesMixin
from angee.graphql.schema import GraphQLSchemas
from angee.iam.models import ServiceUserMixin, UserKind
from angee.provenance.contrib.angee.history import HistoryMixin, ModelHistory
from angee.provenance.contrib.angee.managers import AngeeHistoryManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet
from angee.provenance.evidence import EvidenceReference, ReferencePolicy, ReferenceSource, readable_records
from angee.resources.mixins import ResourceLoadMixin
from angee.scheduling.fields import RecurrenceField, TimeZoneField
from angee.scheduling.recurrence import Recurrence
from angee.scheduling.zones import validate_zone_name
from angee.workflows.definition import (
    MAP_BODY_SUFFIX,
    Definition,
    GraphEdge,
    GraphNode,
    ReferenceAdmission,
    SourcedWorkflowExtension,
    declared_node_key,
)
from angee.workflows.managers import (
    PublicationHeld,
    StepAttemptQuerySet,
    StepRecordManager,
    StepRunManager,
    StepWatchManager,
    WorkflowManager,
    WorkflowRunManager,
    WorkflowUnscopedManager,
)
from angee.workflows.resources import TriggerResource, WorkflowDefinitionResource
from angee.workflows.scheduling import get_scheduler
from angee.workflows.signals import notify_run_state_after_commit, run_stopping
from angee.workflows.states import (
    CANCELED_OUTCOME,
    DONE_OUTCOME,
    ERROR_OUTCOME,
    NAME_MAX_LENGTH,
    AttemptResult,
    RecordOperation,
    RunOrigin,
    RunRelation,
    RunStatus,
    StepRunStatus,
    WaitingKind,
)
from angee.workflows.steps import AttemptRecord, Fail, Step
from angee.workflows.subjects import RunSubject
from angee.workflows.transactions import is_lock_timeout, isolate_failure
from angee.workflows.triggers import (
    SCHEDULE_PAGE_LIMIT,
    DelegationTarget,
    TriggerEventManager,
    TriggerManager,
    TriggerSource,
)

if TYPE_CHECKING:
    from angee.workflows.managers import StepRunQuerySet


@dataclass(frozen=True)
class StepRunStatusCount:
    """An exact count of a node's admitted items in one execution state."""

    status: StepRunStatus
    count: int


@dataclass(frozen=True)
class RunGraphNode:
    """Published topology composed with actor-readable execution progress."""

    node: GraphNode
    step_run: StepRun | None
    item_counts: tuple[StepRunStatusCount, ...]
    item_attempts: int
    plan: str
    run: Any = None


@dataclass(frozen=True)
class RunGraphEdge(GraphEdge):
    """A routed edge, whether its source retained that outcome, and the items it carried when known.

    ``item_count`` is known only for a taken edge: into a map, the items that map admitted;
    otherwise the length of the source's ``items`` output list, when it produced one.
    """

    taken: bool
    item_count: int | None = None


@dataclass(frozen=True)
class RunGraph:
    """One run's pinned structure and bounded node summaries."""

    nodes: tuple[RunGraphNode, ...]
    edges: tuple[RunGraphEdge, ...]


logger = logging.getLogger(__name__)
_READER = ReaderMemo("_workflows_reader_answers")
"""A run row's answers from one reader's batch read (graph, permissions, open work)."""


class _PolicyVersions(InstancePrefetch):
    """Batch a run list's pinned versions, matched on each run's pinned ID, in one statement.

    Prefetching through this attribute rather than the ``version`` relation keeps
    Django's traversal free: a run whose ``policy_version`` is already loaded is
    skipped without reading its relation.
    """

    def related(
        self, instances: list[Any], queryset: models.QuerySet[Any],
    ) -> tuple[models.QuerySet[Any], Callable[[Any], object], Callable[[Any], object]]:
        versions = queryset.filter(pk__in={run.version_id for run in instances})
        return versions, lambda version: version.pk, lambda run: run.version_id


class _MapSteps(InstancePrefetch):
    """Read the selected parents' actor-scoped map items through their queryset owner."""

    single = False

    def related(self, instances: list[Any], queryset: models.QuerySet[Any]) -> tuple[Any, Any, Any]:
        steps = cast("StepRunQuerySet[StepRun]", queryset)
        rows = steps.none()
        for step in instances:
            rows |= steps.for_map(step.run_id, step.node_key)
        return (
            rows.order_by("map_index", "pk"),
            lambda row: (row.run_id, row.node_key),
            lambda row: (row.run_id, row.node_key + MAP_BODY_SUFFIX),
        )


class _JSONArrayLength(models.Func):
    """Length of a JSON array; null for any other JSON value or a missing one."""

    output_field = models.IntegerField()

    def as_sqlite(self, compiler: Any, connection: Any, **extra_context: Any) -> Any:
        sql, params = super().as_sql(
            compiler, connection, function="json_array_length",
            template="CASE WHEN json_valid(%(expressions)s) THEN CASE WHEN json_type(%(expressions)s) = 'array' "
                     "THEN %(function)s(%(expressions)s) END END",
            **extra_context,
        )
        return sql, (*params, *params, *params)

    def as_postgresql(self, compiler: Any, connection: Any, **extra_context: Any) -> Any:
        sql, params = super().as_sql(
            compiler, connection, function="jsonb_array_length",
            template="CASE WHEN jsonb_typeof(%(expressions)s) = 'array' THEN %(function)s(%(expressions)s) END",
            **extra_context,
        )
        return sql, (*params, *params)


class _NodeFailureRoute(models.Func):
    """Project a frozen node's failure route without loading its graph payload."""

    output_field = models.JSONField()

    def as_postgresql(self, compiler: Any, connection: Any, **extra_context: Any) -> Any:
        document, key, port = self.get_source_expressions()
        return models.Func(document, models.Value("nodes"), key, models.Value("next"), port,
                           function="jsonb_extract_path", output_field=models.JSONField()).as_sql(compiler, connection)

    def as_sqlite(self, compiler: Any, connection: Any, **extra_context: Any) -> Any:
        document, key, port = self.get_source_expressions()
        path = Concat(models.Value("$.nodes."), key, models.Value(".next."), port)
        return models.Func(document, path, function="json_extract", output_field=models.JSONField()).as_sql(
            compiler, connection,
        )


class Workflow(ServiceUserMixin, ResourceLoadMixin, OwnerMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """Editable identity and draft, pointing to one immutable published version.

    A workflow is a grant root with transferable ownership
    (:class:`~angee.base.models.ownership.OwnerMixin`); ``created_by`` stays attribution.
    An install without a user-backed actor leaves it ownerless, for platform
    administrators to manage or transfer.
    """

    resource_class = WorkflowDefinitionResource
    rebac_grantable = {'viewer': 'share', 'commenter': 'share', 'editor': 'share', 'manager': 'share'}
    sqid_prefix = "wfl_"
    service_user_prefix = "workflow"
    initialized_fields = ("user_id",)
    # The workflow's own service principal; account merges refuse service accounts, so it never moves.
    merge_policies = {"user": MergePolicy.KEEP}
    system_fields = ("reference_admission",)
    system_field_reasons = {"reference_admission": ("workflows.install_definition declaration",)}

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        editable=False, related_name="workflow_principal",
    )
    key = models.SlugField(max_length=100, unique=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    subject_model = ModelLabelField(max_length=200, blank=True, default="")
    reference_admission = models.JSONField(default=dict, blank=True, editable=False)
    """Trusted install map; editors change the graph, never this authority."""
    draft = models.JSONField(default=dict, blank=True)
    draft_revision = models.PositiveIntegerField(default=0, editable=False)
    layout = models.JSONField(default=dict, blank=True)
    published = models.ForeignKey(
        "workflows.WorkflowVersion",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )

    publication_hold = models.UUIDField(null=True, editable=False)
    declared_draft = models.JSONField(default=dict, blank=True, editable=False)
    """The draft a declaration installed last; empty for a workflow no declaration installed.

    ``WorkflowManager.install_definition`` writes it and compares the next
    declaration with it, so the configuration an operator set on a step
    since then is told apart from what the declaration said.
    """
    declaration_notice = DiagnosticTextField(blank=True, default="", editable=False)
    """Which configuration an operator set that a re-applied declaration replaced, until a draft is saved."""

    history = ModelHistory(
        inherit=True,
        excluded_fields=("publication_hold", "declared_draft", "declaration_notice", "reference_admission"),
    )
    objects = WorkflowManager()
    unscoped_objects = WorkflowUnscopedManager()

    class Meta:
        """Django options for the composed workflow identity."""

        abstract = True
        base_manager_name = "unscoped_objects"
        rebac_resource_type = "workflows/workflow"

    def retained_extensions(self) -> tuple[SourcedWorkflowExtension, ...]:
        """The extension fragments the newest version composed, published or since unpublished.

        Only publication makes a version and it always publishes it, so the newest is the
        published one unless an unpublish withdrew it; a republish keeps what it composed.
        """

        versions = apps.get_model("workflows", "WorkflowVersion").system_queryset()
        newest = versions.filter(workflow_id=self.pk).order_by("-number").first()
        return newest.definition.retained_extensions() if newest is not None else ()

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        """Keep every retained version bound to the same service account."""
        super().validate_persistence(previous, fields=fields, reason=reason)
        if "user_id" in fields and self.user_id is not None:
            if not get_user_model()._base_manager.filter(pk=self.user_id, kind=UserKind.SERVICE).exists():
                raise ValidationError({"user": "The workflow principal must be a service account."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Serialize publication identity edits and keep the service principal name current."""

        creating = self._state.adding
        update_fields = kwargs.get("update_fields")
        if (update_fields is not None and "publication_hold" in update_fields) or (
            creating and self.publication_hold is not None
        ):
            raise PublicationHeld("Use the workflow publication hold owner.")
        name_written = update_fields is None or "name" in update_fields
        alias = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        previous_name = None
        with transaction.atomic(using=alias):
            if self.pk is not None:
                current = type(self)._base_manager.using(alias).filter(pk=self.pk).select_for_update(
                    no_key=True,
                ).values("name", "publication_hold", "published_id", "key", "subject_model").first()
                if current is not None:
                    previous_name = current["name"]
                    subject_written = (
                        "subject_model" in self.__dict__ if update_fields is None else "subject_model" in update_fields
                    )
                    if subject_written and self.subject_model != current["subject_model"] and self.versions.exists():
                        raise ValidationError(
                            {"subject_model": "The subject model cannot change after a workflow version exists."},
                        )
                    self.publication_hold = current["publication_hold"]
                    if self.publication_hold is not None and any(
                        getattr(self, attname) != retained
                        for field, attname, retained in (
                            ("published", "published_id", current["published_id"]),
                            ("key", "key", current["key"]),
                            ("subject_model", "subject_model", current["subject_model"]),
                        )
                        if (attname in self.__dict__ if update_fields is None else
                            field in update_fields or attname in update_fields)
                    ):
                        raise PublicationHeld(
                            "Release the workflow publication hold before changing its identity or version."
                        )
            super().save(*args, **kwargs)
            if creating or (name_written and previous_name != self.name):
                user = self.sync_service_user()
                if creating:
                    with system_context(reason="workflows.service_user"):
                        self.system_grant_record_access("commenter", user)

    @property
    def editable_fields(self) -> list[str]:
        """The identity fields a person may still change: the subject model only until the first version."""

        return ["name", "description"] + ([] if self.versions.exists() else ["subject_model"])

    def __str__(self) -> str:
        """Return the authored workflow name."""

        return self.name


def check_workflow_reference_admission(
    app_configs: Any = None, databases: Any = None, **kwargs: Any,
) -> list[checks.CheckMessage]:
    """E059: retained and installed maps must still satisfy the effective model contract."""
    from angee.base.checks import stored_rows_current

    if not databases or "default" not in databases:
        return []
    read = (apps.get_model("workflows", name) for name in ("Workflow", "WorkflowVersion"))
    if not stored_rows_current("default", *read):
        return []
    findings: list[checks.CheckMessage] = []
    for name, document in (("Workflow", "draft"), ("WorkflowVersion", "document")):
        model = apps.get_model("workflows", name)
        for row in model._base_manager.exclude(reference_admission={}).order_by("pk").iterator():
            try:
                ReferenceAdmission.checked(
                    row.reference_admission, definition=Definition.model_validate(getattr(row, document)),
                    subject_model=row.subject_model,
                )
            except (ValidationError, ValueError, ImproperlyConfigured) as error:
                findings.append(checks.Error(str(error), obj=row, id="angee.E059"))
    return findings


class WorkflowVersionQuerySet(AppendOnlyQuerySet[Any], AngeeHistoryQuerySet[Any]):
    """Prevent collection mutation of published graph documents."""


WorkflowVersionManager = AngeeHistoryManager.from_queryset(WorkflowVersionQuerySet)


class WorkflowVersion(AppendOnlyModel, AngeeDataModel, concrete=True):
    """Immutable normalized graph document selected when a run starts."""

    sqid_prefix = "wfv_"
    system_fields = ("reference_admission",)
    system_field_reasons = {"reference_admission": ("workflows.publish",)}

    workflow = models.ForeignKey("workflows.Workflow", on_delete=models.PROTECT, related_name="versions")
    number = models.PositiveIntegerField()
    document = models.JSONField(default=dict)
    subject_model = ModelLabelField(max_length=200, blank=True, default="")
    reference_admission = models.JSONField(default=dict, blank=True, editable=False)
    content_hash = models.CharField(max_length=64)
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)

    objects = WorkflowVersionManager()

    def __str__(self) -> str:
        """Identify the published version within its workflow."""
        return f"Version {self.number}"

    class Meta:
        """Django options for immutable workflow snapshots."""

        abstract = True
        rebac_resource_type = "workflows/version"
        constraints = [
            models.UniqueConstraint(fields=("workflow", "number"), name="workflows_version_number_unique"),
        ]

    @cached_property
    def definition(self) -> Definition:
        """Parse the immutable document once for this model instance."""

        return Definition.model_validate(self.document)

    def require_publisher_access(self, targets: Iterable[DelegationTarget]) -> None:
        """Recheck human publication authority; system-installed versions are trusted."""
        if self.published_by_id is not None:
            for target in targets:
                target.require_publisher_access(self.published_by, self)

    @cached_property
    def reference_rules(self) -> ReferenceAdmission:
        """Parse retained policy; each admission revalidates its selected permission."""
        return ReferenceAdmission.model_validate(self.reference_admission)

    @property
    def reference_policy(self) -> ReferencePolicy | None:
        """Bind this snapshot to its immutable principal while it remains a service user."""
        if not self.reference_admission:
            return None
        user_id = self.workflow.user_id
        if user_id is None or not get_user_model()._base_manager.filter(pk=user_id, kind=UserKind.SERVICE).exists():
            return None
        return ReferencePolicy(
            user_subject_ref(user_id=user_id),
            {label: rule.permission for label, rule in self.reference_rules.root.items()},
        )

    def admit_references(
        self, value: Any, actor: Any, *, subject: EvidenceReference | None = None,
    ) -> list[models.Model]:
        """Re-read input and subject rows, opting in only at declared positions."""
        policy = self.reference_policy
        rules = self.reference_rules.root if policy is not None else {}
        groups: dict[bool, list[EvidenceReference]] = {False: [], True: []}
        for path, ref in self.definition.input_references(value):
            label = generic_pointer_model(apps.get_model(ref.model))._meta.label_lower
            rule = rules.get(label)
            opted = bool(rule and path and path[0] in rule.inputs)
            groups[opted].append(ref)
        rows = []
        for opted, refs in groups.items():
            if refs:
                rows.extend(readable_records(refs, (actor,), reference=opted, role="input", policy=policy))
        if subject is not None:
            model = apps.get_model(subject.model)
            self.validate_subject_model(model)
            rule = rules.get(generic_pointer_model(model)._meta.label_lower)
            rows.extend(readable_records(
                (subject,), (actor,), reference=bool(rule and rule.subject), role="subject", policy=policy,
            ))
        else:
            self.validate_subject_model(None)
        return rows

    def validate_subject_model(self, model: type[models.Model] | None) -> None:
        """Check pinned subject shape on admission and replay without re-reading a record."""
        if self.subject_model and (model is None or not issubclass(model, apps.get_model(self.subject_model))):
            raise ValidationError("The workflow subject has the wrong model.")

    def require_publisher_runs(self, actor: Any, effect: str) -> None:
        """Refuse ``effect`` unless the run's actor published this version.

        An effect that spends the run actor's own authority with arguments this
        version's author chose (a tool call) may run only for that author: anyone
        else would lend their authority to someone else's arguments. A
        system-installed version has no publisher; its effect's owner checks the
        actor's own access instead.
        """
        if self.published_by_id is not None and actor_user_id(to_subject_ref(actor)) != self.published_by_id:
            raise PermissionDenied(f"{effect} runs only when its workflow's publisher runs it.")

class WorkflowRun(ReferenceSource, RecordRefMixin, AngeeDataModel, concrete=True):
    """One actor's execution of one immutable graph against an optional record."""

    merge_policy = MergePolicy.KEEP
    rebac_grantable = {}
    sqid_prefix = "wfr_"

    version = models.ForeignKey("workflows.WorkflowVersion", on_delete=models.PROTECT, related_name="runs")
    run_as = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    subject_content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, null=True, blank=True)
    subject_object_id = models.PositiveBigIntegerField(null=True, blank=True)
    subject = GenericForeignKey("subject_content_type", "subject_object_id")
    status = StateField(choices_enum=RunStatus, default=RunStatus.RUNNING, db_index=False)
    input = models.JSONField(default=dict)
    output = models.JSONField(default=dict)
    outcome = models.CharField(max_length=NAME_MAX_LENGTH, blank=True, default="")
    error = DiagnosticTextField(max_length=8192, blank=True, default="")
    request_key = models.CharField(max_length=255, unique=True, null=True, blank=True)
    parent_step = models.ForeignKey(
        "workflows.StepRun", on_delete=models.PROTECT, null=True, blank=True, related_name="child_runs",
    )
    relation = StateField(choices_enum=RunRelation, null=True, blank=True)
    reprocess_of = models.ForeignKey(
        "workflows.WorkflowRun", on_delete=models.PROTECT, null=True, blank=True, related_name="reprocesses",
    )
    trigger_event = models.OneToOneField(
        "workflows.TriggerEvent", on_delete=models.PROTECT, null=True, blank=True, related_name="started_run",
    )
    origin = StateField(choices_enum=RunOrigin, editable=False)
    finished_at = models.DateTimeField(null=True, blank=True)
    stopped_at = models.DateTimeField(null=True, blank=True, editable=False)
    generation = models.PositiveIntegerField(default=0, db_default=0, editable=False)
    """Terminal transitions made by this run. Reopening preserves the generation and revokes no further work."""
    prune_after = models.DateTimeField(null=True, blank=True, editable=False)
    prune_reason = DiagnosticTextField(max_length=255, blank=True, default="", editable=False)

    objects = WorkflowRunManager()

    _reader_graphs = ReaderBatch("graphs_for")
    _reader_cancel = ReaderBatch("prepare_cancel")
    _policy_versions = _PolicyVersions()

    def change_related_records(self) -> tuple[RecordRef, ...]:
        """Invalidate the records this execution has worked on."""
        return self.records.all().change_related_records()

    def __str__(self) -> str:
        """Name an execution by its workflow.

        The name carries no start time: the server has no reader time zone, and a
        time rendered here disagreed with the page's own ``created_at``, which the
        client formats in the reader's zone.
        """
        if self.version_id is None:
            return str(self._meta.verbose_name)
        return self.workflow_name

    @property
    def workflow_name(self) -> str:
        """The name of the workflow this run belongs to, as the run's own name says it.

        A reader of the run reads it, whether or not they may read the workflow:
        the run's name already carries it. Read as the system, as that name is.
        """
        name = self.__dict__.get("_workflow_name", None)
        if name is None:
            with system_context(reason="workflows.run_label"):
                name = self.policy_version.workflow.name
        return str(name)

    @property
    def outcome_reads_as(self) -> str:
        """How a reader takes this run's terminal result, as its publication froze it; ``success`` while open."""
        return self.policy_version.definition.run_outcome_reads_as(self.outcome) if self.outcome else "success"

    @property
    def outcome_label(self) -> str:
        """Use the frozen publication's reader vocabulary for a terminal result."""
        return self.policy_version.definition.run_outcome_label(self.outcome) if self.outcome else ""

    @classmethod
    def policy_version_prefetch(cls, prefix: str = "") -> models.Prefetch:
        """Batch the pinned version :attr:`policy_version` reads of the runs ``prefix`` reaches (``"run__"``).

        A run whose version is already loaded reads nothing more.
        """
        version = cls._meta.get_field("version").related_model
        assert version is not None
        return models.Prefetch(
            f"{prefix}_policy_versions", queryset=cast(Any, version).system_queryset().only(
                "document", "subject_model", "reference_admission", "workflow_id",
            ),
            to_attr="policy_version",
        )

    @cached_property
    def policy_version(self) -> Any:
        """Reuse loaded policy, resolving a viewer-redacted relation by its pinned ID."""
        if version := self._state.fields_cache.get("version"):
            return version
        if "version" not in self._state.fields_cache:
            with system_context(reason="workflows.execution_policy"):
                return self.version
        model = self._meta.get_field("version").related_model
        assert model is not None and issubclass(model, WorkflowVersion)
        return model.system_queryset().get(pk=self.version_id)

    @property
    def reference_policy(self) -> ReferencePolicy | None:
        """Only this workflow's own run actor may spend its retained admission map."""
        policy = self.policy_version.reference_policy
        return policy if policy is not None and policy.applies_to(user_subject_ref(user_id=self.run_as_id)) else None

    @property
    def subject_reference(self) -> EvidenceReference | None:
        """Retain the pinned execution model while naming the subject's public identity."""
        model = self.subject_model_class
        return (EvidenceReference(model=model._meta.label, id=public_id_for(model, self.subject_object_id))
                if model is not None else None)

    @property
    def subject_model_class(self) -> type[models.Model] | None:
        """Resolve the declared execution type, falling back to the canonical record."""
        if self.subject_object_id is None:
            return None
        label = self.policy_version.subject_model or self.record_model_label
        return apps.get_model(label)

    def declared_subject(self) -> models.Model | None:
        """Return this run's subject as a row of its workflow's declared model, read as the system.

        The generic ``subject`` reference names the canonical row. For a model
        that extends another model's table that is the parent, which carries
        none of the declared model's behaviour, so a caller that acts on the
        record from outside a step reads it here. A step reads it as its own
        actor through its context. ``None`` when the run has no subject; the
        model's ``DoesNotExist`` when the record is gone.
        """
        model = self.subject_model_class
        if model is None:
            return None
        return cast(Any, model).system_queryset().get(pk=self.subject_object_id)

    @property
    def is_terminal(self) -> bool:
        """Whether this run has finished its lifecycle."""
        return self.status in RunStatus.terminal_values()

    @property
    def failure_reason(self) -> str | None:
        """Surface the retained reader-facing failure from the run or its failed step.

        ``error`` stays out: it is gated to run writers (``read__error``). The failed
        steps are read elevated, never through the scope of a reader this run is bound to.
        """
        if self.outcome != ERROR_OUTCOME:
            return None
        if isinstance(self.output, dict) and isinstance(self.output.get("error"), str) and self.output["error"]:
            return self.output["error"]
        rows = self.step_runs.system_context(reason="workflows.failure_reason").filter(
            status=StepRunStatus.FAILED,
        ).order_by("rank", "map_index", "pk").only("status", "output")
        return next((reason for row in rows if (reason := row.failure_reason)), None)

    hold_order = ("error", "run", "decision")
    """Step holds from most to least urgent: an operator's error, another run, then a person."""
    incident_holds = ("error", "run")
    """The holds an operator answers: the run console's Incidents view lists them."""

    @property
    def hold(self) -> str | None:
        """The run's reader-facing hold: its most urgent step hold in :attr:`hold_order`.

        A run with a replacement (``reprocesses``) holds nothing; the replacement carries it.
        """
        if "_hold" in self.__dict__:
            return self.__dict__["_hold"]
        return type(self).system_queryset().filter(pk=self.pk).annotate(
            _hold=self.hold_expression(),
        ).values_list("_hold", flat=True).get()

    @classmethod
    def _held_steps(cls, *holds: str) -> Any:
        """This run's steps holding one of ``holds``, correlated to the outer run row."""
        step_model = cls._meta.get_field("step_runs").related_model
        assert step_model is not None and issubclass(step_model, StepRun)
        return cast(Any, step_model.system_queryset()).filter(run_id=models.OuterRef("pk")).holding(*holds)

    @classmethod
    def _replaced(cls) -> models.Exists:
        """Whether a replacement reprocesses the outer run row."""
        return models.Exists(cls.system_queryset().filter(reprocess_of=models.OuterRef("pk")))

    @classmethod
    def hold_expression(cls) -> models.Case:
        """Read each run's most urgent step hold in one correlated expression, for lists.

        Urgency ranks the steps' own status and waiting kind (``StepRun.hold_states``)
        through :attr:`hold_order`.
        """
        step_model = cls._meta.get_field("step_runs").related_model
        assert step_model is not None and issubclass(step_model, StepRun)
        urgency = models.Case(*(
            models.When(status=status, waiting_kind=kind, then=models.Value(cls.hold_order.index(hold)))
            for (status, kind), hold in step_model.hold_states.items()
        ), output_field=models.IntegerField())
        held = cls._held_steps().order_by(urgency, "pk").values("_hold")[:1]
        return models.Case(
            models.When(cls._replaced(), then=models.Value(None)),
            default=models.Subquery(held), output_field=models.CharField(null=True),
        )

    @classmethod
    def incident_expression(cls) -> models.ExpressionWrapper:
        """Whether a run holds on one of :attr:`incident_holds` and has no replacement, as two ``EXISTS`` tests."""
        return models.ExpressionWrapper(
            models.Q(models.Exists(cls._held_steps(*cls.incident_holds))) & ~models.Q(cls._replaced()),
            output_field=models.BooleanField(),
        )

    def _lock_run_subject(self, *, required: bool = True) -> RunSubject | None:
        """Lock this root run's opted-in subject after the caller has locked the run."""
        if self.parent_step_id is not None:
            return None
        model = self.subject_model_class
        if model is None or not issubclass(model, RunSubject):
            return None
        # Django's ModelBase installs this exception on each concrete model.
        subject_missing: type[ObjectDoesNotExist] = getattr(model, "DoesNotExist")
        subjects = model._default_manager.filter(pk=self.subject_object_id)
        try:
            if issubclass(model, PersistenceMixin):
                subject = subjects.get()
                assert isinstance(subject, PersistenceMixin)
                return cast(RunSubject, subject.lock_subject())
            return cast(RunSubject, subjects.select_for_update(no_key=True, of=row_lock_paths(model)).get())
        except subject_missing:
            if required:
                raise ValidationError("The workflow run subject no longer exists.") from None
            return None

    def _write_state(self, *, status: str, outcome: str, output: Any, error: str = "", actor: Any = None) -> None:
        """Write this locked run's state; its first terminal transition releases its owned work.

        Cleanup receivers, open-decision withdrawal and the subject's settlement share the
        terminal write's transaction. Unawaited owned children are canceled after it commits.
        """
        previous_status = self.status
        ending = status in RunStatus.terminal_values() and not self.is_terminal
        runs = type(self).objects
        runs.filter(pk=self.pk).update(
            status=status,
            outcome=outcome,
            output=strip_null_bytes(output),
            error=error,
            finished_at=Now() if status in RunStatus.terminal_values() else None,
            updated_at=Now(),
            **({"generation": models.F("generation") + 1} if ending else {}),
        )
        if ending:
            # A busy resource must stay owned by an open run until cleanup can retry.
            try:
                with transaction.atomic():
                    responses = run_stopping.send_robust(sender=type(self), run=self)
            except DatabaseError:
                logger.exception("Workflow run cleanup left the transaction unusable; its cleanup was rolled back.")
            else:
                for _, response in responses:
                    if is_lock_timeout(response):
                        raise response
            decisions = apps.get_model("decisions", "Decision").objects
            # A question a step of another open run took over is that run's now: it stays open.
            held_elsewhere = apps.get_model("workflows", "StepRun")._base_manager.filter(
                status=StepRunStatus.WAITING, decision_id=models.OuterRef("pk"),
            ).exclude(run_id=self.pk)
            with system_context(reason="workflows.terminal.withdraw"):
                for decision in decisions.filter(requesting_steps__run=self).open().exclude(
                    models.Exists(held_elsewhere),
                ).distinct().order_by("pk"):
                    decision.withdraw(actor=actor or self.run_as)
            if (subject := self._lock_run_subject(required=False)) is not None:
                subject.settle_run(runs.get(pk=self.pk), status)
            if status != RunStatus.CANCELED:
                transaction.on_commit(lambda: runs.cancel_abandoned(self.pk), robust=True)
            get_scheduler().wake_run(self.pk)
        self._publish_update()
        if status != previous_status:
            notify_run_state_after_commit(
                type(self), run_id=self.pk, previous_status=previous_status, status=status, using=self._state.db,
            )

    def _publish_update(self) -> None:
        """Reload this run and publish its change, isolating a publication failure."""
        with isolate_failure("run change publication"):
            self.refresh_from_db()
            publish_change(self, action="update", update_fields=None)

    def advance(
        self,
        step_run: Any = None,
        settlement: AttemptRecord | None = None,
        *,
        records: list[Any] | None = None,
    ) -> None:
        """Settle an attempt, plan the graph and write this locked run's state.

        Settlement and planning have their own savepoints, so a bad plan cannot
        poison the transaction that records the failure. A terminal run only keeps
        a preserved IO sibling's late settlement and republishes its evidence; its
        plan and state stay untouched. Failures propagate to the executor, which
        classifies them for :meth:`fail_advance`.
        """
        terminal = self.is_terminal
        if terminal and settlement is None:
            return
        # This run may carry a requester's pin, which its related manager keeps
        # inside system_context; settling and planning always act elevated.
        step_runs = self.step_runs.system_context(reason="workflows.advance")
        with system_context(reason="workflows.advance"):
            if settlement is not None:
                with transaction.atomic():
                    step_runs.settle(step_run, settlement)
                    if not isinstance(settlement.settlement, Fail):
                        for record in records or ():
                            type(record).objects.get_or_create(
                                run_id=record.run_id, step_run_id=record.step_run_id,
                                content_type_id=record.content_type_id, object_id=record.object_id,
                                operation=record.operation, defaults={"label": record.label},
                            )
            if terminal:
                self._publish_update()
                return
            output: Any
            with transaction.atomic():
                # The reverse manager needs its connecting FK to populate
                # Django's known-related-object cache without one query per row.
                rows = list(step_runs.only(
                    "run_id", "node_key", "map_index", "status", "outcome", "waiting_kind", "input",
                ))
                definition = self.version.definition
                if definition.unrouted_failure(rows):
                    status, outcome, output = RunStatus.FAILED, ERROR_OUTCOME, {}
                else:
                    planned = definition.ready_nodes(rows, map_concurrency=settings.ANGEE_WORKFLOW_MAP_CONCURRENCY)
                    wake = [node.node_key for node in planned if node.existing]
                    if wake:
                        step_runs.filter(node_key__in=wake).to_ready()
                    new_steps = [
                        step_runs.model(
                            run=self, node_key=node.node_key, map_index=node.map_index,
                            status=StepRunStatus(node.status), rank=node.rank,
                        ) for node in planned if not node.existing
                    ]
                    if new_steps:
                        step_runs.bulk_create(new_steps)
                    statuses = set(step_runs.values_list("status", flat=True))
                    if statuses & {StepRunStatus.READY, StepRunStatus.RUNNING}:
                        status, outcome, output = RunStatus.RUNNING, "", {}
                    elif StepRunStatus.WAITING in statuses:
                        status, outcome, output = RunStatus.WAITING, "", {}
                    else:
                        status = RunStatus.SUCCEEDED
                        outcome, output = definition.result_for(step_runs.all(), self.input) or (DONE_OUTCOME, {})
                self._write_state(status=status, outcome=outcome, output=output)

    def admit_subject(self) -> None:
        """Lock this locked root run's opted-in subject and let it admit the run.

        The subject's refusal raises ``ValidationError`` and rolls the caller back.
        """
        if (subject := self._lock_run_subject()) is not None:
            subject.admit_run(self)

    def reopen(self) -> None:
        """Clear this locked run's terminal facts and readmit its subject; the executor replans it."""
        self.admit_subject()
        self._write_state(status=str(RunStatus.RUNNING), outcome="", output={})

    def cancel_owned_work(self, *, actor: Any) -> tuple[bool, int]:
        """Stop this locked run's open work, keeping its terminal facts.

        Return whether the run transitioned to canceled and how many open steps closed.
        """
        stopped = self.stopped_at is None and (not self.is_terminal or self.status == RunStatus.FAILED)
        if stopped:
            type(self).objects.filter(pk=self.pk).update(stopped_at=Now(), updated_at=Now())
            self.refresh_from_db(fields=["stopped_at"])
        transitioning = not self.is_terminal
        if transitioning:
            self._write_state(status=str(RunStatus.CANCELED), outcome=CANCELED_OUTCOME, output={}, actor=actor)
        # Canceled steps retain their watches through the run scope’s resource release.
        changed = self.step_runs.cancel_open()
        if not transitioning and (changed or stopped):
            self._publish_update()
        return transitioning, changed

    def cancel_on_commit(self, actor: Any) -> None:
        """Deliver an authorized cancellation after this transaction releases its locks.

        Rollback discards the request. User requests retain their actor and recheck
        access at execution. An actorless audited system scope queues lifecycle
        cleanup under the executor's own authority.
        Robust delivery failures are logged without interrupting other callbacks.
        """
        actor = self.require_access("cancel", actor)
        get_scheduler().cancel(self.pk, str(to_subject_ref(actor)) if actor is not None else None)

    def fail_advance(self, step_run: Any, settlement: AttemptRecord | None, failure: AttemptRecord) -> None:
        """Record an advancement failure the executor classified, each write in its own savepoint.

        A planning failure follows a completed settlement and cannot replace it; a
        settlement that failed still owns its fence and records the failure on its
        attempt. An open run fails with the error unless its attempt already holds it.
        """
        terminal = self.is_terminal
        step_runs = self.step_runs.system_context(reason="workflows.advance")
        run_error = failure.error
        with system_context(reason="workflows.advance"):
            if step_run is not None:
                recorded_on_attempt = False
                with isolate_failure("settlement failure"):
                    if step_runs.filter(pk=step_run.pk, status=StepRunStatus.RUNNING).exists():
                        step_runs.settle(step_run, failure)
                        recorded_on_attempt = True
                with isolate_failure("attempt close"):
                    if failure.timed_out:
                        error, stacktrace = failure.diagnostic_error or "", failure.stacktrace
                    else:
                        error, stacktrace = (
                            (settlement.diagnostic_error or settlement.error, settlement.stacktrace)
                            if settlement else ("", "")
                        )
                    closed = step_run.attempts.close(failure.result, error, stacktrace)
                    if recorded_on_attempt or failure.timed_out and closed:
                        run_error = ""
            if terminal:
                # A preserved IO sibling's evidence changed without a run state transition.
                self._publish_update()
            else:
                with isolate_failure("run state"):
                    self._write_state(status=RunStatus.FAILED, outcome=ERROR_OUTCOME, output={}, error=run_error)

    def graph(self, actor: Any) -> RunGraph | None:
        """Read this run's frozen topology; ``None`` once the reader can no longer read the run.

        A run list that already read its topologies for the reader hands this run its own.
        """
        remembered = _READER.get(self, "graph", actor)
        if remembered is not None:
            return cast(RunGraph, remembered)
        return type(self).graphs_for((self,), actor).get(self.pk)

    @classmethod
    def graphs_for(cls, runs: Sequence[WorkflowRun], actor: Any) -> dict[int, RunGraph]:
        """Read the reader's runs' frozen topologies with one statement per step table.

        A run the reader can no longer read gets no graph, so one lost run never
        fails the list. Node rows are read narrow, without payload; the step details
        a reader selects load through the run's ``graph_step_runs``. Each run remembers
        its graph for the reader, so its own :meth:`graph` answers it without another read.
        """
        if not runs:
            return {}
        if actor is None:
            raise PermissionDenied("A run graph requires a reader.")
        readable = set(
            cls.objects.with_actor(actor).scoped_for_aggregate()
            .filter(pk__in=[run.pk for run in runs]).values_list("pk", flat=True)
        )
        by_id = {run.pk: run for run in runs if run.pk in readable}
        if not by_id:
            return {}
        listed = list(by_id.values())
        models.prefetch_related_objects(listed, cls.policy_version_prefetch())
        step_model = cls._meta.get_field("step_runs").related_model
        assert step_model is not None and issubclass(step_model, StepRun)
        steps = step_model.objects.with_actor(actor).filter(run_id__in=list(by_id))
        rows: dict[int, dict[str, Any]] = {pk: {} for pk in by_id}
        for row in steps.nodes().graph_rows():
            row.run = by_id[row.run_id]
            rows[row.run_id][row.node_key] = row
        counts: dict[tuple[int, str], list[StepRunStatusCount]] = {}
        attempts: dict[tuple[int, str], int] = {}
        # Item summaries exist only for map nodes; a graph without one skips the aggregate.
        if any(node.body is not None for run in listed for node in run.policy_version.definition.nodes.values()):
            for item in steps.item_counts():
                key = (item["run_id"], item["node_key"])
                counts.setdefault(key, []).append(StepRunStatusCount(StepRunStatus(item["status"]), item["count"]))
                attempts[key] = attempts.get(key, 0) + item["attempts"]
        graphs = {pk: run._graph_from(rows[pk], counts, attempts) for pk, run in by_id.items()}
        for pk, graph in graphs.items():
            _READER.remember(by_id[pk], "graph", actor, graph)
        return graphs

    @classmethod
    def graphs_prefetch(cls, actor: Any) -> models.Prefetch:
        """Read a run list's topologies for ``actor`` once, as a native prefetch hint.

        Each listed run's :meth:`graph` then answers from that batch.
        """
        return models.Prefetch(
            "_reader_graphs", queryset=require_rebac_queryset(cls, actor=actor), to_attr="_reader_graphs_read",
        )

    @classmethod
    def cancel_prefetch(cls, actor: Any) -> models.Prefetch:
        """Read a run list's cancel facts for ``actor`` once, as a native prefetch hint.

        Each listed run's :meth:`can_cancel` then answers from that batch.
        """
        return models.Prefetch(
            "_reader_cancel", queryset=require_rebac_queryset(cls, actor=actor), to_attr="_reader_cancel_read",
        )

    def _graph_from(
        self,
        rows: dict[str, Any],
        counts: dict[tuple[int, str], list[StepRunStatusCount]],
        attempts: dict[tuple[int, str], int],
    ) -> RunGraph:
        """Compose the pinned topology with this run's batched rows and item summaries."""
        definition = self.policy_version.definition
        topology = definition.topology()
        maps = {node.key for node in topology.nodes if node.body_key}
        plan = definition.plan(
            rows.values(), terminal=self.stopped_at is not None or self.is_terminal and self.status != RunStatus.FAILED,
        )
        return RunGraph(
            nodes=tuple(RunGraphNode(
                node=node, step_run=rows.get(node.key), plan=plan.get(node.key, "not_run"), run=self,
                item_counts=tuple(counts.get((self.pk, node.body_key), ())) if node.body_key else (),
                item_attempts=attempts.get((self.pk, node.body_key), 0) if node.body_key else 0,
            ) for node in topology.nodes),
            edges=tuple(self._graph_edge(edge, rows, maps, definition) for edge in topology.edges),
        )

    @staticmethod
    def _graph_edge(edge: GraphEdge, rows: dict[str, Any], maps: set[str], definition: Any) -> RunGraphEdge:
        """Compose one edge with whether it was taken and, when known, the items it carried.

        Both counts come from the rows' ``graph_rows`` annotations, so no payload is read.
        """
        source, target = rows.get(edge.source), rows.get(edge.target)
        taken = source is not None and definition.edge_live(source, {edge.outcome})
        count = None
        if taken and edge.target in maps and target is not None:
            count = target.__dict__.get("_map_total")
        elif taken:
            count = source.__dict__.get("_output_items")
        return RunGraphEdge(
            source=edge.source, outcome=edge.outcome, target=edge.target, taken=taken,
            item_count=None if count is None else int(count),
        )

    @classmethod
    def _permitted_for(cls, runs: Sequence[WorkflowRun], actor: Any, permission: str) -> set[int]:
        """Read a reader's permission on a batch of runs in one statement."""
        if actor is None or not runs:
            return set()
        return set(
            cls.objects.with_actor(actor).with_action(permission).scoped_for_aggregate()
            .filter(pk__in=[run.pk for run in runs]).values_list("pk", flat=True)
        )

    @classmethod
    def prepare_cancel(cls, runs: Sequence[WorkflowRun], actor: Any) -> None:
        """Remember the reader's cancel facts on request-scoped run rows.

        Read cancel and write separately, retaining write for retry and reprocess.
        One level-by-level open-work walk answers ``can_cancel`` for the whole batch.
        """
        permitted = {permission: cls._permitted_for(runs, actor, permission) for permission in ("cancel", "write")}
        open_work = cls._open_owned_work(tuple(run for run in runs if run.pk in permitted["cancel"]))
        for run in runs:
            for permission, ids in permitted.items():
                _READER.remember(run, permission, actor, run.pk in ids)
            if run.pk in permitted["cancel"]:
                _READER.remember(run, "open_work", actor, run.pk in open_work)

    @classmethod
    def _open_owned_work(cls, runs: Sequence[WorkflowRun]) -> set[int]:
        """Return the runs with open owned work, walking owned descendants level by level."""
        settled = {
            run.pk for run in runs
            if run.is_terminal and not (run.status == RunStatus.FAILED and run.stopped_at is None)
        }
        open_runs = {run.pk for run in runs} - settled
        parents: dict[int, int] = {}
        seen = set(settled)
        frontier = set(settled)
        open_ids: set[int] = set()
        while frontier:
            children = cls.system_queryset().filter(
                parent_step__run_id__in=frontier, relation=RunRelation.OWNED,
            ).values_list("pk", "parent_step__run_id", "status", "stopped_at")
            frontier = set()
            for child_id, parent_id, status, stopped_at in children:
                parents[child_id] = parent_id
                if status not in RunStatus.terminal_values() or status == RunStatus.FAILED and stopped_at is None:
                    open_ids.add(child_id)
                if child_id not in seen:
                    seen.add(child_id)
                    frontier.add(child_id)
        if seen:
            step_model = cls._meta.get_field("step_runs").related_model
            assert step_model is not None and issubclass(step_model, StepRun)
            open_ids.update(
                step_model.system_queryset().filter(run_id__in=seen)
                .exclude(status__in=StepRunStatus.terminal_values()).values_list("run_id", flat=True)
            )
        for run_id in open_ids:
            current: int | None = run_id
            visited: set[int] = set()
            while current is not None and current not in visited:
                visited.add(current)
                if current in settled:
                    open_runs.add(current)
                current = parents.get(current)
        return open_runs

    def can_cancel(self, actor: Any) -> bool:
        """A cancel holder may stop execution or clean up a terminal run's open rows.

        Cancellation owns open rows throughout the tree, even below final descendants.
        """
        if not self._permission_access("cancel", actor):
            return False
        remembered = _READER.get(self, "open_work", actor)
        return self.pk in type(self)._open_owned_work((self,)) if remembered is None else bool(remembered)

    def _permission_access(self, permission: str, actor: Any) -> bool:
        """The reader's run permission answer: a batch read's, else the run's policy."""
        remembered = _READER.get(self, permission, actor)
        return bool(self.with_actor(actor).has_access(permission)) if remembered is None else bool(remembered)

    def check_await(self, observer: Any, *, expects: str) -> None:
        """Require an observed run to match the pinned contract without a self-wait."""
        with system_context(reason="workflows.await_policy"):
            expected = self.policy_version.workflow.key == expects
        if not expected:
            raise ValidationError("The awaited run belongs to a different workflow.")
        if self.pk == observer.pk:
            raise ValidationError("A run cannot await itself.")

    def reprocess_plan(self, from_node: str) -> tuple[list[StepRun], list[StepRun]]:
        """Split this run's step rows for a reprocess from ``from_node`` (``Definition.reprocess_plan``).

        Return the rows the replacement reuses, then the rows outside the node's
        reach that run again. The rows are read elevated.
        """
        rows = self.step_runs.system_context(reason="workflows.reprocess_plan").order_by("rank", "map_index", "pk")
        return self.policy_version.definition.reprocess_plan(rows, from_node)

    def can_reprocess(self, actor: Any) -> bool:
        """Reprocessing needs terminal execution, run write and workflow start access."""
        if not self.is_terminal or not self._permission_access("write", actor):
            return False
        with system_context(reason="workflows.reprocess_policy"):
            workflow = self.policy_version.workflow
        return bool(workflow.with_actor(actor).has_access('comment'))

    class Meta:
        """Django options for execution identity and terminal timestamps."""

        abstract = True
        rebac_resource_type = "workflows/run"
        constraints = [
            models.CheckConstraint(condition=(
                models.Q(origin=RunOrigin.MANUAL, parent_step__isnull=True, reprocess_of__isnull=True,
                         trigger_event__isnull=True)
                | models.Q(origin=RunOrigin.WORKFLOW, parent_step__isnull=False, reprocess_of__isnull=True,
                           trigger_event__isnull=True)
                | models.Q(origin=RunOrigin.REPROCESS, parent_step__isnull=True, reprocess_of__isnull=False,
                           trigger_event__isnull=True)
                | models.Q(origin=RunOrigin.TRIGGER, parent_step__isnull=True, reprocess_of__isnull=True,
                           trigger_event__isnull=False)
                | models.Q(origin=RunOrigin.RECORD, parent_step__isnull=True, reprocess_of__isnull=True,
                           trigger_event__isnull=True, subject_object_id__isnull=False)
            ), name="workflows_run_origin_cause"),
            models.CheckConstraint(
                condition=(
                    models.Q(status__in=RunStatus.terminal_values(), finished_at__isnull=False)
                    | models.Q(status__in=(RunStatus.RUNNING, RunStatus.WAITING), finished_at__isnull=True)
                ),
                name="workflows_run_finished_terminal",
            ),
        ]
        indexes = [
            models.Index(fields=("subject_content_type", "subject_object_id"), name="workflows_run_subject"),
            models.Index(
                fields=("finished_at",),
                condition=models.Q(status__in=RunStatus.terminal_values()),
                name="workflows_run_finished",
            ),
        ]


class WorkflowDecision(Composable, extends="decisions.Decision"):
    """Contribute retained requesting runs to the decision owner's reference seam."""

    step_records = RetainedGenericRelation("workflows.StepRecord")
    """The step records naming this question; a ``created`` one is a run whose step asked it, then asked anew."""

    class Meta:
        """This virtual reverse relation contributes no database column."""

        abstract = True

    @classmethod
    def requester_querysets(cls) -> tuple[models.QuerySet, ...]:
        runs = apps.get_model("workflows", "WorkflowRun")._base_manager.annotate(
            _decision_id=models.F("step_runs__decision_id"),
        )
        retained = apps.get_model("workflows", "WorkflowRun")._base_manager.filter(
            records__content_type__app_label=cls._meta.app_label,
            records__content_type__model=cls._meta.model_name,
            records__operation=RecordOperation.CREATED,
        ).annotate(_decision_id=models.F("records__object_id"))
        return (*cast(Any, super()).requester_querysets(), runs, retained)


class StepRun(AngeeDataModel, concrete=True):
    """One graph node's state and input, with its claim counter as the fence.

    ``rank`` stores graph order for query sorting without reparsing the version.
    """

    system_written = ('create', 'update', 'delete')
    system_write_reasons = (
        "workflows.start",
        "workflows.advance",
        "workflows.claim",
        "workflows.attempt",
        "workflows.tick",
        "workflows.delivery.dispatch",
        "workflows.delivery.reserve",
        "workflows.delivery.redispatch",
        "workflows.delivery.return_delivery",
        "workflows.lock_run",
        "workflows.lock_run_tree",
        "workflows.cancel_abandoned",
        "workflows.reprocess",
        "workflows.retention",
        "workflows.retry_step",
        "workflows.record_await",
        "workflows.deleted_record",
        "workflows.ask.adopt",
        "workflows.watch_register",
        "workflows.watch_wait",
        "workflows.watch_capture",
        "merge",
    )

    awaited_run = models.ForeignKey(
        "workflows.WorkflowRun", on_delete=models.PROTECT, null=True, blank=True, related_name="waiters",
    )

    decision = models.ForeignKey(
        "decisions.Decision", on_delete=models.PROTECT, null=True, blank=True, editable=False,
        related_name="requesting_steps",
    )
    sqid_prefix = "wsr_"

    run = models.ForeignKey("workflows.WorkflowRun", on_delete=models.CASCADE, related_name="step_runs")
    reused_from = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="+", editable=False,
        help_text="The step run whose attempts produced this reprocessed row's reused result.",
    )
    node_key = models.CharField(
        max_length=NAME_MAX_LENGTH + len(MAP_BODY_SUFFIX),
        help_text="A declared node key, with room for a map item's .body suffix.",
    )
    rank = models.PositiveIntegerField(editable=False, help_text="Execution order assigned once by the graph planner.")
    map_index = models.PositiveIntegerField(default=0)
    status = StateField(choices_enum=StepRunStatus, default=StepRunStatus.READY, db_index=False)
    waiting_kind = StateField(choices_enum=WaitingKind, null=True, blank=True, db_index=False)
    wait_reason = DiagnosticTextField(blank=True, default="")
    attempt = models.PositiveIntegerField(default=0)
    idempotency_token = models.UUIDField(null=True, blank=True, editable=False)
    page_index = models.PositiveIntegerField(default=0, editable=False)
    retries = models.PositiveIntegerField(default=0)
    retry_acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
        help_text="Pending duplicate-effect acknowledgement, transferred to the next committed attempt.",
    )
    # Transport reservations for the current READY episode, cleared by a claim or hand-back.
    dispatches = models.PositiveIntegerField(default=0)
    deadline_at = models.DateTimeField(null=True, blank=True)
    wake_at = models.DateTimeField(null=True, blank=True)
    dispatched_at = models.DateTimeField(db_default=Now())
    input = models.JSONField(default=dict)
    output = models.JSONField(default=dict)
    outcome = models.CharField(max_length=NAME_MAX_LENGTH, blank=True, default="")
    state = models.JSONField(default=dict)

    objects = StepRunManager()

    @classmethod
    def validate_persistence_operation(cls, operation: str, reason: str | None) -> None:
        """Exact discard may only update a step's internal wait edge, never delete a child directly."""
        if operation == "update" and reason == "workflows.discard":
            return
        super().validate_persistence_operation(operation, reason)

    @classmethod
    def has_persistence_validation(cls, *, reason: str | None) -> bool:
        """Only exact discard needs our value check; extensions retain theirs."""
        return reason == "workflows.discard" or cls.validate_persistence is not StepRun.validate_persistence

    def validate_persistence(self, previous: Any, *, fields: frozenset[str], reason: str | None) -> None:
        """Limit exact discard to clearing the wait edge selected by its run owner."""
        if reason == "workflows.discard" and (
            previous is None or fields != {"awaited_run_id"} or self.awaited_run_id is not None
        ):
            raise PermissionDenied("Exact discard only clears admitted internal wait edges.")
        super().validate_persistence(previous, fields=fields, reason=reason)

    @classmethod
    def change_batch_targets(cls, instances: Iterable[Any], *, update_fields: Iterable[str]) -> Iterable[models.Model]:
        """Publish newly retained questions; run advancement owns run publication.

        Local bulk observers coalesce the step rows to their own targets. Sending
        another run change here would publish its intermediate, unadvanced state.
        """

        rows = tuple(instances)
        if not rows:
            return ()
        decisions = apps.get_model("decisions", "Decision")._base_manager.filter(
            pk__in={row.decision_id for row in rows if row.decision_id},
        ).defer("proposal", "context", "verdict", "verdict_values") if "decision_id" in update_fields else ()
        return decisions

    def change_related_records(self) -> tuple[RecordRef, ...]:
        """A step changes both its run graph and that run's record timelines."""
        run = self._meta.get_field("run").related_model
        evidence = self._meta.get_field("records").related_model
        assert run is not None and issubclass(run, WorkflowRun)
        assert evidence is not None and issubclass(evidence, StepRecord)
        records = [RecordRef.from_model(run, self.run_id),
                   *evidence.objects.filter(run_id=self.run_id).change_related_records()]
        if self.decision_id:
            decision = self._meta.get_field("decision").related_model
            assert decision is not None
            records.append(RecordRef.from_model(decision, self.decision_id))
        return tuple(records)

    def wake(self) -> bool:
        """Make this held waiter ready and drop its watches; its run replans."""
        self.run.step_runs.filter(pk=self.pk).to_ready()
        self.watches.all().delete()
        return True

    def reap(self) -> bool:
        """Fail this held expired claim as a retryable timeout; its run replans.

        An unregistered step implementation closes the attempt and waits for an operator.
        """
        try:
            with transaction.atomic():
                self.run.step_runs.expire(self, AttemptRecord.failure(
                    "The attempt deadline expired.", retryable=True, timed_out=True,
                ))
        except ImproperlyConfigured as failure:
            self.attempts.filter(number=self.attempt).close(AttemptResult.TIMED_OUT, exception_text(failure))
            self.run.step_runs.filter(pk=self.pk).to_waiting(
                kind=WaitingKind.ERROR,
                reason="The step implementation is unavailable; restore its registration before retrying.",
            )
        return True

    hold_states = {
        (StepRunStatus.FAILED, None): "error",
        (StepRunStatus.WAITING, WaitingKind.ERROR): "error",
        (StepRunStatus.WAITING, WaitingKind.DECISION): "decision",
        (StepRunStatus.WAITING, WaitingKind.RUN): "run",
    }

    def __str__(self) -> str:
        """Name the row as a reader meets it (:attr:`label`), never by its key."""
        return self.label

    @property
    def label(self) -> str:
        """This row's name for a reader: what its step calls it from its input, else its node's label.

        A map's item rows share one node. The step names each from its input
        (``Step.row_label``); an item it does not name is its body's label, or
        its map's label when the body has none of its own, with its position
        counted from one. An item row no worker has claimed yet has no input of
        its own; it is named from its map's admitted item, which is its input
        when its body takes the item as it is. A row whose step class is gone
        keeps the published label.
        """
        try:
            named = self.step.row_label(self._label_input(), subject_model=self.run.subject_model_class)
        except ImproperlyConfigured:
            named = ""
        if named:
            return named
        shared = self.node_label
        if not self.is_mapped:
            return shared
        if shared == self.node_key.replace("_", " ").capitalize():
            # A body published without a label carries its key's; the map's own says more.
            shared = self.run.policy_version.definition.node_label(self.node_key[:-len(MAP_BODY_SUFFIX)])
        return f"{shared} {self.map_index + 1}"

    @property
    def hold(self) -> str | None:
        """The three reader-facing holds, independent of scheduler waits."""
        if "_hold" in self.__dict__:
            return self.__dict__["_hold"]
        if self.run.stopped_at is not None:
            return None
        if self.status == StepRunStatus.FAILED and not self.run.policy_version.definition.retry_allowed(self.node_key):
            return None
        return self.hold_states.get((self.status, self.waiting_kind))

    @classmethod
    def hold_expression(cls) -> models.Case:
        """Use the same hold rule in resource filters without loading step payloads."""
        mapped = models.Q(node_key__endswith=MAP_BODY_SUFFIX)
        key = models.Case(models.When(mapped, then=Substr("node_key", 1, Length("node_key") - len(MAP_BODY_SUFFIX))),
                          default=models.F("node_key"), output_field=models.CharField())
        port = models.Case(models.When(mapped, then=models.Value(Definition.failure_port("map.body"))),
                           default=models.Value(Definition.failure_port("node")), output_field=models.CharField())
        routed = IsNull(_NodeFailureRoute(models.F("run__version__document"), key, port), False)
        return models.Case(models.When(run__stopped_at__isnull=False, then=models.Value(None)),
            models.When(models.Q(status=StepRunStatus.FAILED) & routed, then=models.Value(None)), *(
            models.When(status=status, waiting_kind=kind, then=models.Value(hold))
            for (status, kind), hold in cls.hold_states.items()
        ), default=None, output_field=models.CharField())

    @property
    def node_label(self) -> str:
        """Return this row's published node label."""
        return self.run.policy_version.definition.node_label(self.node_key)

    @property
    def outcome_label(self) -> str:
        """Return this row's published outcome label."""
        return (self.run.policy_version.definition.node_outcome_label(self.node_key, self.outcome)
                if self.outcome else "")

    @property
    def failure_reason(self) -> str | None:
        """Return only a failed row's retained reader-facing error."""
        if "_failure_reason" in self.__dict__:
            reason = self.__dict__["_failure_reason"]
            return reason if isinstance(reason, str) and reason else None
        if (self.status == StepRunStatus.FAILED and isinstance(self.output, dict)
                and isinstance(self.output.get("error"), str) and self.output["error"]):
            return self.output["error"]
        return None

    @property
    def failed_transiently(self) -> bool:
        """Whether this row failed by running out of attempts on a failure its step may retry.

        A timeout, a lock it could not take or a deadlock, each time: the same
        work run again later may succeed. Any other failure says something
        about the work itself.
        """
        return (self.status == StepRunStatus.FAILED and isinstance(self.output, dict)
                and self.output.get("transient") is True)

    def _label_input(self) -> Any:
        """The input a reader's name for this row is read from: its own, or its map's item while it is unclaimed."""
        if self.input or not self.is_mapped:
            return self.input
        definition = self.run.policy_version.definition
        if definition.node(self.node_key).input is not None:
            return self.input
        planned = self.run.step_runs.system_context(reason="workflows.row_label").filter(
            node_key=self.node_key[:-len(MAP_BODY_SUFFIX)],
        ).values_list("input", flat=True).first()
        items = planned.get("items") if isinstance(planned, dict) else None
        return items[self.map_index] if isinstance(items, list) and self.map_index < len(items) else self.input

    @classmethod
    def failure_reason_expression(cls) -> models.Case:
        """Read a failed row's retained error without selecting its payload."""
        return models.Case(
            models.When(status=StepRunStatus.FAILED, then=KeyTextTransform("error", "output")),
            default=None, output_field=models.TextField(),
        )

    @property
    def is_mapped(self) -> bool:
        """Identify a map body row by its node identity, including item index zero."""
        return self.node_key.endswith(MAP_BODY_SUFFIX)

    @property
    def is_map(self) -> bool:
        """Identify a map parent from its declaration, including an empty map."""
        return not self.is_mapped and self.run.policy_version.definition.nodes[self.node_key].body is not None

    def map_rows(self) -> Any:
        """Select this map's body rows; ordinary nodes have no matching items."""
        return self.run.step_runs.for_map(self.run_id, self.node_key)

    _map_steps = _MapSteps()

    def map_steps_for(self, actor: Any) -> Any:
        """This map's item rows readable by ``actor``; an ordinary node has none and reads nothing."""
        if not self.is_map:
            return []
        return self.map_rows().with_actor(actor).order_by("map_index")

    @property
    def map_items(self) -> list[Any]:
        """Return the admitted items of this map, empty before admission."""
        return self.input["items"] if self.is_map and self.input else []

    @property
    def map_total(self) -> int:
        """Count admitted items for a map, including after its wait has ended."""
        if not self.is_map:
            return 0
        if "_map_total" in self.__dict__:
            return int(self.__dict__["_map_total"])
        return len(self.map_items)

    @classmethod
    def map_total_expression(cls) -> Coalesce:
        """Count admitted input items in one portable expression for bulk reads."""
        return Coalesce(_JSONArrayLength(KeyTransform("items", "input")), 0, output_field=models.IntegerField())

    @classmethod
    def output_items_expression(cls) -> _JSONArrayLength:
        """Count the ``items`` list a row produced, without loading its output; null when it has none."""
        return _JSONArrayLength(KeyTransform("items", "output"))

    @classmethod
    def map_settled_expression(cls) -> Coalesce:
        """Count terminal body rows in one correlated expression for bulk reads."""
        rows = cast(Any, cls.system_queryset()).for_map(models.OuterRef("run_id"), models.OuterRef("node_key"))
        counts = (rows.filter(status__in=StepRunStatus.terminal_values()).order_by().values("run_id")
                  .annotate(total=models.Count("pk")).values("total"))
        return Coalesce(models.Subquery(counts), 0, output_field=models.IntegerField())

    @property
    def map_settled(self) -> int:
        """Use the same progress expression for ordinary model and optimized reads."""
        if "_map_settled" in self.__dict__:
            return int(self.__dict__["_map_settled"])
        return int(type(self).system_queryset().filter(pk=self.pk)
                   .annotate(_map_settled=self.map_settled_expression()).values_list("_map_settled", flat=True).get())

    @property
    def step(self) -> type[Step]:
        """Resolve the class once from this run's immutable node declaration."""
        return self.run.policy_version.definition.step(self.node_key)

    @property
    def requires_duplicate_acknowledgement(self) -> bool:
        """Whether any attempt on this page may have made a non-idempotent effect.

        A projected marker answers first: with no effect on this page, neither the
        run nor its implementation is read. Idempotency is consulted only after
        that, and a step whose implementation is gone keeps the fail-closed Step
        default.
        """
        projected = "_effect_started" in self.__dict__
        if projected and not self.__dict__["_effect_started"]:
            return False
        if self.run.policy_version.definition.effect_idempotent(self.node_key):
            return False
        if projected:
            return True
        attempts = self.attempts.system_context(reason="workflows.effect_policy")
        return attempts.filter(page_index=self.page_index, effect_started_at__isnull=False).exists()

    @classmethod
    def effect_started_expression(cls) -> models.Exists:
        """Project the current page's effect marker with the step rows."""
        attempts = apps.get_model("workflows", "StepAttempt").objects.system_context(reason="workflows.effect_policy")
        return models.Exists(attempts.filter(
            step_run_id=models.OuterRef("pk"), page_index=models.OuterRef("page_index"),
            effect_started_at__isnull=False,
        ))

    @property
    def admits_in_place_retry(self) -> bool:
        """Whether run and step state admit an in-place retry, before other failures are weighed."""
        run = self.run
        return not (
            run.stopped_at is not None
            or run.status not in {RunStatus.FAILED, RunStatus.WAITING, RunStatus.RUNNING}
            or not (self.status == StepRunStatus.FAILED
                    or self.status == StepRunStatus.WAITING and self.waiting_kind == WaitingKind.ERROR)
            or self.status == StepRunStatus.FAILED and not run.policy_version.definition.retry_allowed(self.node_key)
        )

    @property
    def retry_blocker(self) -> str | None:
        """State-only retry eligibility, shared by the locked action and read surface.

        Every unrouted failure of the run weighs, whoever asks: the run's step rows
        are read elevated, never through the asker's scope.
        """
        if not self.admits_in_place_retry:
            return "This step cannot be retried in place."
        run = self.run
        definition = run.policy_version.definition
        steps = run.step_runs.system_context(reason="workflows.retry_policy")
        failures = tuple((row.pk, row.node_key) for row in steps if definition.unrouted_failure([row]))
        others = sorted(key for pk, key in failures if pk != self.pk)
        return f"Other unrouted failures remain: {', '.join(others)}." if others else None

    def can_retry(self, actor: Any) -> bool:
        """Expose retry eligibility without granting generic writes to engine rows.

        The state gate answers first, so only a row that could retry asks for its
        run's write answer, which a run list's cancel batch may already hold.
        """
        if not self.admits_in_place_retry or not self.run._permission_access("write", actor):
            return False
        return self.retry_blocker is None

    @property
    def starts_reprocess(self) -> bool:
        """Whether a reprocess can start at this row's node: a declared node that ran."""
        return not self.is_mapped and self.status != StepRunStatus.SKIPPED

    def can_reprocess_from(self, actor: Any) -> bool:
        """Whether ``actor`` may reprocess this row's run from its node."""
        return self.starts_reprocess and self.run.can_reprocess(actor)

    @property
    def reprocess_reruns(self) -> list[str]:
        """The labels of the nodes a reprocess from this row's node runs again, in execution order.

        That is the node, every node it reaches, and each node outside its reach whose
        row is not reused; empty when no reprocess can start here.
        """
        if not self.starts_reprocess:
            return []
        definition = self.run.policy_version.definition
        _reused, again = self.run.reprocess_plan(self.node_key)
        nodes = definition.descendants(self.node_key) | {declared_node_key(row.node_key) for row in again}
        return [definition.node_label(key) for key in sorted(nodes, key=definition.ranks.__getitem__)]

    @property
    def reprocess_requires_duplicate_acknowledgement(self) -> bool:
        """Whether a step outside this node's reach that runs again may already have made an external effect.

        The node and what it reaches run again by the operator's choice; a row outside
        that reach reruns only because it never settled, so its possible duplicate
        effect needs the same acknowledgement a retry does.
        """
        if not self.starts_reprocess:
            return False
        _reused, again = self.run.reprocess_plan(self.node_key)
        return any(row.requires_duplicate_acknowledgement for row in again)

    class Meta:
        """Django options for node identity, fences and tick predicates."""

        abstract = True
        rebac_resource_type = "workflows/step_run"
        ordering = ("rank", "map_index", "pk")
        constraints = [
            models.UniqueConstraint(fields=("run", "node_key", "map_index"), name="workflows_step_node_unique"),
            models.CheckConstraint(
                condition=(
                    models.Q(status=StepRunStatus.RUNNING, deadline_at__isnull=False)
                    | (~models.Q(status=StepRunStatus.RUNNING) & models.Q(deadline_at__isnull=True))
                ),
                name="workflows_step_running_deadline",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status=StepRunStatus.WAITING, waiting_kind__isnull=False)
                    | (~models.Q(status=StepRunStatus.WAITING) & models.Q(waiting_kind__isnull=True))
                ),
                name="workflows_step_waiting_kind",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status=StepRunStatus.WAITING, waiting_kind=WaitingKind.TIME,
                             wake_at__isnull=False, wait_reason="")
                    | models.Q(status=StepRunStatus.WAITING, waiting_kind=WaitingKind.RECORD, wait_reason="")
                    | models.Q(status=StepRunStatus.WAITING, waiting_kind=WaitingKind.DECISION, decision__isnull=False,
                               wake_at__isnull=True, wait_reason="")
                    | models.Q(status=StepRunStatus.WAITING, waiting_kind=WaitingKind.RUN,
                               awaited_run__isnull=False, wake_at__isnull=True, wait_reason="")
                    | models.Q(status=StepRunStatus.WAITING, waiting_kind=WaitingKind.MAP,
                               wake_at__isnull=True, wait_reason="")
                    | (models.Q(status=StepRunStatus.WAITING, waiting_kind=WaitingKind.ERROR,
                                wake_at__isnull=True) & ~models.Q(wait_reason=""))
                    | (~models.Q(status=StepRunStatus.WAITING)
                       & models.Q(wake_at__isnull=True, wait_reason=""))
                ),
                name="workflows_step_wait_columns",
            ),
        ]
        indexes = [
            models.Index(
                fields=("wake_at",), condition=models.Q(status=StepRunStatus.WAITING), name="workflows_step_wake"
            ),
            models.Index(
                fields=("deadline_at",),
                condition=models.Q(status=StepRunStatus.RUNNING),
                name="workflows_step_deadline",
            ),
            models.Index(
                fields=("dispatched_at",),
                condition=models.Q(status=StepRunStatus.READY),
                name="workflows_step_dispatch",
            ),
        ]


_StepAttemptManager = AngeeHistoryManager.from_queryset(StepAttemptQuerySet)


class StepAttempt(AngeeDataModel, concrete=True):
    """One committed claim, closed once the attempt finishes."""

    system_written = ('create', 'update', 'delete')
    system_write_reasons = StepRun.system_write_reasons

    sqid_prefix = "wsa_"

    step_run = models.ForeignKey("workflows.StepRun", on_delete=models.CASCADE, related_name="attempts")
    number = models.PositiveIntegerField()
    page_index = models.PositiveIntegerField(default=0, editable=False)
    started_at = models.DateTimeField(db_default=Now())
    finished_at = models.DateTimeField(null=True, blank=True)
    result = StateField(choices_enum=AttemptResult, null=True, blank=True, db_index=False)
    error = DiagnosticTextField(max_length=8192, blank=True, default="")
    stacktrace = DiagnosticTextField(max_length=65536, blank=True, default="")
    effect_started_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
    )
    notes = models.JSONField(default=list, help_text="Reader-facing notes this attempt left, kept when it fails.")

    objects = _StepAttemptManager()

    MAX_NOTES: ClassVar[int] = 50
    MAX_NOTE_MESSAGE: ClassVar[int] = 500
    MAX_NOTE_DATA: ClassVar[int] = 4096

    @classmethod
    def keep_notes(cls, added: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Bound one attempt's notes; the last kept slot says how many were dropped.

        A long message is shortened, and ``data`` over its size bound is dropped, so
        one chatty attempt cannot grow its row without bound.
        """
        notes: list[dict[str, Any]] = []
        dropped = 0
        for note in added:
            if len(notes) >= cls.MAX_NOTES - 1:
                dropped += 1
                continue
            note = dict(note)
            if len(note["message"]) > cls.MAX_NOTE_MESSAGE:
                note["message"] = note["message"][: cls.MAX_NOTE_MESSAGE - 1] + "…"
            if "data" in note and len(canonical_json(note["data"])) > cls.MAX_NOTE_DATA:
                note.pop("data")
            notes.append(note)
        if dropped:
            notes.append({"tone": "warning", "message": f"{dropped} more notes were not kept."})
        return notes

    def __str__(self) -> str:
        """Identify this retained claim within its step."""
        return f"Attempt {self.number}"

    class Meta:
        """Django options for one attempt per claim number."""

        abstract = True
        rebac_resource_type = "workflows/step_attempt"
        constraints = [
            models.UniqueConstraint(fields=("step_run", "number"), name="workflows_attempt_number_unique"),
            models.CheckConstraint(
                condition=(models.Q(finished_at__isnull=True, result__isnull=True)
                           | models.Q(finished_at__isnull=False, result__isnull=False)),
                name="workflows_attempt_finished_result",
            ),
        ]


class StepRecord(RecordRefMixin, AngeeDataModel, concrete=True):
    """One record used by a step, or supplied by its run's trigger."""

    system_written = ('create', 'update', 'delete')
    system_write_reasons = StepRun.system_write_reasons

    merge_policy = MergePolicy.KEEP
    sqid_prefix = "wsrec_"

    run = models.ForeignKey("workflows.WorkflowRun", on_delete=models.CASCADE, related_name="records")
    step_run = models.ForeignKey(
        "workflows.StepRun", on_delete=models.CASCADE, related_name="records", null=True, blank=True,
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT)
    object_id = models.PositiveBigIntegerField()
    record = GenericForeignKey("content_type", "object_id")
    label = models.CharField(max_length=200, blank=True, default="")
    operation = models.CharField(max_length=7, choices=RecordOperation.choices, default=RecordOperation.READ)
    objects = StepRecordManager()

    def __str__(self) -> str:
        """Use the authored evidence label, falling back to its public identity."""
        return self.label or str(self.sqid)

    class Meta:
        """Django options for actor-readable execution records."""

        abstract = True
        rebac_resource_type = "workflows/step_record"
        indexes = [models.Index(fields=("content_type", "object_id"), name="workflows_step_record_target")]
        constraints = [models.UniqueConstraint(
            fields=("run", "step_run", "content_type", "object_id", "operation"),
            name="workflows_step_record_unique",
        )]


class StepWatch(RecordRefMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """One transactional observation and its durable, coalesced wake obligation."""

    system_written = ('create', 'update', 'delete')
    system_write_reasons = StepRun.system_write_reasons

    merge_policy = MergePolicy.MOVE
    merge_identity = (("step_run", "content_type", "object_id"),)
    sqid_prefix = "wsw_"
    step_run = models.ForeignKey("workflows.StepRun", on_delete=models.CASCADE, related_name="watches")
    content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT)
    object_id = models.PositiveBigIntegerField()
    record = GenericForeignKey("content_type", "object_id")
    pending = models.BooleanField(default=False, editable=False)
    objects = StepWatchManager()

    def merge_collapse(self, duplicate: Any) -> bool:
        """Keep the wake obligation when either watch was still pending on its record."""

        if duplicate.pending and not self.pending:
            self.pending = True
            self.save(update_fields=update_fields_with_auto_now(self, {"pending"}))
        return True

    class Meta:
        """Canonical record uniqueness and source capture lookup."""

        abstract = True
        verbose_name_plural = "step watches"
        rebac_resource_type = "workflows/step_watch"
        constraints = [models.UniqueConstraint(
            fields=("step_run", "content_type", "object_id"), name="workflows_watch_record_unique",
        )]
        indexes = [models.Index(fields=("content_type", "object_id"), name="workflows_watch_record")]


class Trigger(ImplementationChoicesMixin, ResourceLoadMixin, AngeeDataModel, concrete=True):
    """Disabled-by-default admission policy with source-scoped domain hooks.

    An ``extends`` donor implementing ``trigger_input`` or ``check_admission``
    declares ``trigger_sources`` as registered source keys. Admission runs all
    matching guards and accepts at most one matching input builder. A record
    source names a model and condition and passes its hooks the record; a
    scheduled source names a recurrence and passes ``record=None`` with the
    keyword ``occurrence``, the aware instant being admitted, so a digest can bind
    its window.
    """

    resource_class = TriggerResource
    sqid_prefix = "wft_"
    workflow = models.ForeignKey("workflows.Workflow", on_delete=models.CASCADE, related_name="triggers")
    source = ImplClassField(TriggerSource)
    model_label = ModelLabelField(max_length=200, blank=True, default="")
    condition = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=False, editable=False)
    granted_targets = models.JSONField(default=list, editable=False)
    """Targets this trigger contributes to the workflow principal's direct tuples."""
    disabled_reason = DiagnosticTextField(blank=True, default="", editable=False)
    enabled_at = models.DateTimeField(null=True, blank=True, editable=False)
    """When the current enablement began; a schedule admits no occurrence before it."""
    recurrence = RecurrenceField()
    """A schedule's RFC-5545 rule; a blank rule runs once, at its start."""
    recurrence_start = models.DateTimeField(null=True, blank=True)
    """A schedule's DTSTART: the rule unrolls from it and takes the parts it omits from it."""
    recurrence_zone = TimeZoneField()
    """The IANA zone a schedule's wall-clock rule unrolls in; blank is the project ``TIME_ZONE``."""
    next_occurrence_at = models.DateTimeField(null=True, blank=True, editable=False)
    """An enabled schedule's next unrecorded occurrence: the tick's cursor, empty once the rule ends."""
    objects = TriggerManager()

    @classmethod
    def include_impl_choice(cls, field_name: str, implementation: type[object]) -> bool:
        """Keep observation-only sources out of trigger admission pickers."""

        if field_name == "source" and issubclass(implementation, TriggerSource):
            return not implementation.watch_only
        return super().include_impl_choice(field_name, implementation)

    @classmethod
    def can_read_impl_choices(cls, field_name: str, actor: Any) -> bool:
        """Workflow authors can configure sources without platform administration."""
        if field_name != "source" or actor is None:
            return False
        model = cls._meta.get_field("workflow").related_model
        assert model is not None and issubclass(model, Workflow)
        workflows = model.objects.with_actor(actor).with_action("write")
        return workflows.exists()

    @property
    def source_class(self) -> type[TriggerSource]:
        """Resolve source behavior through its declared implementation field."""
        try:
            field = self._meta.get_field("source")
            assert isinstance(field, ImplClassField)
            return field.resolve_for(self)
        except ImportError as error:
            raise ImproperlyConfigured(f"Trigger source {self.source!r} cannot be loaded: {error}") from error

    @property
    def source_model(self) -> str:
        """Expose the resolved model's canonical label, retaining unavailable-source configuration.

        A schedule has no source model.
        """
        try:
            source = self.source_class
            return "" if source.scheduled else source.model(self)._meta.label
        except ImproperlyConfigured:
            return self.model_label

    def granted_relationships(self, *, actor: Any) -> tuple[Any, ...]:
        """List the currently stored direct tuples contributed by this trigger."""

        self.workflow.require_access("read", actor)
        if not self.workflow.user_id or not self.granted_targets:
            return ()
        subject = to_subject_ref(self.workflow.user)
        targets = models.Q()
        for value in self.granted_targets:
            targets |= models.Q(
                resource_type=value["resource_type"], resource_id=value["resource_id"],
                relation=value["relation"],
            )
        return tuple(active_relationship_model().objects.filter(
            subject_type=subject.subject_type, subject_id=subject.subject_id,
            optional_subject_relation=subject.optional_relation,
        ).filter(targets).order_by("resource_type", "resource_id", "relation"))

    def validate_configuration(self) -> tuple[Any, Any]:
        """Use the model's final resource input and native filter compiler.

        A schedule has neither and returns ``(None, None)`` once its recurrence is
        valid; a record source carries no recurrence.
        """
        if self.source_class.watch_only:
            raise ValidationError({"source": "Watch-only observations cannot be workflow trigger sources."})
        self._trigger_hooks("trigger_input")
        self._trigger_hooks("check_admission")
        if self.source_class.scheduled:
            if self.model_label or self.condition:
                raise ValidationError("A schedule admits no record; leave its model and condition empty.")
            if self.recurrence_start is None:
                raise ValidationError({"recurrence_start": "A schedule needs its start."})
            validate_zone_name(self.recurrence_zone)
            Recurrence(self.recurrence).validate()
            if self.workflow.subject_model:
                raise ValidationError("A schedule starts runs without a subject; this workflow requires one.")
            return None, None
        if self.recurrence or self.recurrence_start is not None or self.recurrence_zone:
            raise ValidationError({"recurrence": "Only a schedule trigger has a recurrence."})
        model = self.source_class.model(self)
        if self.workflow.subject_model and self.workflow.subject_model != model._meta.label:
            raise ValidationError("The trigger source does not match the workflow subject model.")
        return model, GraphQLSchemas.from_discovery().resource_filter(model, self.condition)

    def trigger_input(self, record: Any, *, occurrence: datetime | None = None) -> dict[str, Any]:
        """Domain extensions build admitted input; source adapters never do."""
        return {}

    def check_admission(self, record: Any, *, actor: Any, occurrence: datetime | None = None) -> None:
        """Domain extensions may reject this record or occurrence without disabling the trigger."""

    def _trigger_hooks(self, name: str) -> list[Any]:
        """Select only source-declared donor hooks in stable order; reject ambiguous input."""
        hooks = []
        for donor in type(self).mro():
            hook = donor.__dict__.get(name)
            if hook is None or donor is Trigger:
                continue
            sources = donor.__dict__.get("trigger_sources")
            if not isinstance(sources, tuple) or any(not isinstance(source, str) for source in sources):
                raise ImproperlyConfigured(f"{donor.__name__}.{name} must declare trigger_sources as a tuple of keys.")
            if self.source in sources:
                hooks.append((donor, hook))
        hooks.sort(key=lambda item: (item[0].__module__, item[0].__qualname__))
        if name == "trigger_input" and len(hooks) > 1:
            raise ImproperlyConfigured("Multiple trigger_input hooks contribute to this source.")
        return [hook for _, hook in hooks]

    def admission_input(self, record: Any, *, occurrence: datetime | None = None) -> dict[str, Any]:
        """Build source-specific input from at most one declared domain contributor.

        Hooks of a record source receive the record; a schedule's receive ``None`` and
        its ``occurrence``.
        """
        hooks = self._trigger_hooks("trigger_input")
        extra = {} if occurrence is None else {"occurrence": occurrence}
        return hooks[0](self, record, **extra) if hooks else Trigger.trigger_input(self, record, **extra)

    def admit_record(self, record: Any, *, actor: Any, occurrence: datetime | None = None) -> None:
        """Apply every source-specific domain admission policy."""
        hooks = self._trigger_hooks("check_admission")
        extra = {} if occurrence is None else {"occurrence": occurrence}
        if hooks:
            for hook in hooks:
                hook(self, record, actor=actor, **extra)
        else:
            Trigger.check_admission(self, record, actor=actor, **extra)

    def next_occurrence(self, after: datetime) -> datetime | None:
        """Return this schedule's first occurrence strictly after ``after``, or ``None`` once the rule ends."""
        if self.recurrence_start is None:
            return None
        return Recurrence(self.recurrence).get_occurrence_after(
            self.recurrence_start, after, zone=self.recurrence_zone,
        )

    def due_occurrences(self, until: datetime) -> list[datetime]:
        """Return the occurrences from the cursor up to and including ``until``, at most one page.

        :attr:`next_occurrence_at` is the first of them; a longer catch-up resumes
        next tick from the cursor the caller moves past the last one returned.
        """
        cursor = self.next_occurrence_at
        if cursor is None or cursor > until or self.recurrence_start is None:
            return []
        following = Recurrence(self.recurrence).occurrences_after(
            self.recurrence_start, cursor, until, zone=self.recurrence_zone, limit=SCHEDULE_PAGE_LIMIT - 1,
        )
        return [cursor, *following]

    def validate_enablement(self, moment: datetime) -> datetime | None:
        """Refuse a schedule that would never run or could not start its workflow; return its first occurrence.

        A schedule must occur after ``moment``, which refuses a one-off start already
        past and an ended or never-matching rule, and its workflow must accept the
        input it would be admitted with. A record source returns ``None``.
        """
        if not self.source_class.scheduled:
            return None
        first = self.next_occurrence(moment)
        if first is None:
            raise ValidationError(
                "The schedule never occurs after now: its start has passed, its rule has ended, "
                "or its rule matches no date."
            )
        published = self.workflow.published
        if published is not None:
            published.definition.validate_input(self.admission_input(None, occurrence=first))
        return first

    def rule_fields(self) -> tuple[str, ...]:
        """Name the fields that state this trigger's rule: its record scope and condition, or its schedule.

        Changing one disables an enabled trigger (:meth:`clean`); ``workflow`` is never changed.
        """
        return (
            "condition", "source", "model_label", "recurrence", "recurrence_start", "recurrence_zone",
            *self.source_class.scope_fields,
        )

    def changes_rule_of(self, stored: Trigger) -> bool:
        """Whether this trigger states a rule other than ``stored``'s, the row as committed.

        ``model_label`` is compared as :meth:`clean` stores it, so a caller may ask
        before cleaning: a resource load keeps the activation of a trigger whose
        rule it re-applies unchanged.
        """
        for name in self.rule_fields():
            field = self._meta.get_field(name)
            if not isinstance(field, models.Field):
                raise ImproperlyConfigured(f"Trigger configuration {name!r} must be a forward field.")
            value = self._stored_model_label() if name == "model_label" else getattr(self, field.attname)
            if value != getattr(stored, field.attname):
                return True
        return False

    def _stored_model_label(self) -> str:
        """Return ``model_label`` as it is stored: blank for a fixed source, else Django's canonical label."""
        return "" if self.source_class.model_label else ModelLabelField.normalize(self.model_label)

    def clean(self) -> None:
        """Validate authoring and require disabling before changing an enabled rule."""
        super().clean()
        self.model_label = self._stored_model_label()
        self.validate_configuration()
        previous = type(self).system_queryset().filter(pk=self.pk).first() if self.pk else None
        # Engine-owned activation facts come from the stored row, never from a stale instance.
        self.granted_targets = previous.granted_targets if previous is not None else []
        self.enabled_at = previous.enabled_at if previous is not None else None
        self.next_occurrence_at = previous.next_occurrence_at if previous is not None else None
        if previous is not None and self.workflow_id != previous.workflow_id:
            raise ValidationError("A trigger's workflow cannot be changed.")
        if self.enabled and (previous is None or not previous.enabled):
            raise ValidationError("Enable triggers through the manager action.")
        if previous is not None and self.changes_rule_of(previous):
            if previous.enabled and self.enabled:
                raise ValidationError("Disable the trigger before editing its rule.")
            self.disabled_reason = "Trigger configuration changed; enable it again."

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate native saves as well as resource writes."""
        with transaction.atomic():
            previous = None
            if not self._state.adding:
                previous = type(self).objects.lock_stored(self)
            elif self.pk:
                type(self).objects.lock_grants(self.workflow_id)
            self.clean()
            self.workflow.require_access("write", self.actor())
            if not self.enabled:
                self.enabled_at = self.next_occurrence_at = None
                if kwargs.get("update_fields") is not None:
                    kwargs["update_fields"] = {
                        *kwargs["update_fields"], "enabled", "disabled_reason", "enabled_at", "next_occurrence_at",
                    }
            super().save(*args, **kwargs)
            if previous is not None and previous.enabled and not self.enabled:
                apps.get_model("workflows", "TriggerEvent").objects.skip_pending_occurrences(self)
            if previous is not None and previous.granted_targets and not self.enabled:
                type(self).objects.reconcile_grants(self, ())

    def __str__(self) -> str:
        """Identify the source and its model's reader-facing noun, or a schedule's rule."""
        try:
            source_class = self.source_class
            source = source_class.display_label()
            if source_class.scheduled:
                return f"{source}: {self.recurrence}" if self.recurrence else source
            model = source_class.model(self)
        except (ImproperlyConfigured, ValidationError):
            source = str(self.source)
            try:
                model = apps.get_model(self.model_label)
            except (LookupError, ValueError):
                return source
        return f"{source}: {model._meta.verbose_name}"

    class Meta:
        """Compose admission configuration and its permission identity."""

        abstract = True
        rebac_resource_type = "workflows/trigger"
        indexes = [models.Index(
            fields=("next_occurrence_at",), condition=models.Q(enabled=True, next_occurrence_at__isnull=False),
            name="workflows_trigger_cursor",
        )]


class TriggerEvent(RecordRefMixin, AngeeDataModel, concrete=True):
    """One retained admission fact per trigger and concrete record reference, or per schedule occurrence.

    An occurrence row names no record. Only the latest due occurrence awaits
    admission; earlier ones are skipped, never admitted.
    """

    system_written = ('create', 'update', 'delete')
    system_write_reasons = (
        "workflows.capture",
        "workflows.source_dispatch",
        "workflows.schedule_stop",
        "workflows.retention",
        "workflows.disable_trigger",
        "workflows.admit",
        "workflows.schedule",
        "workflows.drain",
        "workflows.deleted_record",
    )

    merge_policy = MergePolicy.KEEP
    sqid_prefix = "wfe_"

    trigger = models.ForeignKey("workflows.Trigger", on_delete=models.PROTECT, related_name="events")
    record_content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, null=True, blank=True)
    record_object_id = models.PositiveBigIntegerField(null=True, blank=True)
    record = GenericForeignKey("record_content_type", "record_object_id")
    occurs_at = models.DateTimeField(null=True, blank=True)
    """The schedule occurrence this row admits; record rows leave it empty."""
    changed_at = models.DateTimeField(db_default=Now())
    evaluated_at = models.DateTimeField(null=True, blank=True)
    admitted_at = models.DateTimeField(null=True, blank=True)
    skipped_at = models.DateTimeField(null=True, blank=True)
    """When a later due occurrence superseded this one before admission."""
    rejection = DiagnosticTextField(blank=True, default="")
    objects = TriggerEventManager()

    @classmethod
    def validate_persistence_operation(cls, operation: str, reason: str | None) -> None:
        """Only the exact event owner admits removal outside ordinary retention."""
        if operation == "delete" and reason == "workflows.discard_events":
            return
        super().validate_persistence_operation(operation, reason)

    def __str__(self) -> str:
        """Use the public ledger identity without resolving its protected record."""
        return str(self.sqid)

    class Meta:
        """Enforce concrete ledger identity independently of retained runs."""

        abstract = True
        rebac_resource_type = "workflows/trigger_event"
        constraints = [models.UniqueConstraint(
            fields=("trigger", "record_content_type", "record_object_id"), name="workflows_trigger_record_unique",
        ), models.UniqueConstraint(
            fields=("trigger", "occurs_at"), condition=models.Q(occurs_at__isnull=False),
            name="workflows_trigger_occurrence_unique",
        ), models.CheckConstraint(
            condition=models.Q(admitted_at__isnull=True) | models.Q(evaluated_at__isnull=False),
            name="workflows_event_admission_evaluated",
        ), models.CheckConstraint(
            condition=(
                models.Q(occurs_at__isnull=True, record_content_type__isnull=False, record_object_id__isnull=False,
                         skipped_at__isnull=True)
                | (models.Q(occurs_at__isnull=False, record_content_type__isnull=True, record_object_id__isnull=True)
                   & (models.Q(skipped_at__isnull=True) | models.Q(admitted_at__isnull=True)))
            ),
            name="workflows_event_record_or_occurrence",
        )]
        indexes = [models.Index(
            fields=("changed_at", "id"), condition=models.Q(admitted_at__isnull=True, skipped_at__isnull=True),
            name="workflows_event_pending",
        )]


WorkflowRole = role_anchor("workflows/role", name="WorkflowRole")
"""Table-less REBAC type anchor for the workflow ``editor`` and ``runner`` roles."""
