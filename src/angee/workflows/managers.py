"""Workflow admission, publication, fenced execution and operator recovery."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from graphlib import TopologicalSorter
from heapq import heapify, heappop, heappush
from itertools import batched
from typing import TYPE_CHECKING, Annotated, Any, Self, cast
from uuid import UUID, uuid4

from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.db.models import NOT_PROVIDED, CharField, Count, Exists, F, Max, Model, OuterRef, Q, QuerySet, Sum, Value
from django.db.models.deletion import ProtectedError, RestrictedError
from django.db.models.functions import Cast, Concat, Greatest, Least, Now
from django_cte import CTE, with_cte
from pydantic import Field, TypeAdapter
from pydantic import ValidationError as PydanticValidationError
from rebac import GenericTarget, actor_context, generic_target, system_context, to_subject_ref
from rebac.actors import is_sudo
from rebac.errors import MissingActorError, NoActorResolvedError
from rebac.managers import RebacQuerySet
from rebac.relation_loading import relation_actor

from angee.base.fields.text import ModelLabelField
from angee.base.locks import LockKey
from angee.base.managers import AngeeManager, AngeeUnscopedManager
from angee.base.models.append_only import AppendOnlyQuerySet
from angee.base.models.identity import public_id_of
from angee.base.models.locks import StaleRevisionError, require_revision
from angee.base.permissions import actor_user_id, reader_queryset, relation_read_queryset
from angee.base.querysets import AngeeQuerySet, by_key, query_batch_size, row_lock_paths
from angee.base.refs import RecordRef, generic_pointer_model, record_view_refs
from angee.base.serialization import canonical_json_sha256
from angee.base.signals import changes_muted, mute_changes, send_bulk_update
from angee.base.validators import validate_value
from angee.provenance.contrib.angee.exceptions import CreationKeyConflict
from angee.provenance.contrib.angee.managers import AngeeHistoryManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet, AngeeHistoryUnscopedQuerySet
from angee.provenance.evidence import EvidenceReference
from angee.provenance.querysets import HistoryQuerySet
from angee.workflows.definition import (
    MAP_BODY_SUFFIX,
    Body,
    Definition,
    DefinitionInvalid,
    Issue,
    ReferenceAdmission,
    SourcedWorkflowExtension,
    keep_operator_config,
    resolve_await_contracts,
)
from angee.workflows.execution import executor
from angee.workflows.scheduling import ExecutionLimits, MissingWorkflowScheduler, get_scheduler
from angee.workflows.signals import notify_run_state_after_commit, run_lock_scope
from angee.workflows.states import (
    ERROR_OUTCOME,
    AttemptResult,
    NodeKey,
    RunOrigin,
    RunRelation,
    RunStatus,
    StepRunStatus,
    WaitingKind,
)
from angee.workflows.steps import StepMode, Superseded
from angee.workflows.transactions import (
    RECOVERY_LOCK_TIMEOUT,
    atomic_with_lock_timeout,
    database_timeout,
    is_lock_timeout,
    isolate_failure,
    recovery_expired,
)
from angee.workflows.triggers import DelegationTarget, TriggerSource

if TYPE_CHECKING:
    from angee.base.querysets import AngeeUnscopedQuerySet
    from angee.workflows.models import (
        StepAttempt,
        StepRecord,
        StepRun,
        StepWatch,
        Workflow,
        WorkflowRun,
        WorkflowVersion,
    )

logger = logging.getLogger(__name__)
PRUNE_BATCH_LIMIT = 25
"""Prune examines at most 25 roots per tick; blocked roots retry after one day."""


@dataclass
class _RunLocks:
    """READY snapshots and deferred watch cleanup for one outermost run lock."""

    ready: dict[int, dict[int, str]] = field(default_factory=dict)
    settled_steps: set[int] = field(default_factory=set)

    @contextmanager
    def collect(self) -> Iterator[None]:
        token = _held_runs.set(self)
        try:
            yield
            # A concurrent writer can latch its watch while addon release waits for the record.
            # A savepoint rollback or a later wait in this scope may still need the watch.
            if self.settled_steps:
                with system_context(reason="workflows.lock_run"):
                    watches = apps.get_model("workflows", "StepWatch").objects
                    watches.filter(step_run_id__in=self.settled_steps).exclude(
                        step_run__status=StepRunStatus.WAITING,
                        step_run__waiting_kind=WaitingKind.RECORD,
                    ).delete()
        finally:
            _held_runs.reset(token)


_held_runs: ContextVar[_RunLocks | None] = ContextVar("workflows_held_runs", default=None)
_BLOCK_ACTION: TypeAdapter[NodeKey] = TypeAdapter(NodeKey)


@dataclass(frozen=True)
class DraftSave:
    """A conditional draft save and its complete validation diagnostics."""

    revision: int
    issues: list[Issue]


@dataclass(frozen=True)
class PublishResult:
    """The published version and readable parents that need republishing."""

    version: Any
    dependents: tuple[str, ...]


@dataclass(frozen=True)
class Unpublication:
    """What an unpublish changed: whether it withdrew a version, the triggers it disabled, readable dependents."""

    withdrawn: bool
    disabled_triggers: int
    dependents: tuple[str, ...]


class CancellationBusy(ValidationError):
    """The run tree is still in use. Deferred cancellation can retry with the same actor."""


@dataclass(frozen=True)
class Cancellation:
    """The facts observed and changed under the cancellation lock."""

    canceled: bool
    steps: int
    children: int = 0

    @property
    def message(self) -> str:
        """Describe the actual transition, including terminal-run cleanup."""
        changes = []
        if self.steps:
            noun = "step" if self.steps == 1 else "steps"
            changes.append(f"{self.steps} open {noun} canceled")
        if self.children:
            noun = "run" if self.children == 1 else "runs"
            changes.append(f"{self.children} child {noun} canceled")
        if not self.canceled and not changes:
            return "Nothing to cancel."
        return "; ".join(["Run canceled" if self.canceled else "Run already finished", *changes]) + "."


class StepConfiguration(Body):
    """A client identity and typed declaration for rowless outcome authoring."""

    node: str


_CONFIGURATIONS: TypeAdapter[list[StepConfiguration]] = TypeAdapter(
    Annotated[list[StepConfiguration], Field(max_length=100)]
)


WORKFLOW_PUBLICATION_FIELDS = frozenset({"published", "published_id", "key", "subject_model"})


class PublicationHeld(ValidationError):
    """A workflow publication cannot change during an explicit hold."""


class _WorkflowPublicationWrites[T: Workflow](HistoryQuerySet[T]):
    """Keep every ordinary collection write out of a held publication."""

    def _update_publication_hold(self, token: UUID | None) -> int:
        return super().update(publication_hold=token)

    def update(self, **kwargs: Any) -> int:
        if "publication_hold" in kwargs:
            raise PublicationHeld("Use the workflow publication hold owner.")
        if not WORKFLOW_PUBLICATION_FIELDS.intersection(kwargs):
            return super().update(**kwargs)
        with transaction.atomic(using=self.db):
            targets = self.with_action("write").for_write().scoped() if isinstance(self, RebacQuerySet) else self
            rows = list(
                targets.order_by("pk")
                .select_for_update(
                    of=row_lock_paths(self.model),
                    no_key=True,
                )
                .values_list("pk", "publication_hold")
            )
            if any(token is not None for _, token in rows):
                raise PublicationHeld("Release the workflow publication hold before changing its identity or version.")
            return super(_WorkflowPublicationWrites, self.filter(pk__in=[pk for pk, _ in rows])).update(**kwargs)

    def bulk_create(
        self,
        objs: Iterable[T],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[T]:
        rows = list(objs)
        fields = None if update_fields is None else list(update_fields)
        protected = WORKFLOW_PUBLICATION_FIELDS | {"publication_hold"}
        if any(row.publication_hold is not None for row in rows) or protected.intersection(fields or ()):
            raise PublicationHeld("Use the workflow publication owner for protected fields.")
        return super().bulk_create(
            rows,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=fields,
            unique_fields=unique_fields,
        )


class WorkflowQuerySet[T: Workflow](_WorkflowPublicationWrites[T], AngeeHistoryQuerySet[T]):
    """Authorized workflow queries with the publication hold write guard."""


class WorkflowUnscopedQuerySet[T: Workflow](_WorkflowPublicationWrites[T], AngeeHistoryUnscopedQuerySet[T]):
    """Keep native base-manager writes subject to the same publication guard."""


WorkflowUnscopedManager = AngeeUnscopedManager.from_queryset(WorkflowUnscopedQuerySet)
_WorkflowManagerBase = AngeeManager.from_queryset(WorkflowQuerySet)


class WorkflowManager[T: Workflow](_WorkflowManagerBase[T]):
    """Own the editable document and the immutable publication sequence."""

    def _publication_rows(self) -> WorkflowQuerySet[T]:
        return cast("WorkflowQuerySet[T]", self.model.system_queryset().using(self.db))

    def _publication_hold_rows(self, publications: Mapping[int, int], token: UUID, actor: Any) -> list[T]:
        if actor is None:
            raise PermissionDenied("A publication hold requires an explicit workflow writer.")
        if not isinstance(token, UUID) or not publications:
            raise ValidationError("A publication hold requires a token and an exact version selection.")
        # Serialize claims on the same token even if their row selections
        # are disjoint. The durable membership stays on the Workflow rows.
        database = connections[self.db]
        if database.vendor == "postgresql":
            with database.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    [LockKey("workflow-publication-hold", (str(token),)).name],
                )
        accessible = self._publication_rows()
        rows = list(accessible.filter(pk__in=publications).order_by("pk").lock_if_supported(no_key=True))
        if len(rows) != len(publications):
            raise ValidationError("A selected workflow is unavailable.")
        for row in rows:
            row.require_access("write", actor=actor)
        if any(row.published_id is None or row.published_id != publications[row.pk] for row in rows):
            raise PublicationHeld("A selected workflow no longer has the expected publication.")
        members = set(accessible.filter(publication_hold=token).values_list("pk", flat=True))
        if members and members != set(publications):
            raise PublicationHeld("The token identifies a different workflow publication selection.")
        return rows

    def acquire_publication_hold(self, publications: Mapping[int, int], *, token: UUID, actor: Any) -> None:
        """Hold these exact publications atomically until the same token is released."""
        with transaction.atomic(using=self.db):
            rows = self._publication_hold_rows(publications, token, actor)
            if any(row.publication_hold not in (None, token) for row in rows):
                raise PublicationHeld("A selected workflow already has a publication hold.")
            self._publication_rows().filter(
                pk__in=[row.pk for row in rows if row.publication_hold is None],
            )._update_publication_hold(token)

    def verify_publication_hold(self, publications: Mapping[int, int], *, token: UUID, actor: Any) -> None:
        """Require a complete existing hold without reacquiring released rows."""
        with transaction.atomic(using=self.db):
            rows = self._publication_hold_rows(publications, token, actor)
            if any(row.publication_hold != token for row in rows):
                raise PublicationHeld("The exact workflow publication hold is missing.")

    def release_publication_hold(self, publications: Mapping[int, int], *, token: UUID, actor: Any) -> None:
        """Release an exact, authorized held selection; a mismatch writes nothing."""
        with transaction.atomic(using=self.db):
            self.verify_publication_hold(publications, token=token, actor=actor)
            self._publication_rows().filter(pk__in=publications)._update_publication_hold(None)

    def _resolved_document(self, draft: Any, actor: Any) -> tuple[Any, list[Issue]]:
        """Snapshot awaited contracts and config references through the publishing actor.

        A user's draft then validates each node's otherwise valid config again with
        ``{"actor": actor}`` as Pydantic context, so typed fields that admit their
        values for an actor (an inference model's role and uses) refuse them here as
        ``config_reference`` issues. A system install has no actor and skips that pass.
        """
        try:
            definition = Definition.model_validate(draft)
        except PydanticValidationError:
            return draft, []
        issues = self._resolve_awaits(list(definition.declarations()), actor)
        document = definition.model_dump(mode="json", by_alias=True)
        for key, path, relation, item in definition.config_references():
            try:
                with actor_context(actor) if actor is not None else nullcontext():
                    resolved = apps.get_model("resources", "Resource").objects.resolve_config_reference(
                        item,
                        relation=relation,
                    )
                # Relation paths index both objects (str) and arrays (int).
                parent: Any = document
                for part in path[:-1]:
                    parent = parent[part]
                parent[path[-1]] = resolved
            except (
                ValueError,
                LookupError,
                ValidationError,
                ImproperlyConfigured,
                PermissionDenied,
                MissingActorError,
                NoActorResolvedError,
            ) as error:
                issues.append(Issue(node=key, path=list(path), code="config_reference", message=str(error)))
        if actor is not None:
            refused = {issue.node for issue in issues if issue.code == "config_reference"}
            issues.extend(self._admission_issues(Definition.model_validate(document), actor, skip=refused))
        return document, issues

    @staticmethod
    def _admission_issues(definition: Definition, actor: Any, *, skip: set[str | None]) -> list[Issue]:
        """Validate each parsable config with the actor in context, and check the records it names.

        A node's ``grant_targets`` are refused while the publisher cannot delegate
        them; ``Definition.check`` owns the rest.
        """
        issues: list[Issue] = []
        for key, node, path in definition.declarations():
            if key in skip:
                continue
            try:
                if node.parsed_config is None:
                    continue
            except ImproperlyConfigured, ValidationError:
                continue  # A config that fails to parse at all is the definition check's issue.
            try:
                with actor_context(actor):
                    validate_value(
                        node.implementation.config_model,
                        node.config,
                        field="config",
                        context={"actor": actor},
                    )
            except ValidationError as error:
                issues.extend(
                    Issue(node=key, path=[*path, *field.split(".")], code="config_reference", message=message)
                    for field, messages in error.message_dict.items()
                    for message in messages
                )
                continue
            try:
                targets = node.implementation.grant_targets(node.parsed_config)
            except ValidationError as error:
                issues.extend(
                    Issue(node=key, path=[*path, "config"], code="publisher_access", message=message)
                    for message in error.messages
                )
                continue
            issues.extend(
                Issue(
                    node=key,
                    path=[*path, "config"],
                    code="publisher_access",
                    message=f"You cannot give this workflow {target.relation} on {target.target_label(actor=actor)}.",
                )
                for target in targets
                if not target.permits(actor)
            )
        return issues

    def published_step_config(self, key: str, step: str) -> Any:
        """Return the parsed config of ``step`` in workflow ``key``'s published version, or ``None``.

        ``None`` also when the workflow is absent or unpublished. The read is a
        system read: a published graph's configuration is deployment metadata, which
        callers compose into an actor-scoped decision of their own.
        """
        workflow = self.model.system_queryset().filter(key=key).select_related("published").first()
        published = workflow.published if workflow is not None else None
        return published.definition.step_config(step) if published is not None else None

    def _resolve_awaits(self, declarations: list[tuple[str, Body, list[str | int]]], actor: Any) -> list[Issue]:
        """Resolve all awaited contracts from the readable published versions, in one read-scoped query."""
        readable = self.model.objects.with_actor(actor) if actor is not None else self.model.system_queryset()
        expects_keys = {
            expects
            for _, node, _ in declarations
            if node.step == "await_run" and isinstance(expects := node.config.get("expects"), str) and expects
        }
        published = (
            {
                expected.key: expected.published
                for expected in readable.select_related("published").filter(
                    key__in=expects_keys, published__isnull=False
                )
                if expected.published is not None
            }
            if expects_keys
            else {}
        )
        return resolve_await_contracts(
            declarations,
            lambda key: published[key].definition.output_schemas if key in published else None,
        )

    def authoring_outcomes(
        self, configurations: list[dict[str, Any]], *, actor: Any
    ) -> list[tuple[str, dict[str, str], list[Issue], dict[str, Any] | None, dict[str, Any] | None]]:
        """Resolve each unfinished node independently under the viewer's read scope.

        Each node also gives its configured input and output schemas, so an editor can offer
        the fields a binding may name; a node whose config does not parse gives none.
        """
        try:
            entries = _CONFIGURATIONS.validate_python(configurations)
        except PydanticValidationError as error:
            raise ValidationError(
                {
                    ".".join(["configurations", *(str(part) for part in issue["loc"])]): [issue["msg"]]
                    for issue in error.errors()
                }
            ) from error
        declarations: list[tuple[str, Body, list[str | int]]] = [
            (entry.node, entry, ["nodes", entry.node]) for entry in entries
        ]
        resolved_issues = self._resolve_awaits(declarations, actor)
        projected = []
        for key, node, path in declarations:
            outcomes, issues = Definition.node_outcomes(key, node, path)
            issues = [issue for issue in resolved_issues if issue.node == key] + issues
            input_schema, output_schema = Definition.node_schemas(node) if not issues else (None, None)
            projected.append((key, outcomes, issues, input_schema, output_schema))
        return projected

    def _published_dependents(self, workflow: Any, actor: Any) -> tuple[str, ...]:
        """Name readable published parents whose frozen contract names this workflow."""
        readable = self.model.objects.with_actor(actor) if actor is not None else self.model.system_queryset()
        parents = (
            readable.exclude(pk=workflow.pk)
            .filter(published__isnull=False)
            .values_list(
                "key",
                "published__document",
            )
        )
        return tuple(
            sorted(
                key
                for key, document in parents
                if any(
                    node.step == "await_run" and node.config.get("expects") == workflow.key
                    for _, node, _ in Definition.model_validate(document).declarations()
                )
            )
        )

    def save_identity(
        self,
        *,
        key: str,
        name: str,
        description: str = "",
        subject_model: str = "",
        actor: Any = None,
    ) -> Any:
        """Save an authorized identity with a canonical, version-stable subject model."""
        if subject_model:
            try:
                subject_model = ModelLabelField.normalize(subject_model)
            except ValidationError as error:
                raise DefinitionInvalid(
                    [
                        Issue(
                            path=["subject_model"],
                            code="subject_model",
                            message=f"Unknown subject model {subject_model!r}.",
                        ),
                    ]
                ) from error
        with transaction.atomic():
            with system_context(reason="workflows.save_identity locate target"):
                workflow = self.filter(key=key).first()
            identity = {"name": name, "description": description, "subject_model": subject_model}
            # A new workflow asks create about the row get_or_create would insert, the candidate its save checks.
            candidate = workflow or self.model(key=key, **identity)
            actor = candidate.require_access("write" if workflow else "create", actor)
            with actor_context(actor) if actor is not None else nullcontext():
                workflow, _ = self.get_or_create(key=key, defaults=identity)
                workflow.require_access("write", actor)
                workflow = self.filter(pk=workflow.pk).lock_if_supported(no_key=True).get()
                workflow.name = name
                workflow.description = description
                workflow.subject_model = subject_model
                workflow.save(update_fields={"name", "description", "subject_model", "updated_at"})
                return workflow

    def save_draft(
        self,
        workflow: Any,
        *,
        draft: Any,
        expected_revision: int,
        node_keys: object = None,
        layout: Any = None,
        actor: Any = None,
    ) -> DraftSave:
        """Save one parsable registered document with optimistic concurrency."""

        actor = workflow.require_access("write", actor)
        with system_context(reason="workflows.save_draft revision preflight"):
            current = self.filter(pk=workflow.pk).values_list("draft_revision", flat=True).first()
        require_revision(expected=expected_revision, current=current, minimum=0)
        draft, layout = Definition.rekey(draft, keys=node_keys, layout=layout)
        resolved, resolution_issues = self._resolved_document(draft, actor)
        with system_context(reason="workflows.save_draft"):
            definition, issues = Definition.check(resolved, subject_model=workflow.subject_model)
            issues.extend(resolution_issues)
            if definition is None or any(issue.blocks_draft for issue in issues):
                raise DefinitionInvalid(issues)
            # Whoever saves the draft has it before them; a notice of what a declaration replaced has been met.
            values = {
                "draft": draft,
                "draft_revision": F("draft_revision") + 1,
                "updated_at": Now(),
                "declaration_notice": "",
            }
            if layout is not None:
                values["layout"] = layout
            changed = self.filter(pk=workflow.pk, draft_revision=expected_revision).update(**values)
            if not changed:
                current = self.filter(pk=workflow.pk).values_list("draft_revision", flat=True).first()
                raise StaleRevisionError(expected_revision, current)
        return DraftSave(expected_revision + 1, issues)

    def publish(
        self,
        workflow: Any,
        *,
        expected_revision: int,
        actor: Any = None,
        extensions: Sequence[SourcedWorkflowExtension] | None = None,
    ) -> PublishResult:
        """Publish as a user, or install without an actor; report readable dependents.

        Publishing needs ``publish``: a workflow's own editors and managers, not the workflow-wide editor role.
        """

        actor = workflow.require_access("publish", actor)
        publisher_id = actor_user_id(to_subject_ref(actor)) if actor is not None else None
        if actor is not None and publisher_id is None:
            raise ValidationError("Workflow publication requires a user-backed actor.")
        with transaction.atomic():
            with system_context(reason="workflows.publish"):
                current = self.filter(pk=workflow.pk).lock_if_supported(no_key=True).get()
            require_revision(expected=expected_revision, current=current.draft_revision, minimum=0)
            published = current.published
            if extensions is None:
                extensions = current.retained_extensions()
            source = current.draft
            try:
                source = (
                    Definition.model_validate(source)
                    .with_extensions(extensions)
                    .model_dump(
                        mode="json",
                        by_alias=True,
                    )
                )
            except PydanticValidationError:
                pass
            resolved, resolution_issues = self._resolved_document(source, actor)
            definition, issues = Definition.check(resolved, subject_model=current.subject_model)
            issues.extend(resolution_issues)
            if issues:
                raise DefinitionInvalid(issues)
            assert definition is not None
            document = definition.published_document()
            admission = ReferenceAdmission.checked(
                current.reference_admission,
                definition=definition,
                subject_model=current.subject_model,
            ).model_dump(mode="json")
            digest = canonical_json_sha256(document)
            version: WorkflowVersion
            if (
                published is not None
                and published.content_hash == digest
                and published.subject_model == current.subject_model
                and published.reference_admission == admission
            ):
                version = published
            else:
                if current.publication_hold is not None:
                    raise PublicationHeld("Release the workflow publication hold before publishing a new version.")
                with system_context(reason="workflows.publish"):
                    number = current.versions.aggregate(number=Max("number"))["number"] or 0
                    version = current.versions.create(
                        number=number + 1,
                        document=document,
                        subject_model=current.subject_model,
                        reference_admission=admission,
                        content_hash=digest,
                        published_by_id=publisher_id,
                    )
                    self.filter(pk=current.pk).update(published=version, updated_at=Now())
            return PublishResult(version, self._published_dependents(current, actor))

    def unpublish(self, workflow: Any, *, actor: Any = None) -> Unpublication:
        """Withdraw the published version so the workflow cannot start, and disable its triggers.

        Needs ``publish``, as publishing does. The draft, every version, every run
        and the history stay: runs already started finish on their own version, and
        publishing again serves the draft with the extensions the withdrawn version
        composed. Each enabled trigger is disabled with its reason and its grants
        released (:meth:`TriggerManager.disable_unpublished`). A workflow already
        unpublished is left as it is. A workflow an addon still declares is published
        again when the load installs a change to its row. The result names the readable
        published parents whose ``await_run`` expects this workflow; their runs cannot
        start it until it is published again.
        """

        actor = workflow.require_access("publish", actor)
        with transaction.atomic():
            with system_context(reason="workflows.unpublish"):
                current = self.filter(pk=workflow.pk).lock_if_supported(no_key=True).get()
                withdrawn = current.published_id is not None
                disabled = 0
                if withdrawn:
                    self.filter(pk=current.pk).update(published=None, updated_at=Now())
                    disabled = apps.get_model("workflows", "Trigger").objects.disable_unpublished(current.pk)
            return Unpublication(withdrawn, disabled, self._published_dependents(current, actor))

    def install_definition(
        self,
        *,
        key: str,
        name: str,
        draft: Any,
        description: str = "",
        subject_model: str = "",
        publish: bool = True,
        layout: Any = None,
        actor: Any = None,
        extensions: Sequence[SourcedWorkflowExtension] | None = (),
        reference_admission: Any = NOT_PROVIDED,
    ) -> Any:
        """Install a declared document through the same draft and publish verbs.

        A step's configuration that an operator set since the declaration was
        last installed is kept (:func:`~angee.workflows.definition.keep_operator_config`).
        What a changed declaration replaces is logged and kept as the workflow's
        ``declaration_notice`` until a draft is next saved. A kept value the
        document no longer validates with gives way to the declaration as written.
        """

        if reference_admission is not NOT_PROVIDED:
            if actor is not None or not is_sudo():
                raise PermissionDenied("Only a trusted install may set reference admission.")
            reference_admission = ReferenceAdmission.checked(
                reference_admission,
                definition=Definition.model_validate(draft).with_extensions(extensions or ()),
                subject_model=subject_model,
            ).model_dump(mode="json")
        with transaction.atomic(), actor_context(actor) if actor is not None else nullcontext():
            workflow = self.save_identity(
                key=key,
                name=name,
                description=description,
                subject_model=subject_model,
                actor=actor,
            )
            notice = workflow.declaration_notice

            def install(document: Any) -> None:
                saved = self.save_draft(
                    workflow,
                    draft=document,
                    expected_revision=workflow.draft_revision,
                    layout=layout,
                    actor=actor,
                )
                declaration = {"declared_draft": draft, "declaration_notice": merged.notice or notice}
                if reference_admission is not NOT_PROVIDED:
                    declaration["reference_admission"] = reference_admission
                with system_context(reason="workflows.install_definition declaration"):
                    self.filter(pk=workflow.pk).update(**declaration)
                if publish:
                    self.publish(
                        workflow,
                        expected_revision=saved.revision,
                        actor=actor,
                        extensions=extensions,
                    )
                elif extensions or workflow.reference_admission:
                    ReferenceAdmission.checked(
                        declaration.get("reference_admission", workflow.reference_admission),
                        definition=Definition.model_validate(document).with_extensions(extensions or ()),
                        subject_model=workflow.subject_model,
                    )

            merged = keep_operator_config(draft, stored=workflow.draft, base=workflow.declared_draft)
            try:
                with transaction.atomic():
                    install(merged.document)
            except DefinitionInvalid:
                if not merged.kept:
                    raise
                merged = merged.as_declared(draft)
                install(draft)
            if merged.replaced:
                notice = merged.notice
                logger.warning("Workflow %s: %s", key, notice)
            workflow.refresh_from_db()
            return workflow


class WorkflowRunQuerySet[T: WorkflowRun](AngeeQuerySet[T]):
    """Own run locks and the delivery obligation every lock holder acquires."""

    def for_subject(self, record: Any) -> Any:
        """Select the canonical subject without changing this queryset's read scope."""
        return self.filter(self.model.record_filter(record))

    def about_filter(self, records: Any, *, operations: tuple[str, ...] | None = None, limit: int | None = None) -> Q:
        """Subject/evidence membership; a bounded selection retains this queryset's scope.

        Without a limit this is a structural predicate usable by the base manager.
        Ancestry expansion and authorization belong to ``about``'s caller scope.
        """
        if not isinstance(records, (list, tuple)):
            records = (records,)
        subject_filter = Q(pk__in=[])
        targets = Q(pk__in=[])
        evidence_model = apps.get_model("workflows", "StepRecord")
        for record in records:
            targets |= evidence_model.record_filter(record)
            subject_filter |= self.model.record_filter(record)
        links = evidence_model._base_manager.filter(targets)
        if operations is not None:
            links = links.filter(operation__in=operations)
        if limit is None:
            return subject_filter | Q(pk__in=links.order_by().values("run_id"))
        subjects = (
            self.filter(subject_filter)
            .first_per_group(
                "subject_content_type_id",
                "subject_object_id",
                order_by=["-created_at", "-pk"],
                limit=limit,
            )
            .values("pk")
        )
        # django-stubs widens values(); Django retains the base queryset's window methods.
        per_run = cast(
            "AngeeUnscopedQuerySet[StepRecord]",
            links.values(
                "content_type_id",
                "object_id",
                "run_id",
            ).annotate(_created=Max("run__created_at")),
        )
        link_runs = per_run.first_per_group(
            "content_type_id",
            "object_id",
            order_by=[F("_created").desc(), F("run_id").desc()],
            limit=limit,
        ).values("run_id")
        return Q(pk__in=subjects) | Q(pk__in=link_runs)

    def about(
        self,
        records: Any,
        *,
        operations: tuple[str, ...] | None = None,
        ancestors: bool = True,
        limit: int | None = None,
    ) -> Any:
        """Runs that worked on readable records and all readable ancestors, oldest first.

        A run is about a record from its admission when the record is its subject or
        a declared relation of its input, and from a step's settlement when the step
        records it. :meth:`concerns` is the inverse. The ancestors come from one
        recursive walk inside the same statement, whatever their depth or number; this
        queryset's filters and read scope select from what the walk reaches.
        """

        rows = self.filter(self.about_filter(records, operations=operations, limit=limit))
        if ancestors:
            # An unreadable run's ancestors are unreadable (run read includes parent->read),
            # so scoping the whole walk once drops nothing a scoped walk would keep.
            rows = self.filter(pk__in=rows._tree_ids(ancestors=True))
        return rows.order_by("created_at", "pk").distinct()

    def with_ancestors(self) -> Self:
        """Return these runs and all readable ancestors of either relation."""
        return self._with_tree(ancestors=True)

    def with_descendants(self) -> Self:
        """Return these runs and all readable owned and continuation descendants."""
        return self._with_tree(ancestors=False)

    def _with_tree(self, *, ancestors: bool) -> Self:
        if self.query.is_empty():
            return cast("Self", reader_queryset(self.model, relation_actor(self)).none())
        seeds = self if self.query.is_sliced else self.order_by()
        return cast(
            "Self",
            relation_read_queryset(self.model, self).filter(
                pk__in=seeds._tree_ids(ancestors=ancestors),
            ),
        )

    def concerns[M: Model](self, model: type[M], *, descendants: bool = True) -> RebacQuerySet[M]:
        """The ``model`` records these runs and their readable descendants are about: the inverse of :meth:`about`.

        A run is about its subject and every record it links: each declared input
        relation admission linked, with no step, and each record its steps recorded,
        whatever the operation. ``descendants`` walks down to every readable child run
        and theirs in turn, as ``about``'s ``ancestors`` walks up; without it only these
        runs count. Either way the read is one data statement, REBAC's revision reads
        aside: the walk is a recursive common table expression inside it, so no run id is
        loaded or bound, however deep or wide the runs reach. The statement reads the
        child runs that exist when it is evaluated. A slice keeps its runs.

        Records are read as these runs read (``relation_read_queryset``): a run this
        queryset cannot read contributes nothing, and a record its reader cannot read
        is absent. Records do not inherit the runs' system scope: build and evaluate the
        result inside ``system_context(...)``; a ``system_queryset()`` run set read
        outside it raises ``MissingActorError``. Links keep the identity they retained,
        so a merged record answers as itself; ``about(record.canonical())`` reads back
        from its survivor. The subject column still counts because runs admitted before
        admission linked the subject are about it only through that column.
        """
        rows = self if self.query.is_sliced else self.order_by()
        runs: Any = rows.values("pk")
        if descendants:
            runs = rows.with_descendants().values("pk")
        content_type = ContentType.objects.get_for_model(generic_pointer_model(model))
        links = apps.get_model("workflows", "StepRecord")._base_manager.filter(run__in=runs, content_type=content_type)
        subjects = self.model._base_manager.filter(pk__in=runs, subject_content_type=content_type)
        return relation_read_queryset(model, self).filter(
            pk__in=links.order_by()
            .values("object_id")
            .union(
                subjects.order_by().values("subject_object_id"),
                all=True,
            )
        )

    def _tree_ids(self, *, ancestors: bool) -> QuerySet[T, dict[str, Any]]:
        """Ids of these runs and every ancestor, or every descendant, as one recursive walk.

        Structural, through the base manager: the caller scopes the result. ``UNION``
        drops a run the walk reaches again, so even a cycle written past admission ends.
        """
        base = self.model._base_manager.order_by()
        parent = F("parent_step__run_id")

        def walk(tree: CTE) -> QuerySet[T, dict[str, Any]]:
            # Django prunes a statically empty UNION branch. Keep the
            # nonrecursive term syntactically present even for an empty seed.
            seed = Q(pk__in=self.values("pk")) | Q(pk__isnull=True)
            start = base.filter(seed).values("pk", parent=parent)
            reached = (
                tree.join(base, pk=tree.col.parent) if ancestors else tree.join(base, parent_step__run_id=tree.col.pk)
            )
            return start.union(reached.values("pk", parent=parent))

        tree = CTE.recursive(walk, name="workflows_run_tree")
        return with_cte(tree, select=tree.join(base, pk=tree.col.pk).values("pk"))

    def working_on(self, record: Any) -> Any:
        """Unfinished runs whose subject is ``record`` or that created or changed it.

        Deleting the record cancels these; their own ancestors are not included.
        """
        return self.exclude(status__in=RunStatus.terminal_values()).about(
            record,
            operations=("created", "changed"),
            ancestors=False,
        )

    def blocking(self, record: Any, action: str) -> Any:
        """Return open runs whose pinned definition blocks an action on ``record``."""

        try:
            action = _BLOCK_ACTION.validate_python(action, strict=True)
        except PydanticValidationError as error:
            raise ValidationError({"action": "A workflow action must be a stable lowercase identifier."}) from error
        target = generic_target(record)
        model = target.content_type.model_class()
        if model is None:
            raise ValidationError("The blocked record model is no longer installed.")
        token = f"{model._meta.label}:{action}"
        # A block is policy: it holds whether or not the caller may read the run (an import's
        # run belongs to the workflow's service user, not to the clerk posting the bill), so the
        # open runs and their pinned definitions are read under the policy's own system scope.
        version_model = apps.get_model("workflows", "WorkflowVersion")
        with system_context(reason="workflows.blocking_policy"):
            runs = (
                self.model.objects.system_context(reason="workflows.blocking_policy")
                .exclude(status__in=RunStatus.terminal_values())
                .about(record, ancestors=False)
            )
            version_ids = set(runs.order_by().values_list("version_id", flat=True))
            blocked = [
                version_id
                for version_id, document in version_model.system_queryset()
                .filter(pk__in=version_ids)
                .values_list("pk", "document")
                if token in Definition.model_validate(document).blocks
            ]
            return self.model.system_queryset().filter(
                pk__in=list(runs.filter(version_id__in=blocked).order_by().values_list("pk", flat=True)),
            )

    def admits(self, run_id: int, generation: int, *, lock: bool) -> bool:
        """Check that the run still exists and has never ended since this work was admitted.

        With lock=True keep the same no-key update lock as lock_run through the caller's commit.
        """
        rows = self.filter(pk=run_id)
        if lock:
            rows = rows.lock_if_supported(no_key=True)
        return rows.values_list("generation", flat=True).first() == generation

    @contextmanager
    def lock_run(self, run_id: int, *, skip_locked: bool = False, timeout: timedelta | None = None) -> Iterator[Any]:
        """Snapshot READY stamps under the run lock and deliver changes after commit.

        The outermost scope owns one dispatch for all its nested run locks.
        A failed nested scope restores the snapshot before its savepoint.
        """
        locks = _held_runs.get()
        outermost = locks is None
        if locks is None:
            locks = _RunLocks()
        held = locks.ready
        previous = held.copy()
        steps = apps.get_model("workflows", "StepRun").objects
        try:
            with transaction.atomic(), ExitStack() as scope:
                if outermost:
                    # Commit callbacks may acquire a run lock in their own transaction.
                    scope.enter_context(locks.collect())
                    run_lock_scope.send(sender=self.model, contexts=scope)
                with (
                    system_context(reason="workflows.lock_run"),
                    database_timeout(timeout, setting="lock_timeout") if timeout is not None else nullcontext(),
                    transaction.atomic() if timeout is not None else nullcontext(),
                ):
                    run = self.filter(pk=run_id).lock_if_supported(no_key=True, skip_locked=skip_locked).first()
                    if run is not None and run.pk not in held:
                        held[run.pk] = dict(steps.filter(run_id=run.pk).ready_stamps())
                yield run
                if outermost and held:
                    snapshots = {pk: stamp for rows in held.values() for pk, stamp in rows.items()}
                    with system_context(reason="workflows.lock_run.deliveries"):
                        ready = tuple(
                            (pk, stamp)
                            for pk, stamp in steps.filter(run_id__in=sorted(held)).ready_for_delivery().ready_stamps()
                            if snapshots.get(pk) != stamp
                        )
                    if ready:
                        scheduler = get_scheduler()
                        transaction.on_commit(lambda: scheduler.dispatch(ready), robust=True)
        except BaseException:
            held.clear()
            held.update(previous)
            raise

    @contextmanager
    def lock_owned_runs(
        self,
        run_id: int,
        *,
        skip_locked: bool = False,
        timeout: timedelta | None = None,
    ) -> Iterator[Any]:
        """Freeze a run and the owned descendants its terminal cleanup may close."""
        with self._lock_run_tree((run_id,), owned_only=True, skip_locked=skip_locked, timeout=timeout) as runs:
            yield runs

    @contextmanager
    def lock_run_tree(
        self,
        run_ids: Iterable[int],
        *,
        skip_locked: bool = False,
        timeout: timedelta | None = None,
    ) -> Iterator[list[T]]:
        """Freeze admitted root runs and all descendants as named system work.

        The domain owner authorizes admission before it calls this complete
        structural read and locks the subject only after the forest. Child admission
        takes its parent lock, so it cannot introduce hidden work behind a held ancestor.
        Recheck root membership under the subject's admission gate. An unavailable requested run leaves
        this snapshot incomplete and yields an empty list.
        """
        if not is_sudo():
            raise PermissionDenied("Freezing an entire run forest requires named system work.")
        rows = cast("WorkflowRunQuerySet[T]", self.model.system_queryset())
        with rows._lock_run_tree(run_ids, owned_only=False, skip_locked=skip_locked, timeout=timeout) as runs:
            yield runs

    @contextmanager
    def _lock_run_tree(
        self,
        run_ids: Iterable[int],
        *,
        owned_only: bool,
        skip_locked: bool,
        timeout: timedelta | None,
    ) -> Iterator[list[T]]:
        pending = list(set(run_ids))
        heapify(pending)
        seen = set(pending)
        relations = {"relation": RunRelation.OWNED} if owned_only else {}
        with ExitStack() as stack, system_context(reason="workflows.lock_run_tree"):
            runs: list[T] = []
            while pending:
                run_id = heappop(pending)
                run = stack.enter_context(self.lock_run(run_id, skip_locked=skip_locked, timeout=timeout))
                if run is None:
                    yield []
                    return
                runs.append(run)
                # Admission inserts a child only after its parent exists and
                # locks the parent before allocating the child's id.
                children = self.filter(parent_step__run_id=run_id, **relations).order_by().values_list("pk", flat=True)
                for child_id in children:
                    if child_id not in seen:
                        seen.add(child_id)
                        heappush(pending, child_id)
            yield runs

    def retention_candidates(self) -> Any:
        """Return old terminal roots, letting marked blockers yield to later batches."""
        return self.filter(
            Q(parent_step__isnull=True) | Q(relation=RunRelation.CONTINUATION),
            Q(prune_after__isnull=True) | Q(prune_after__lte=Now()),
            status__in=RunStatus.terminal_values(),
            finished_at__lt=Now() - timedelta(days=settings.ANGEE_WORKFLOW_RETENTION_DAYS),
        )


class StepRecordQuerySet[T: StepRecord](AppendOnlyQuerySet[T], AngeeQuerySet[T]):
    """Keep retained admission references immutable until their run is pruned."""

    def change_related_records(self) -> tuple[RecordRef, ...]:
        """Publish distinct concern identities and their inherited views without loading evidence rows.

        The rows are read elevated, including through a run's ``records`` bound to a reader.
        """
        rows = self.system_context(reason="workflows.change_concerns")
        identities = rows.order_by().values_list("content_type_id", "object_id").distinct()
        return record_view_refs(
            *(
                self.model(content_type_id=content_type_id, object_id=object_id).record_ref
                for content_type_id, object_id in identities
            )
        )


StepRecordManager = AngeeManager.from_queryset(StepRecordQuerySet)


_WorkflowRunManagerBase = AngeeManager.from_queryset(WorkflowRunQuerySet)


class WorkflowRunManager[T: WorkflowRun](_WorkflowRunManagerBase[T]):
    """Own run admission, cancellation and retained row updates under the run lock."""

    def start(
        self,
        workflow: Any,
        *,
        actor: Any,
        subject: Any = None,
        input: Any = None,
        request_key: str | None = None,
        version: Any = None,
        reprocess_of: Any = None,
        parent_step: Any = None,
        relation: str | None = None,
        trigger_event: Any = None,
        from_node: str | None = None,
        by_record: bool = False,
    ) -> Any:
        """Insert the pinned version, origin and sole cause together, or replay the same request.

        ``by_record`` says the subject record's own owner starts the run for that
        record, with no person asking (origin ``record``); it is a cause of its
        own, so it takes a subject and no other cause.

        A reprocess ``from_node`` runs on the reprocessed run's version and starts
        with copies of the rows ``Definition.reprocess_plan`` reuses; the first plan
        then readies the node and every other row that runs again.
        """

        actor = workflow.require_access("comment", actor)
        if actor is None:
            raise PermissionDenied("A run requires an actor.")
        if from_node is not None and reprocess_of is None:
            raise ValidationError("Only a reprocess starts from a node.")
        if (parent_step is None and relation is not None) or (
            parent_step is not None and relation not in RunRelation.values
        ):
            raise ValidationError("A child requires an owned or continuation relation and a parent step.")
        if sum(cause is not None for cause in (parent_step, reprocess_of, trigger_event)) + by_record > 1:
            raise ValidationError("A run can have only one cause.")
        if by_record and subject is None:
            raise ValidationError("A run its record starts needs that record as its subject.")
        origin = (
            RunOrigin.WORKFLOW
            if parent_step is not None
            else RunOrigin.REPROCESS
            if reprocess_of is not None
            else RunOrigin.TRIGGER
            if trigger_event is not None
            else RunOrigin.RECORD
            if by_record
            else RunOrigin.MANUAL
        )
        payload = {} if input is None else input
        with (
            transaction.atomic(),
            self.lock_run(parent_step.run_id) if parent_step is not None else nullcontext(None) as parent,
            system_context(reason="workflows.start"),
        ):
            if parent_step is not None:
                if parent is None:
                    raise ValidationError("The parent run no longer exists.")
                parent.require_access("comment", actor)
                if request_key is None:
                    request_key = f"child:{parent_step.sqid}:{parent_step.page_index}"
            # Keep each admission's snapshot local: refreshing a shared instance
            # can clear its publication cache while another thread reads it.
            workflow = type(workflow).objects.with_actor(actor).get(pk=workflow.pk)
            target = generic_target(subject) if subject is not None else None
            principal_id = actor_user_id(to_subject_ref(actor))
            identity = dict(
                run_as_id=principal_id,
                subject_content_type_id=target.content_type.pk if target is not None else None,
                subject_object_id=target.object_id if target is not None else None,
                parent_step_id=parent_step.pk if parent_step is not None else None,
                reprocess_of_id=reprocess_of.pk if reprocess_of is not None else None,
                trigger_event_id=trigger_event.pk if trigger_event is not None else None,
                origin=origin,
                relation=relation,
            )

            def replay(run: Any) -> Any:
                run.version.validate_subject_model(type(subject) if subject is not None else None)
                if (
                    run.version.workflow_id != workflow.pk
                    or any(getattr(run, key) != value for key, value in identity.items())
                    or run.input != run.version.definition.validate_input(payload)
                ):
                    raise CreationKeyConflict("request_key already identifies a different request.")
                if (policy := run.reference_policy) is not None and policy.applies_to(actor):
                    run.policy_version.admit_references(run.input, actor, subject=run.subject_reference)
                return run.with_actor(actor)

            if request_key is not None and (existing := self.filter(request_key=request_key).first()) is not None:
                return replay(existing)
            if parent is not None and (
                parent.is_terminal
                or not parent.step_runs.system_context(reason="workflows.start")
                .fenced(parent_step)
                .lock_if_supported(no_key=True)
                .exists()
            ):
                raise Superseded("The parent attempt cannot admit a child.")
            version = version or workflow.published
            if version is None or version.workflow_id != workflow.pk:
                raise ValidationError("A published version of this workflow is required.")
            reused = []
            if from_node is not None:
                if version.pk != reprocess_of.version_id:
                    raise ValidationError("A reprocess from a node runs on the reprocessed run's version.")
                prior = reprocess_of.step_runs.system_context(reason="workflows.start")
                reused, _again = version.definition.reprocess_plan(prior.order_by("rank", "map_index", "pk"), from_node)
            principal_workflow = (
                apps.get_model("workflows", "Workflow").system_queryset().filter(user_id=principal_id).first()
                if principal_id is not None
                else None
            )
            if principal_workflow is not None:
                granted = (
                    apps.get_model("workflows", "Trigger")
                    .system_queryset()
                    .filter(
                        workflow=principal_workflow,
                        enabled=True,
                    )
                    .order_by("pk")
                    .values_list("granted_targets", flat=True)
                )
                version.require_publisher_access(
                    DelegationTarget.from_stored(value) for values in granted for value in values
                )
            normalized = version.definition.validate_input(payload)
            records = version.admit_references(
                normalized,
                actor,
                subject=EvidenceReference(model=subject._meta.label, id=public_id_of(subject))
                if subject is not None
                else None,
            )
            targets = {generic_target(record) for record in records}
            try:
                with transaction.atomic():
                    run = self.create(
                        version=version,
                        input=normalized,
                        request_key=request_key,
                        **identity,
                    )
            except IntegrityError:
                existing = self.filter(request_key=request_key).first() if request_key is not None else None
                if existing is None:
                    raise
                return replay(existing)
            evidence_model = apps.get_model("workflows", "StepRecord")
            evidence_model.objects.bulk_create(
                evidence_model(run=run, content_type=source.content_type, object_id=source.object_id)
                for source in sorted(targets, key=lambda item: (item.content_type.pk, item.object_id))
            )
            if reused:
                steps = run.step_runs.system_context(reason="workflows.start")
                steps.bulk_create(
                    [
                        steps.model(
                            run=run,
                            node_key=row.node_key,
                            map_index=row.map_index,
                            rank=row.rank,
                            status=row.status,
                            outcome=row.outcome,
                            input=row.input,
                            output=row.output,
                            # The attempts that produced a reused result stay on the row that ran them.
                            reused_from_id=row.reused_from_id or row.pk,
                        )
                        for row in reused
                    ]
                )
            with self.lock_run(run.pk) as locked:
                locked.admit_subject()
                executor.advance(locked)
                if locked.status == RunStatus.RUNNING:
                    notify_run_state_after_commit(
                        type(locked),
                        run_id=locked.pk,
                        previous_status=None,
                        status=locked.status,
                        using=locked._state.db,
                    )
            return locked.with_actor(actor)

    def cancel_abandoned(self, run_id: int) -> None:
        """Close unawaited owned children after the parent's terminal write commits."""
        with system_context(reason="workflows.cancel_abandoned"):
            parent = self.filter(pk=run_id, status__in=RunStatus.terminal_values()).first()
            if parent is None:
                return
            awaited = parent.step_runs.exclude(awaited_run_id=None).values("awaited_run_id")
            abandoned = self.filter(parent_step__run=parent, relation=RunRelation.OWNED).exclude(pk__in=awaited)
            for child in abandoned.order_by("pk").only("pk"):
                try:
                    self._cancel_tree(child.pk, actor=parent.run_as, timeout=RECOVERY_LOCK_TIMEOUT)
                except CancellationBusy:
                    child.cancel_on_commit(None)

    def _cancel_locked(self, runs: list[Any], *, actor: Any) -> Cancellation:
        """Cancel open rows in an already-held tree without rewriting terminal facts."""
        steps = children = 0
        canceled = bool(runs and not runs[0].is_terminal)
        for index, run in enumerate(runs):
            transitioning, changed = run.cancel_owned_work(actor=actor)
            children += bool(index and transitioning)
            steps += changed
        return Cancellation(canceled, steps, children)

    def cancel(self, run: Any, *, actor: Any = None, timeout: timedelta | None = timedelta(seconds=5)) -> Cancellation:
        """Cancel open rows after DATABASE work releases its lock, retaining terminal run facts."""

        if not self.model.system_queryset().filter(pk=run.pk).exists():
            return Cancellation(False, 0)
        actor = run.require_access("cancel", actor)
        return self._cancel_tree(run.pk, actor=actor, timeout=timeout)

    def _cancel_tree(self, run_id: int, *, actor: Any, timeout: timedelta | None) -> Cancellation:
        """Keep the lock budget through descendant, decision, subject and receiver cleanup."""
        try:
            with atomic_with_lock_timeout(timeout), self.lock_owned_runs(run_id) as runs:
                if runs and actor is None:
                    actor = runs[0].run_as
                return self._cancel_locked(runs, actor=actor)
        except OperationalError as error:
            if is_lock_timeout(error):
                logger.info("Workflow cancellation for run %s deferred because a lock was busy.", run_id)
                raise CancellationBusy("The run is still running. Retry cancellation.") from error
            raise

    def reprocess(
        self,
        run: Any,
        *,
        actor: Any = None,
        from_node: str | None = None,
        accept_duplicate: bool = False,
    ) -> Any:
        """Reprocess a terminal run as its requesting operator; the retained run never changes.

        The replacement runs on the current publication. From a node, it runs on the
        retained run's version instead, under ``Definition.reprocess_plan``: the node,
        every node it reaches and every unsettled row outside that reach run again,
        and the other settled rows are reused. The node must be a declared step of
        the run that ran; a rerun row outside its reach that may already have made an
        external effect requires ``accept_duplicate``. A run with an open replacement
        refuses another, so a repeated request cannot start two.
        """

        actor = run.require_access("write", actor)
        if accept_duplicate and actor is None:
            raise PermissionDenied("A duplicate-effect acknowledgement requires an actor.")
        with self.lock_run(run.pk) as retained:
            with system_context(reason="workflows.reprocess"):
                if not retained.is_terminal:
                    raise ValidationError("Only terminal runs can be reprocessed.")
                if self.filter(reprocess_of=retained).exclude(status__in=RunStatus.terminal_values()).exists():
                    raise ValidationError("A replacement of this run is still open; let it finish or stop it first.")
                workflow = retained.version.workflow
                subject = retained.declared_subject()
                version = None
                if from_node is not None:
                    step = retained.step_runs.filter(node_key=from_node, map_index=0).first()
                    if step is None or not step.starts_reprocess:
                        raise ValidationError("A reprocess starts at a step of the run that ran.")
                    step.run = retained
                    if step.reprocess_requires_duplicate_acknowledgement and not accept_duplicate:
                        raise ValidationError(
                            "A step that runs again may already have made an external effect; "
                            "accept a possible duplicate to reprocess from here."
                        )
                    version = retained.version
            return self.start(
                workflow,
                actor=actor,
                subject=subject,
                input=retained.input,
                reprocess_of=retained,
                version=version,
                from_node=from_node,
            )

    def discard_exact(self, run_ids: Collection[int], *, actor: Any) -> int:
        """Discard exactly the admitted forest, including its unshared questions and events.

        An explicit actor must manage every run. Missing runs, unselected descendants,
        replacements, external waiters and live claims refuse the entire transaction.
        Waiting work settles through cancellation before ordinary root deletion; native
        protected references, history and contributed question teardown remain in force.
        """
        if actor is None:
            raise PermissionDenied("Discarding runs requires an explicit managing actor.")
        expected = frozenset(run_ids)
        if not expected:
            return 0
        steps = apps.get_model("workflows", "StepRun").objects
        attempts = apps.get_model("workflows", "StepAttempt").objects
        decisions = apps.get_model("decisions", "Decision").objects
        events = apps.get_model("workflows", "TriggerEvent").objects
        with transaction.atomic(), system_context(reason="workflows.discard"), self.lock_run_tree(expected) as runs:
            if {run.pk for run in runs} != expected:
                raise ValidationError("The admitted work changed; include its complete descendant set.")
            for run in runs:
                copy(run).require_access("manage", actor)
            if self.filter(reprocess_of_id__in=expected).exclude(pk__in=expected).exists():
                raise ValidationError("A replacement lies outside the admitted work.")
            if steps.filter(awaited_run_id__in=expected).exclude(run_id__in=expected).exists():
                raise ValidationError("A waiter lies outside the admitted work.")
            if (
                steps.filter(run_id__in=expected, status=StepRunStatus.RUNNING).exists()
                or attempts.filter(step_run__run_id__in=expected, finished_at__isnull=True).exists()
            ):
                raise ValidationError("A live claim or external IO lease must settle before discard.")
            requesters = decisions.model.requester_querysets()
            questions = {
                pk
                for rows in requesters
                if rows.model is self.model
                for pk in rows.filter(pk__in=expected, _decision_id__isnull=False).values_list(
                    "_decision_id", flat=True
                )
            }
            if any(
                (rows.exclude(pk__in=expected) if rows.model is self.model else rows)
                .filter(_decision_id__in=questions)
                .exists()
                for rows in requesters
            ):
                raise ValidationError("A question is shared with work outside the admitted set.")
            event_ids = {run.trigger_event_id for run in runs if run.trigger_event_id is not None}
            # Use the same cancellation owner and scope as ordinary cancellation.
            self._cancel_locked(runs, actor=actor)
            with system_context(reason="workflows.discard"):
                self._delete_locked(runs)
            decisions.discard_exact(questions, actor=actor)
            events.discard_exact(event_ids, actor=actor)
        return len(expected)

    def _delete_locked(self, runs: Sequence[Any]) -> None:
        """Delete an admitted locked set in native dependency order, shared with retention."""
        ids = {run.pk for run in runs}
        before: dict[int, set[int]] = {pk: set() for pk in sorted(ids)}
        for pk, parent, predecessor in (
            self.filter(pk__in=ids)
            .order_by("pk")
            .values_list(
                "pk",
                "parent_step__run_id",
                "reprocess_of_id",
            )
        ):
            for cause in (parent, predecessor):
                if cause in before:
                    before[cause].add(pk)
        steps = apps.get_model("workflows", "StepRun").objects
        steps.filter(run_id__in=ids, awaited_run_id__in=ids).update(awaited_run=None)
        for pk in TopologicalSorter({pk: sorted(dependencies) for pk, dependencies in before.items()}).static_order():
            self.filter(pk=pk).delete()

    def prune(self) -> int:
        """Delete bounded old owned trees, marking protected roots for a later retry."""
        count = 0
        with system_context(reason="workflows.retention"):
            candidates = list(
                self.retention_candidates()
                .order_by("finished_at", "pk")
                .values_list("pk", flat=True)[:PRUNE_BATCH_LIMIT]
            )
            for run_id in candidates:
                if recovery_expired():
                    break
                with (
                    isolate_failure(f"prune candidate {run_id}", lock_timeout=RECOVERY_LOCK_TIMEOUT),
                    self.lock_owned_runs(run_id, skip_locked=True) as runs,
                ):
                    if not runs or not self.retention_candidates().filter(pk=run_id).exists():
                        continue
                    try:
                        with transaction.atomic(), ExitStack() as continuation_locks:
                            ids = [run.pk for run in runs]
                            if (
                                apps.get_model("decisions", "Decision")
                                .objects.filter(
                                    requesting_steps__run_id__in=ids,
                                )
                                .open()
                                .exists()
                            ):
                                raise ProtectedError("A decision is still open.", runs)
                            continuation_ids = (
                                self.filter(
                                    parent_step__run_id__in=ids,
                                    relation=RunRelation.CONTINUATION,
                                )
                                .order_by("pk")
                                .values_list("pk", flat=True)
                            )
                            continuations = [
                                continuation_locks.enter_context(self.lock_run(pk, skip_locked=True))
                                for pk in continuation_ids
                            ]
                            if any(run is None or not run.is_terminal for run in [*runs, *continuations]):
                                raise ProtectedError("A descendant is still running.", runs)
                            self._delete_locked(runs)
                        count += len(runs)
                    except (ProtectedError, RestrictedError) as error:
                        self.filter(pk=run_id).update(
                            prune_after=Now() + timedelta(days=1),
                            prune_reason=str(error.args[0]),
                            updated_at=Now(),
                        )
        return count


def unfinished_run_merge_guard(record: Any) -> str | None:
    """Refuse merging away a record an unfinished run works on (an ``ANGEE_MERGE_GUARDS`` entry).

    Retiring the merged record would cancel those runs while their watches move to
    the record that is kept.
    """
    with system_context(reason="workflows.unfinished_run_merge_guard"):
        if not apps.get_model("workflows", "WorkflowRun").objects.working_on(record).exists():
            return None
    return f"Workflow runs still working on this record ({public_id_of(record)}) must finish or be canceled first."


class StepWatchManager[T: StepWatch](AngeeHistoryManager[T]):
    """Own transactional observation, durable change capture and wait admission."""

    def register(self, step_run: Any, records: tuple[Any, ...], *, actor: Any) -> None:
        """Observe saves after ordered target locks; precondition reads must also lock.

        Called inside a DATABASE body savepoint. Registration is immediately
        visible to that body's later saves and rolls back with a failed body.
        Callers needing an atomic predicate use ctx.load(..., lock=True) first.
        """
        targets = {}
        for record in records:
            TriggerSource.check_model(type(record))
            if record.pk is None:
                raise PermissionDenied("Read access to a saved watched record is required.")
            target = generic_target(record)
            targets[(target.content_type.pk, target.object_id)] = target
        with system_context(reason="workflows.watch_register"):
            for _, target in sorted(targets.items()):
                model = target.content_type.model_class()
                assert model is not None
                model._default_manager.filter(pk=target.object_id).select_for_update(
                    no_key=True,
                    of=row_lock_paths(model),
                ).get()
            for record in records:
                readable = type(record).objects.with_actor(actor)
                if not readable.filter(pk=record.pk).exists():
                    raise PermissionDenied("Read access to a saved watched record is required.")
            for target in targets.values():
                self.get_or_create(step_run=step_run, content_type=target.content_type, object_id=target.object_id)

    def wait_kind(self, step_run: Any, until: datetime | None) -> WaitingKind:
        """Admit a record wait, or require the time wait's explicit deadline."""
        with system_context(reason="workflows.watch_wait"):
            if self.filter(step_run=step_run).exists():
                return cast(WaitingKind, WaitingKind.RECORD)
        if until is None:
            raise ValidationError("A wait requires a deadline or a watched record.")
        return cast(WaitingKind, WaitingKind.TIME)

    def record_changes(self, *, locked_targets: tuple[GenericTarget, ...]) -> None:
        """Latch watched sources while dispatch holds their canonical record locks.

        Registration takes the same locks, so an absent watch stays absent
        through capture. A matching source keeps its own savepoint and wake,
        including when that source occurs more than once.
        """
        if len(locked_targets) > 1:
            try:
                with transaction.atomic(), system_context(reason="workflows.watch_capture"):
                    prepare_id = self.model._meta.get_field("object_id").get_prep_value
                    observations = [
                        ((target.content_type.pk, prepare_id(target.object_id)), target) for target in locked_targets
                    ]
                    groups: dict[int, set[int]] = {}
                    for (content_type_id, object_id), _target in observations:
                        groups.setdefault(content_type_id, set()).add(object_id)
                    watched: set[tuple[int, int]] = set()
                    for content_type_id, keys in sorted(groups.items()):
                        matches = (
                            self.filter(content_type_id=content_type_id)
                            .order_by()
                            .values_list("object_id", flat=True)
                            .distinct()
                        )
                        for chunk in batched(sorted(keys), query_batch_size(matches)):
                            watched.update(
                                (content_type_id, object_id) for object_id in matches.filter(object_id__in=chunk)
                            )
                locked_targets = tuple(target for key, target in observations if key in watched)
            except Exception:
                logger.exception("Workflow watch capture failed.")
                return
        for target in locked_targets:
            try:
                with transaction.atomic(), system_context(reason="workflows.watch_capture"):
                    if self.filter(**target.lookups(self.model, "record")).update(pending=True):
                        try:
                            scheduler = get_scheduler()
                        except MissingWorkflowScheduler:
                            logger.exception("Workflow watch is pending without a scheduler.")
                        else:
                            scheduler.wake_records(target.content_type.pk, target.object_id)
            except Exception:
                logger.exception("Workflow watch capture failed.")


class StepRunQuerySet[T: StepRun](AngeeQuerySet[T]):
    """Own conditional step transitions and database-clock candidate scopes."""

    def _write_transition(self, **values: Any) -> int:
        """Publish affected targets after a conditional state write, retaining its fence."""

        with transaction.atomic():
            keys = list(self.lock_if_supported().order_by("pk").values_list("pk", flat=True))
            changed = sum(batch.update(**values) for batch in by_key(self, keys))
            if changed and not changes_muted():
                rows = self.model._base_manager.defer("input", "output", "state")
                for batch in by_key(rows, keys):
                    send_bulk_update(sender=self.model, instances=batch, update_fields=values)
            return changed

    def nodes(self) -> Any:
        """Select declared node rows, excluding map item rows."""
        return self.exclude(node_key__endswith=MAP_BODY_SUFFIX)

    def holding(self, *holds: str) -> Any:
        """Select rows holding one of ``holds`` (any reader-facing hold when none is named), annotated ``_hold``.

        The rows' state narrows the set first (``StepRun.hold_states``), so the full
        hold rule, with its routed-failure check, evaluates only rows that can hold.
        """
        narrowed = Q(pk__in=[])
        for (status, kind), hold in self.model.hold_states.items():
            if not holds or hold in holds:
                narrowed |= Q(status=status, waiting_kind=kind)
        return self.filter(narrowed).annotate(_hold=self.model.hold_expression()).filter(_hold__isnull=False)

    def graph_rows(self) -> Any:
        """Project failure reasons and map progress without loading row payloads."""
        return self.defer("input", "output", "state").annotate(
            _failure_reason=self.model.failure_reason_expression(),
            _map_total=self.model.map_total_expression(),
            _map_settled=self.model.map_settled_expression(),
            _output_items=self.model.output_items_expression(),
        )

    def item_counts(self) -> Any:
        """Aggregate every admitted map item per run without fetching its payload."""
        return (
            self.filter(node_key__endswith=MAP_BODY_SUFFIX)
            .values("run_id", "node_key", "status")
            .annotate(count=Count("pk"), attempts=Sum("attempt"))
            .order_by("run_id", "node_key", "status")
        )

    def for_map(self, run_id: Any, node_key: Any) -> Any:
        """Select a containing map's body rows, accepting native ORM expressions."""
        key = Value(node_key) if isinstance(node_key, str) else node_key
        return self.filter(run_id=run_id, node_key=Concat(key, Value(MAP_BODY_SUFFIX)))

    def collect_map(self, expected_count: int) -> list[dict[str, Any]] | None:
        """Collect ordered terminal evidence, or None while body rows remain unsettled."""
        rows = list(self.order_by("map_index"))
        if len(rows) != expected_count or any(row.status not in StepRunStatus.terminal_values() for row in rows):
            return None
        if any(row.status not in (StepRunStatus.SUCCEEDED, StepRunStatus.FAILED) for row in rows):
            raise ValidationError("A canceled or skipped map body cannot produce a result.")
        return [
            {
                "index": row.map_index,
                "outcome": row.outcome,
                **(
                    {"error": row.failure_reason or "", **({"transient": True} if row.failed_transiently else {})}
                    if row.status == StepRunStatus.FAILED
                    else {"output": row.output}
                ),
            }
            for row in rows
        ]

    @staticmethod
    def _cleared_wait() -> dict[str, Any]:
        """Clear the companion columns shared by every non-waiting transition."""
        return {"waiting_kind": None, "wait_reason": "", "wake_at": None, "deadline_at": None, "updated_at": Now()}

    def _with_delivery_stamp(self) -> Self:
        """Keep the database's stamp text across selection and reservation.

        SQLite's Now() stores milliseconds. A round trip through a Python
        datetime can bind six fractional digits and miss the same stored value.
        """
        return self.annotate(_delivery_stamp=Cast("dispatched_at", CharField()))

    def ready_stamps(self) -> Any:
        """Project READY identifiers and stamps in deterministic order."""
        return (
            self.filter(status=StepRunStatus.READY)
            ._with_delivery_stamp()
            .order_by("pk")
            .values_list(
                "pk",
                "_delivery_stamp",
            )
        )

    def in_active_runs(self) -> Any:
        """Select step rows whose runs still accept execution work."""
        return self.exclude(run__status__in=RunStatus.terminal_values())

    def ready_for_delivery(self, *, age: timedelta | None = None) -> Any:
        """Select claimable READY rows, optionally restricted to overdue deliveries."""
        rows = self.in_active_runs().filter(status=StepRunStatus.READY)
        return rows if age is None else rows.filter(dispatched_at__lte=Now() - age)

    def overdue_deliveries(self, age: timedelta, *, limit: int) -> tuple[tuple[int, str], ...]:
        """Lock eligible runs before the oldest-first candidate limit is applied."""
        locked = (
            self.ready_for_delivery(age=age)
            .select_related("run")
            .only("pk", "run_id", "run__status")
            ._with_delivery_stamp()
            .order_by("dispatched_at", "pk")
            .lock_if_supported(of=("run",), no_key=True, skip_locked=True)
        )
        return tuple((row.pk, row._delivery_stamp) for row in locked[:limit])

    def reserve_delivery(self, step_run_id: int, stamp: str, *, age: timedelta | None = None) -> bool:
        """Reserve an initial send once, or advance an overdue stamp with its run locked."""
        rows = self.ready_for_delivery(age=age)._with_delivery_stamp().filter(pk=step_run_id, _delivery_stamp=stamp)
        values: dict[str, Any] = {"dispatches": F("dispatches") + 1}
        if age is None:
            rows = rows.filter(dispatches=0)
        else:
            values["dispatched_at"] = Now()
        locked = rows.lock_if_supported(of=("self",), no_key=True, skip_locked=True)
        with system_context(reason="workflows.delivery.reserve"):
            return (
                rows.sudo(reason="workflows.delivery.reserve")
                .filter(
                    pk__in=locked.order_by().values("pk"),
                )
                .update(**values)
                == 1
            )

    @staticmethod
    def _new_ready_stamp() -> Greatest:
        """Change the stamp even when two writes land in the same clock tick."""
        return Greatest(Now(), F("dispatched_at") + timedelta(microseconds=1))

    def return_delivery(self, step_run_id: int, *, wait: timedelta) -> None:
        """Mark a used-up copy under a bounded step lock so it can be sent again."""
        try:
            with system_context(reason="workflows.delivery.return_delivery"), atomic_with_lock_timeout(wait):
                self.sudo(reason="workflows.delivery.return_delivery").filter(
                    pk=step_run_id,
                    status=StepRunStatus.READY,
                ).update(
                    dispatched_at=self._new_ready_stamp(),
                    dispatches=0,
                )
        except OperationalError as error:
            if not is_lock_timeout(error):
                raise

    def claim(self, step_run: Any, *, limits: ExecutionLimits | None = None) -> Any:
        """Claim a ready row, append its attempt and persist input before the body."""
        if not connection.in_atomic_block:
            raise RuntimeError("claim requires the caller's locked transaction.")
        if limits is None:
            limits = get_scheduler().execution_limits()
        values = dict(attempt=F("attempt") + 1, idempotency_token=step_run.idempotency_token or uuid4())
        acknowledged_by_id = step_run.retry_acknowledged_by_id
        changed = self.filter(pk=step_run.pk, status=StepRunStatus.READY).update(**values)
        if not changed:
            return None
        step_run.refresh_from_db(fields=list(values))
        attempt = step_run.attempts.create(
            number=step_run.attempt,
            page_index=step_run.page_index,
            acknowledged_by_id=acknowledged_by_id,
        )
        deadline = limits.hard_limit
        until = attempt.started_at + deadline
        running = False
        try:
            with transaction.atomic():
                step = step_run.step
                step.validate_execution_timeout(limits)
                if step.mode == StepMode.IO:
                    deadline = step.timeout
                    until = attempt.started_at + limits.io_budget
                step_run.input = step_run.run.version.definition.input_for(
                    step_run.node_key,
                    step_run.run.input,
                    step_run.run.step_runs.all(),
                    map_index=step_run.map_index,
                )
                self.filter(pk=step_run.pk).to_running(deadline, until=until, input=step_run.input)
            running = True
        finally:
            # Failed input preparation rolls back before this durable fence,
            # allowing the caller to retain the attempt's failure.
            if not running:
                self.filter(pk=step_run.pk).to_running(deadline, until=until)
            step_run.refresh_from_db(
                fields=[
                    "status",
                    "deadline_at",
                    "waiting_kind",
                    "wake_at",
                    "wait_reason",
                    "dispatches",
                    "retry_acknowledged_by_id",
                ]
            )
        return attempt

    def to_running(self, timeout: timedelta, *, until: datetime, input: Any = NOT_PROVIDED) -> int:
        """Persist the running fence and, when prepared, its input in one write."""
        values = self._cleared_wait() | {
            "deadline_at": Least(Now() + timeout, until),
            "status": StepRunStatus.RUNNING,
            "dispatches": 0,
            "retry_acknowledged_by_id": None,
        }
        if input is not NOT_PROVIDED:
            values["input"] = input
        return self.filter(status=StepRunStatus.READY).update(**values)

    def extend_deadline(self, timeout: timedelta, *, until: datetime) -> int:
        """Extend a fenced claim from database time within the worker's IO budget."""
        return self.update(deadline_at=Least(Now() + timeout, until), updated_at=Now())

    def fenced(self, step_run: Any) -> Any:
        """Select this still-live claim; every live attempt write uses this predicate."""
        return self.filter(
            pk=step_run.pk,
            status=StepRunStatus.RUNNING,
            attempt=step_run.attempt,
            deadline_at__gt=Now(),
        )

    def settle(self, step_run: Any, attempt: Any) -> None:
        """Record a settlement only while its numbered claim is live."""
        self.fenced(step_run)._record_settlement(step_run, attempt)

    def expire(self, step_run: Any, attempt: Any) -> None:
        """Recover an expired claim under the tick's run and step locks."""
        self.expired().filter(pk=step_run.pk, attempt=step_run.attempt)._record_settlement(
            step_run,
            attempt,
        )

    @staticmethod
    def _clear_watches(step_ids: Collection[int]) -> None:
        """Leave watches available to concurrent writers until all locked runs release their resources."""
        if (locks := _held_runs.get()) is not None:
            locks.settled_steps.update(step_ids)
        else:
            apps.get_model("workflows", "StepWatch").objects.filter(step_run_id__in=step_ids).delete()

    def _record_settlement(self, step_run: Any, attempt: Any) -> None:
        """Persist one eligible claim and close its attempt through shared policy."""
        with mute_changes():
            changed = attempt.settlement.transition(self, step_run, attempt)
        if changed != 1:
            raise Superseded
        if not attempt.settlement.keeps_watches:
            self._clear_watches((step_run.pk,))
        if (
            step_run.attempts.filter(number=step_run.attempt).close(
                attempt.result,
                attempt.diagnostic_error or attempt.error,
                attempt.stacktrace,
                notes=list(attempt.notes),
            )
            != 1
        ):
            raise Superseded
        current = self.model._base_manager.defer("input", "output", "state").get(pk=step_run.pk)
        send_bulk_update(
            sender=self.model,
            instances=(current,),
            update_fields=frozenset(("status", "decision_id")),
        )

    def to_succeeded(self, *, output: Any, outcome: str) -> int:
        """Complete selected claims with their validated result and clear their wait."""
        return self.update(
            **self._cleared_wait(),
            status=StepRunStatus.SUCCEEDED,
            output=output,
            outcome=outcome,
            retries=0,
        )

    def fail_attempt(self, step_run: Any, attempt: Any, *, error: str) -> int:
        """Retry or fail this selected claim under its persisted effect and retry policy."""
        retries = step_run.retries + 1
        if attempt.retryable and step_run.requires_duplicate_acknowledgement:
            reason = "possible duplicate effect"
            if attempt.retry_reason:
                reason = f"{reason}: {attempt.retry_reason}"
            return self.to_waiting(kind=WaitingKind.ERROR, reason=reason, retries=retries)
        if attempt.retryable and retries < step_run.step.retry.max_attempts:
            return self.to_waiting(
                until=Now() + step_run.step.retry.delay_for(retries),
                state=step_run.state,
                retries=retries,
            )
        error_field = apps.get_model("workflows", "StepAttempt")._meta.get_field("error")
        # A failure the step may retry that ran out of attempts says so: running it again later may succeed.
        transient = {"transient": True} if attempt.retryable else {}
        return self.update(
            **self._cleared_wait(),
            status=StepRunStatus.FAILED,
            outcome=ERROR_OUTCOME,
            output={"error": error_field.get_prep_value(error), **transient},
            retries=retries,
        )

    def interrupt_attempt(self, step_run: Any) -> int:
        """Carry consent only across attempts that never started an effect."""
        began, acknowledged = (
            step_run.attempts.filter(number=step_run.attempt)
            .values_list(
                "effect_started_at",
                "acknowledged_by_id",
            )
            .get()
        )
        if began is None:
            return self.to_ready(acknowledged_by_id=acknowledged)
        if step_run.run.policy_version.definition.effect_idempotent(step_run.node_key):
            return self.to_ready()
        return self.to_waiting(
            kind=WaitingKind.ERROR,
            reason="Interrupted after a possible external effect; confirm before running it again.",
        )

    def to_waiting(
        self,
        *,
        until: Any = None,
        state: Any = None,
        retries: int | None = None,
        kind: WaitingKind = cast(WaitingKind, WaitingKind.TIME),
        reason: str = "",
        decision_id: Any = None,
    ) -> int:
        """Park running rows, preserving retries unless a failure consumed one."""
        if kind == WaitingKind.ERROR and not reason:
            raise ValueError("An operator wait requires its reason.")
        return self.filter(status__in=(StepRunStatus.RUNNING, StepRunStatus.READY))._write_transition(
            **(
                self._cleared_wait()
                | {
                    "waiting_kind": kind,
                    "wake_at": until,
                    "wait_reason": reason if kind == WaitingKind.ERROR else "",
                }
            ),
            status=StepRunStatus.WAITING,
            state=F("state") if state is None else state,
            outcome="",
            retries=F("retries") if retries is None else retries,
            decision_id=F("decision_id") if decision_id is None else decision_id,
        )

    def to_ready(
        self,
        *,
        state: Any = None,
        reset_retries: bool = False,
        acknowledged_by_id: Any = None,
        next_page: bool = False,
    ) -> int:
        """Wake waiting rows and clear wait/deadline state; delivery is commit-owned."""
        return self.filter(
            status__in=(StepRunStatus.WAITING, StepRunStatus.FAILED, StepRunStatus.RUNNING),
        )._write_transition(
            **self._cleared_wait(),
            status=StepRunStatus.READY,
            dispatched_at=self._new_ready_stamp(),
            state=F("state") if state is None else state,
            retries=0 if reset_retries else F("retries"),
            outcome="",
            output={},
            retry_acknowledged_by_id=acknowledged_by_id,
            dispatches=0,
            page_index=F("page_index") + 1 if next_page else F("page_index"),
        )

    def cancel_open(self) -> int:
        """Cancel open steps while leaving their questions and answers intact."""
        opened = self.exclude(status__in=StepRunStatus.terminal_values())
        step_ids = list(opened.order_by("pk").lock_if_supported(no_key=True).values_list("pk", flat=True))
        attempts = apps.get_model("workflows", "StepAttempt")
        attempts.objects.filter(step_run__in=opened).close(AttemptResult.SUPERSEDED)
        self._clear_watches(step_ids)
        return opened._write_transition(
            **self._cleared_wait(),
            status=StepRunStatus.CANCELED,
        )

    def due(self) -> Any:
        """Return time or record waits whose optional database deadline has arrived."""
        return self.filter(
            status=StepRunStatus.WAITING, waiting_kind__in=(WaitingKind.TIME, WaitingKind.RECORD), wake_at__lte=Now()
        )

    def changed_records(self, *, content_type_id: int | None = None, object_id: Any = None) -> Any:
        """Select each live waiter once, even when several watched records changed."""
        watches = apps.get_model("workflows", "StepWatch")
        pending = watches.system_queryset().filter(step_run_id=OuterRef("pk"), pending=True)
        if content_type_id is not None:
            pending = pending.filter(content_type_id=content_type_id, object_id=object_id)
        return self.filter(Exists(pending), status=StepRunStatus.WAITING, waiting_kind=WaitingKind.RECORD)

    def answered_decisions(self, *, decision_id: int | None = None) -> Any:
        """Wake an answered step without joining its question into the row lock."""
        answered = (
            apps.get_model("decisions", "Decision")
            .system_queryset()
            .filter(
                pk=OuterRef("decision_id"),
            )
            .exclude(verdict__isnull=True)
        )
        waiting = self.filter(
            Exists(answered),
            status=StepRunStatus.WAITING,
            waiting_kind=WaitingKind.DECISION,
            decision_id__isnull=False,
        )
        if decision_id is not None:
            waiting = waiting.filter(decision_id=decision_id)
        return waiting

    def open_decisions(self, *, decision_id: Any) -> Any:
        """Select the steps still waiting on the open question ``decision_id``, which asking it again wakes."""
        still_open = (
            cast(Any, apps.get_model("decisions", "Decision"))
            .system_queryset()
            .open()
            .filter(
                pk=OuterRef("decision_id"),
            )
        )
        return self.filter(
            Exists(still_open),
            status=StepRunStatus.WAITING,
            waiting_kind=WaitingKind.DECISION,
            decision_id=decision_id,
        )

    def terminal_runs(self) -> Any:
        """Select run waiters whose protected target has reached a terminal state."""
        return self.filter(
            status=StepRunStatus.WAITING,
            waiting_kind=WaitingKind.RUN,
            awaited_run__status__in=RunStatus.terminal_values(),
        )

    def expired(self) -> Any:
        """Return committed claims whose database deadline has expired."""
        return self.filter(status=StepRunStatus.RUNNING, deadline_at__lt=Now())


class StepAttemptQuerySet[T: StepAttempt](AngeeQuerySet[T]):
    """Own the one-way closure of an execution attempt."""

    def mark_effect_started(self) -> int:
        """Retain when a live attempt first reaches a possible external effect."""
        return self.filter(effect_started_at__isnull=True).update(effect_started_at=Now(), updated_at=Now())

    def retract_effect(self) -> int:
        """Withdraw the effect marker of an attempt whose external call provably sent nothing."""
        return self.filter(effect_started_at__isnull=False).update(effect_started_at=None, updated_at=Now())

    def close(self, result: str, error: str = "", stacktrace: str = "", *, notes: Sequence[dict[str, Any]] = ()) -> int:
        """Close unfinished attempts once, sanitizing their diagnostic columns and bounding their notes."""
        return self.filter(finished_at__isnull=True).update(
            finished_at=Now(),
            result=result,
            error=error,
            stacktrace=stacktrace,
            notes=self.model.keep_notes(list(notes)),
            updated_at=Now(),
        )


_StepRunManagerBase = AngeeManager.from_queryset(StepRunQuerySet)


class StepRunManager[T: StepRun](_StepRunManagerBase[T]):
    """Own step row updates and operator retry under the run lock."""

    @cached_property
    def run_model(self) -> Any:
        """Resolve the related model for entrypoints that start from bare row ids."""
        return self.model._meta.get_field("run").related_model

    def record_await(self, step_run: Any, run_id: int) -> None:
        """Retain observed-run evidence inside an already-held DATABASE claim."""
        with system_context(reason="workflows.record_await"):
            if self.fenced(step_run).update(awaited_run_id=run_id) != 1:
                raise Superseded

    def retry_step(
        self,
        step_run: Any,
        *,
        actor: Any = None,
        accept_duplicate: bool = False,
        expected_attempt: int | None = None,
    ) -> Any:
        """Retry a failed or operator-waiting node, binding any consent to the reviewed attempt."""
        with self.run_model.objects.lock_run(step_run.run_id) as run:
            if run is None:
                raise ValidationError("The workflow run no longer exists.")
            actor = run.require_access("write", actor)
            if accept_duplicate:
                if actor is None:
                    raise PermissionDenied("A duplicate-effect acknowledgement requires an actor.")
                if expected_attempt is None:
                    raise ValidationError("expected_attempt is required when accept_duplicate is true.")
            # The authorized run keeps the requester's pin, which its related manager
            # keeps inside system_context; the step rows are read and written elevated,
            # as reopening advances them.
            with system_context(reason="workflows.retry_step"):
                steps = run.step_runs.system_context(reason="workflows.retry_step")
                current = steps.filter(pk=step_run.pk).lock_if_supported(no_key=True).get()
                current.run = run
                if accept_duplicate and expected_attempt != current.attempt:
                    raise ValidationError("The step changed since you reviewed it; review it again.")
                if blocker := current.retry_blocker:
                    raise ValidationError(blocker)
                if current.requires_duplicate_acknowledgement and not accept_duplicate:
                    raise ValidationError("Retry requires accepting a possible duplicate effect.")
                steps.filter(pk=current.pk).to_ready(
                    acknowledged_by_id=actor_user_id(to_subject_ref(actor)) if accept_duplicate else None,
                )
                run.reopen()
                executor.advance(run)
                current.refresh_from_db()
                return current.with_actor(actor)
