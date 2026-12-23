"""Angee provenance entities and statement-principal declarations."""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import nullcontext
from graphlib import CycleError, TopologicalSorter
from itertools import groupby
from typing import Any, ClassVar, cast

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models, router, transaction
from django.utils import timezone
from django_compose.models import Composable
from rebac import (
    RebacMixin,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    app_settings,
    backend,
    current_actor,
    is_anonymous_actor,
    system_context,
    to_object_ref,
)
from rebac.actors import current_sudo_reason, is_sudo
from rebac.errors import PermissionDenied
from rebac.resources import model_resource_type
from rebac.schema.walker import subject_allowed_by_relation

from angee.base.fields.state import StateField
from angee.base.grants import write_grants
from angee.base.managers import AngeeUnscopedManager
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import SqidMixin
from angee.base.models.merge_references import MergePolicy
from angee.base.models.refs import RecordRefMixin
from angee.base.permissions import actor_user_id, instance_actor
from angee.base.serialization import canonical_json, canonical_json_sha256, json_safe
from angee.base.signals import send_bulk_update
from angee.provenance.context import changeset, current_changeset
from angee.provenance.contrib.angee.exceptions import ChangesetRequired
from angee.provenance.contrib.angee.history import ModelHistory
from angee.provenance.managers import ChangesetManager
from angee.provenance.querysets import model_history
from angee.provenance.statements import (
    SourceKind,
    StatementSourceMixin,
)

# A dotted machine identifier, the shape of a ``system_context`` reason code.
MACHINE_REASON = re.compile(r"[a-z0-9_]+(?:\.[a-z0-9_]+)+")


class StatementPrincipal(StatementSourceMixin, AngeeDataModel):
    """Persisted statement-source principal keyed by its declared identity."""

    key = models.CharField(max_length=255, unique=True)
    statement_source_kind: ClassVar[SourceKind]

    @property
    def source_kind(self) -> SourceKind:
        return self.statement_source_kind

    class Meta:
        abstract = True


class Rule(StatementPrincipal, concrete=True):
    """Persisted principal for one registered rule or matcher, keyed by its name."""

    sqid_prefix = "rul_"
    statement_source_kind = cast(SourceKind, SourceKind.RULE)

    class Meta(StatementPrincipal.Meta):
        abstract = True
        rebac_resource_type = "provenance/rule"
        rebac_display_fields = ('id',)


class Seed(StatementPrincipal, concrete=True):
    """Persisted principal for one seed load, keyed by that load's identity."""

    sqid_prefix = "sed_"
    statement_source_kind = cast(SourceKind, SourceKind.SEED)

    class Meta(StatementPrincipal.Meta):
        abstract = True
        rebac_resource_type = "provenance/seed"
        rebac_display_fields = ('id',)


class Extractor(StatementPrincipal, concrete=True):
    """Persisted principal for one automated reader, keyed by the identity of what it reads for.

    A model or a parser that files or fills records states what it read as an
    extraction: unverified until a person or a rule states it, and ranked by
    each aspect's precedence for that kind, apart from deterministic rules. One
    key is one stable principal, so a rerun withdraws only its own earlier
    statements (``withdraw_unsupported``). A caller obtains it inside its named
    system work with ``Extractor.objects.get_or_create(key=...)``; an addon may
    also declare fixed ones in its install resources, as it does rules.

    The row also keeps the reader's run state, so an incremental reader resumes
    where its last pass left off: :attr:`watermark` and :attr:`basis_hash`. A
    pass writes both in the same transaction as the statements it states, under
    the row's lock, so a pass that rolls back leaves them as they were.
    ``updated_at`` is the row's own save time and never progress.
    """

    sqid_prefix = "xtr_"
    statement_source_kind = cast(SourceKind, SourceKind.EXTRACTION)

    watermark = models.DateTimeField(null=True, blank=True)
    """The instant the reader has read up to: every change at or before it was read; ``None`` before any pass.

    The next pass reads what changed after it. A pass that stopped early sets it
    just before the first change it left unread; one under a new basis may set it
    back to re-read what the old basis covered.
    """

    basis_hash = models.CharField(max_length=64, blank=True)
    """The digest of what the pass that set :attr:`watermark` ran under, such as its prompt or the list it chose from.

    A reader compares it with the digest of what it would run under now: when
    they differ, the watermark was read under another basis. It is the run-level
    counterpart of a statement's own ``basis_hash``, the basis that statement was
    stated on. Empty before any pass.
    """

    class Meta(StatementPrincipal.Meta):
        abstract = True
        rebac_resource_type = "provenance/extractor"
        rebac_display_fields = ('id',)


class Changeset(Composable, RecordRefMixin, SqidMixin, RebacMixin, concrete=True):
    """One logical write's attribution and touched-model index; never historized.

    ``actor_ref`` stores the native SubjectRef wire representation in the historical
    ``actor`` database column. Its relationship
    tuple is a permission projection, inserted atomically through REBAC's trusted
    proposed-relationships contract. History user stamps derive from the column.
    """

    required_context_error: ClassVar[type[Exception]] = ChangesetRequired

    sqid_prefix = "cst_"
    merge_policy: ClassVar[MergePolicy] = MergePolicy.KEEP
    # What a keyed write created is history, like ``origin``: a merge leaves it naming the merged record.
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = {"created_row": MergePolicy.KEEP}
    objects = ChangesetManager()
    _angee_base = AngeeUnscopedManager()

    class Action(models.TextChoices):
        CREATE = "C", "Create"
        UPDATE = "U", "Update"
        DELETE = "D", "Delete"

    class Activity(models.TextChoices):
        MANUAL = "manual", "Manual"
        PULL = "pull", "Pull"
        PUSH = "push", "Push"
        IMPORT = "import", "Import"
        MERGE = "merge", "Merge"
        REVERT = "revert", "Revert"
        SEED = "seed", "Seed"
        SYSTEM = "system", "System"
        RUN = "run", "Run"

    class State(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    class Outcome(models.TextChoices):
        SUCCESS = "success", "Success"
        FAILURE = "failure", "Failure"

    actor_ref = models.TextField(db_column="actor", blank=True, editable=False)
    action = StateField(choices_enum=Action, default=Action.UPDATE)
    activity = StateField(choices_enum=Activity, default=Activity.MANUAL)
    change_reason = models.TextField(blank=True)
    correlation_id = models.CharField(max_length=255, blank=True, db_index=True)
    scope = models.CharField(max_length=255, blank=True, editable=False)
    key = models.CharField(max_length=128, blank=True, editable=False)
    fingerprint = models.CharField(max_length=64, blank=True, editable=False)
    origin_content_type = models.ForeignKey(
        ContentType, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    origin_object_id = models.CharField(max_length=1024, null=True, blank=True)
    origin = GenericForeignKey("origin_content_type", "origin_object_id")
    created_content_type = models.ForeignKey(
        ContentType, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    created_object_id = models.CharField(max_length=1024, null=True, blank=True)
    created_row = GenericForeignKey("created_content_type", "created_object_id")
    occurred_at = models.DateTimeField(default=timezone.now)
    recorded_at = models.DateTimeField(default=timezone.now, editable=False)
    state = StateField(choices_enum=State, default=State.OPEN)
    outcome = StateField(choices_enum=Outcome, null=True, blank=True)
    hash = models.CharField(max_length=64, blank=True, editable=False)
    counts = models.JSONField(default=dict, blank=True, editable=False)
    touched = models.JSONField(default=list, blank=True, editable=False)

    class Meta:
        abstract = True
        base_manager_name = "_angee_base"
        swappable = "ANGEE_CHANGESET_MODEL"
        rebac_resource_type = "provenance/changeset"
        rebac_display_fields = ('id',)
        ordering = ("-recorded_at", "-pk")
        indexes = (
            models.Index(fields=("-recorded_at", "-id")),
            models.Index(fields=("origin_content_type", "origin_object_id")),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("scope", "key"),
                condition=~models.Q(scope="") & ~models.Q(key=""),
                name="%(app_label)s_%(class)s_claim",
            ),
        )

    @classmethod
    def ambient_attribution(cls) -> tuple[str, str]:
        """Project REBAC's ambient facts without changing its actor or authority."""

        actor = current_actor()
        return str(actor) if actor is not None else "", current_sudo_reason() or ""

    @classmethod
    def context_required(cls) -> bool:
        """Retain REBAC's configured strict posture for captured Angee writes."""

        return bool(app_settings.REBAC_STRICT_MODE)

    def history_user(self) -> models.Model | None:
        """Construct the native history user stamp from persisted attribution."""

        actor = SubjectRef.parse(self.actor_ref) if self.actor_ref else None
        user_id = actor_user_id(actor)
        return get_user_model()(pk=user_id) if user_id is not None else None

    def offset_in(self, queryset: models.QuerySet[Any]) -> int:
        """Position in a scoped changeset sequence, using this owner's newest-first order."""

        return queryset.filter(
            models.Q(recorded_at__gt=self.recorded_at) | models.Q(recorded_at=self.recorded_at, pk__gt=self.pk)
        ).count()

    @property
    def reason_display(self) -> str:
        """The reason as user text: a human sentence passes through, a machine reason is silent.

        Automated changes record the ``system_context(reason=...)`` code (``integrate.stream.advance``)
        as their reason; the action and activity already say what happened, so the code never
        reaches a user. Every presentation (API, timeline) reads this, not ``change_reason``.
        """

        reason = self.change_reason.strip()
        return "" if MACHINE_REASON.fullmatch(reason) else reason

    @classmethod
    def record_ref_field(cls) -> GenericForeignKey:
        """Keep the authored origin as this edge's canonical record reference."""

        return cast(GenericForeignKey, cls._meta.get_field("origin"))

    def record_created(self, row: models.Model) -> None:
        """Attach the claimed create result inside the claim's transaction."""

        if not self.scope or not self.key:
            raise RuntimeError("Only a claimed changeset can record a created row.")
        self.created_row = row
        type(self)._base_manager.filter(pk=self.pk).update(
            created_content_type_id=self.created_content_type_id,
            created_object_id=self.created_object_id,
        )

    def proposed_relationships(self, *, using: str | None = None) -> Mapping[str, tuple[SubjectRef, ...]]:
        """Promise the actor tuple that this owner persists immediately after insert.

        The subject is parsed from the stored actor reference, so no read uses ``using``.
        """

        del using
        if not self.actor_ref:
            return {}
        actor = SubjectRef.parse(self.actor_ref)
        if is_anonymous_actor(actor):
            return {}
        definition = backend().schema().get_definition(model_resource_type(type(self)) or "")
        if definition is None:
            return {}
        return {
            relation.name: (actor,)
            for relation in sorted(definition.relations, key=lambda relation: relation.name)
            if relation.backing is None and subject_allowed_by_relation(relation, actor, caveat_name="")
        }

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Persist attribution and its native actor fact in the insert transaction.

        Recording the ambient boundary is system bookkeeping, like closure;
        direct Changeset writes retain their normal actor admission. The actor
        column is already captured before this local storage boundary opens.
        """

        inserting = self._state.adding
        alias = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        recording = inserting and current_changeset() is self
        with (
            transaction.atomic(using=alias),
            system_context(reason="changeset.record") if recording else nullcontext(),
        ):
            super().save(*args, **kwargs)
            if inserting:
                write_grants(
                    origin="provenance.changeset.actor",
                    grants=[
                        RelationshipTuple(
                            resource=to_object_ref(self),
                            relation=relation,
                            subject=subject,
                        )
                        for relation, subjects in self.proposed_relationships().items()
                        for subject in subjects
                    ],
                )

    def close(self, outcome: str) -> None:
        """Close persisted attribution as model bookkeeping, outside actor gates.

        Closing writes one row and never re-reads the boundary's history: the
        document digest belongs to export (:meth:`document`). The published
        change lets observers queue independent projections after commit.
        """

        self.state = self.State(self.State.CLOSED)
        self.outcome = self.Outcome(outcome)
        self.touched = sorted(set(self.touched))
        type(self)._base_manager.filter(pk=self.pk).update(
            state=self.state,
            outcome=self.outcome,
            touched=self.touched,
            counts=self.counts,
        )
        send_bulk_update(
            sender=type(self),
            instances=(self,),
            update_fields=("state", "outcome", "touched", "counts"),
        )

    def history_rows(self) -> Any:
        """Yield touched owners and their native versions in deterministic order."""

        for label in sorted(set(self.touched)):
            model = apps.get_model(label)
            if model_history(model) is None:
                raise ValidationError(f"{label}: the history owner is unavailable.")
            yield model, model.history.filter(changeset_id=self.pk).order_by("history_id")

    def _document_chunks(self) -> Any:
        fields = {
            field.name: field.value_from_object(self) for field in self._meta.concrete_fields if field.name != "hash"
        }
        yield '{"changeset":' + canonical_json(json_safe(fields)) + ',"history":{'
        separator = ""
        for model, history in self.history_rows():
            yield separator + canonical_json(model._meta.label_lower) + ":["
            row_separator = ""
            for row in history.iterator():
                values = {field.name: field.value_from_object(row) for field in row._meta.concrete_fields}
                yield row_separator + canonical_json(json_safe(values))
                row_separator = ","
            yield "]"
            separator = ","
        yield "}}"

    def document(self) -> str:
        """Canonical cold-store document of a closed changeset, excluding its own digest.

        Export owns the digest: the first export records ``hash`` through the one
        hash owner, and later exports reproduce it. This lossless seam requires a
        trusted system boundary. User-facing export must authorize and redact
        through each touched subject, like history. No sink, router, pruning or
        external write is performed here.
        """

        if not is_sudo():
            raise PermissionDenied("Lossless history export requires a system boundary.")
        if self.state != self.State.CLOSED:
            raise ValidationError("Only a closed changeset has a document.")
        text = "".join(self._document_chunks())
        digest = canonical_json_sha256(chunks=(text,))
        if self.hash != digest:
            self.hash = digest
            type(self)._base_manager.filter(pk=self.pk).update(hash=digest)
        return text

    def merges_unreplayable_records(self) -> bool:
        """Whether this is a merge of records whose model keeps no history, so no replay restores them.

        Such a merge (an account merge) moves rows that do keep history, but its
        retired records would stay retired: :meth:`revert` refuses it.
        """

        if self.activity != self.Activity.MERGE or self.origin_content_type_id is None:
            return False
        merged = ContentType.objects.get_for_id(self.origin_content_type_id).model_class()
        return merged is not None and model_history(merged) is None

    def revert(self) -> Any:
        """Undo the first-to-last boundary atomically as a new changeset.

        Authorization is per row: the actor needs every touched row's
        ``history_revert_permission``, so one row it may not write (another
        user's row a merge moved) refuses the whole revert.
        Native version IDs settle equal timestamps. Statements retain their
        identities, including merge collisions. Canonical aspect fields rederive
        after restoration. HTTP effects remain remote; ordinary local-change
        detection queues the corrected projection on the next sync.
        """

        actor = instance_actor(self) or current_actor()
        if self.state != self.State.CLOSED or self.outcome != self.Outcome.SUCCESS:
            raise ValidationError("Only a successfully closed changeset can be reverted.")
        if self.merges_unreplayable_records():
            raise ValidationError("This merge cannot be reverted: the merged records keep no history.")
        with (
            actor_context(actor) if actor is not None else nullcontext(),
            transaction.atomic(),
            changeset(fresh=True, activity="revert", origin=self),
        ):
            histories = []
            subjects: dict[tuple[type[models.Model], Any], Any] = {}
            for model, _ in self.history_rows():
                history = model_history(model)
                if not isinstance(history, ModelHistory):
                    raise ValidationError(f"{model._meta.label}: no record history policy owner.")
                histories.append((model, history))
                for version in model.history.filter(changeset_id=self.pk).order_by("history_id").iterator():
                    subject = version.history_object
                    subjects.setdefault((type(subject), subject.pk), subject)
            for subject in sorted(subjects.values(), key=lambda row: (row._meta.label_lower, str(row.pk))):
                try:
                    subject.lock_subject()
                except ObjectDoesNotExist:
                    # A deleted row has no operational lock to acquire; its retained
                    # snapshot remains the restoration input below.
                    pass
            states = []
            for model, history in histories:
                for first, last, previous in history.changeset_states(model, self):
                    history.authorize_revert(first, last, previous, actor)
                    states.append((history, first, last, previous))
            affected = {}
            with system_context(reason="changeset.revert"):
                for history, first, last, previous in states:
                    history.stage_revert(first, last, previous)
                for history, first, last, previous in self._revert_states(states):
                    for subject in history.revert_row(first, last, previous):
                        affected[(type(subject), subject.pk)] = subject
                for subject in affected.values():
                    if type(subject)._base_manager.filter(pk=subject.pk).exists():
                        for manager in subject.statement_managers():
                            manager.resolve()
                result = current_changeset(required=True, record=True)
        return result

    @staticmethod
    def _revert_states(states: list[Any]) -> Any:
        """Keep replay phases and order each phase by native FK dependencies.

        MTI and ordinary document lines use the same graph. Restorations precede
        their dependents; removing creations reverses that order. A cyclic
        restoration refuses atomically instead of depending on table names.
        """

        ordered = sorted(states, key=lambda state: state[0].revert_order(*state[1:]))
        for phase, entries in groupby(ordered, key=lambda state: state[0].revert_order(*state[1:])[0]):
            batch = list(entries)
            snapshots = [(state[3] or state[2]).instance for state in batch]
            identities = {
                (type(row), field.name, getattr(row, field.attname)): index
                for index, row in enumerate(snapshots)
                for field in row._meta.concrete_fields
                if field.unique
            }
            graph: dict[int, set[int]] = {index: set() for index in range(len(batch))}
            for index, row in enumerate(snapshots):
                for field in row._meta.concrete_fields:
                    if not field.is_relation or not field.many_to_one and not field.one_to_one:
                        continue
                    target = identities.get((field.related_model, field.target_field.name, getattr(row, field.attname)))
                    if target is not None and target != index:
                        if phase == 2:
                            graph[target].add(index)
                        elif batch[target][2].history_type == "-" or issubclass(type(row), field.related_model):
                            # A row saves against the restored state of a row of its own
                            # model it names (a hierarchy parent, a merge redirect).
                            # Other existing rows already satisfy each other's FKs.
                            graph[index].add(target)
            ordering = TopologicalSorter(graph)
            try:
                ordering.prepare()
            except CycleError as error:
                raise ValidationError("The changeset contains cyclic restoration dependencies.") from error
            while ordering.is_active():
                for index in sorted(ordering.get_ready()):
                    yield batch[index]
                    ordering.done(index)


# Phase 1 establishes the installed app set before native model imports. Export
# this declared donor only when its target app participates in this composition.
if apps.is_installed("angee.iam"):
    from angee.provenance.contrib.iam.models import UserSource as UserSource
