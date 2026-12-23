"""Source adapters and durable, actor-scoped workflow admission."""

from __future__ import annotations

import logging
from collections.abc import Collection, Hashable, Sequence
from contextvars import Context
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from inspect import getattr_static
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Model, Q
from django.db.models.functions import Now
from django.db.models.signals import post_save
from django.utils import timezone
from django.utils.text import capfirst
from rebac import (
    ObjectRef,
    RelationshipTuple,
    WildcardSubject,
    actor_context,
    evaluator_scope,
    generic_target,
    resolve_subjects,
    system_context,
    to_object_ref,
    to_subject_ref,
    user_subject_type,
)
from rebac.actors import is_sudo
from rebac.backends import backend
from rebac.resources import model_for_resource_type
from rebac.roles import is_role_type
from rebac.schema import FieldBinding

from angee.base.exceptions import exception_text
from angee.base.fields.implementation import ImplClassField
from angee.base.fields.text import ModelLabelField
from angee.base.grants import reconcile_grants
from angee.base.implementations import ImplBase, resolve_all_impl_classes
from angee.base.managers import AngeeManager
from angee.base.models.base import record_display_label
from angee.base.models.identity import public_id_of
from angee.base.permissions import effective_rebac_definition, ensure_evaluator_scope
from angee.base.querysets import AngeeQuerySet, by_key, row_lock_paths
from angee.base.signals import connect_for_models
from angee.iam.identity import group_subject_type, user_display_label, user_label
from angee.provenance.contrib.angee.exceptions import CreationKeyConflict
from angee.workflows.transactions import RECOVERY_LOCK_TIMEOUT, is_lock_timeout, isolate_failure, recovery_expired

if TYPE_CHECKING:
    from angee.workflows.models import Trigger, TriggerEvent

logger = logging.getLogger(__name__)
TRIGGER_DRAIN_LIMIT = 100
"""One drain examines at most 100 ledger candidates, each in its own transaction."""
SCHEDULE_BATCH_LIMIT = 10
"""Maximum number of due schedules examined in one tick."""
SCHEDULE_PAGE_LIMIT = 100
"""Maximum occurrences per selected schedule. A longer catch-up continues on its next turn."""
OCCURRENCE_PRUNE_LIMIT = 1000
"""One prune deletes at most 1,000 occurrence rows."""


class PublisherAuthorityDenied(PermissionDenied):
    """A version's publisher can no longer delegate the principal's grants."""


@dataclass(frozen=True)
class TriggerEnablePreview:
    """Grant and run-reader facts shown before an authorized enablement."""

    grants: tuple[str, ...]
    run_readers: tuple[str, ...]


@dataclass(frozen=True)
class DelegationTarget:
    """A grant a workflow principal receives, and the REBAC permission that authorizes delegating it.

    A trigger source's scope and a step's ``grant_targets`` both declare them.
    """

    resource: ObjectRef
    relation: str
    grant_permission: str = field(default="", compare=False)
    grant_resource: ObjectRef | None = field(default=None, compare=False)

    def target_kind(self) -> str:
        """Use the model's reader noun, falling back to the declared resource kind."""
        model = model_for_resource_type(self.resource.resource_type)
        if model is not None:
            return str(model._meta.verbose_name)
        return self.resource.resource_type.replace("/", " ").replace("_", " ")

    def relation_label(self) -> str:
        """Use the relation owner's display name for this grant."""

        model = model_for_resource_type(self.resource.resource_type)
        if model is not None:
            definition = effective_rebac_definition(model)
            relation = (
                next((item for item in definition.relations if item.name == self.relation), None)
                if definition else None
            )
            if (
                relation is not None
                and isinstance(relation.backing, FieldBinding)
                and "__" not in relation.backing.path
            ):
                try:
                    field = model._meta.get_field(relation.backing.path)
                except FieldDoesNotExist:
                    pass
                else:
                    return capfirst(str(field.verbose_name))
        return capfirst(self.relation.replace("_", " "))

    def readable_target_label(self, actor: Any) -> str | None:
        """Return the record label only when the actor can read that row."""

        model = model_for_resource_type(self.resource.resource_type)
        if model is not None and model._meta.managed:
            visible = model.objects.with_actor(actor)
            target = visible.filter(pk=self.resource.resource_id).first()
            if target is not None:
                return record_display_label(target)
        return None

    def target_label(self, *, actor: Any | None = None) -> str:
        """Describe an accessible target without exposing a raw authorization ID."""

        if actor is not None and (label := self.readable_target_label(actor)) is not None:
            return label
        kind = self.target_kind()
        if is_role_type(self.resource.resource_type):
            return f"{str(self.resource.resource_id).replace('_', ' ')} ({kind})"
        return kind

    def permits(self, actor: Any) -> bool:
        """Check the source-declared delegation permission at its owning resource."""
        return bool(self.grant_permission and backend().has_access(
            subject=to_subject_ref(actor), action=self.grant_permission,
            resource=self.grant_resource or self.resource,
        ))

    def require_grant_access(self, actor: Any) -> None:
        """Use the target owner's REBAC permission before minting a tuple."""
        if not self.grant_permission:
            raise ImproperlyConfigured(f"No grant permission was declared for {self.resource}#{self.relation}.")
        if not self.permits(actor):
            raise PermissionDenied(f"The acting user cannot grant {self.relation} on {self.resource}.")

    def require_publisher_access(self, publisher: Any, version: Any) -> None:
        """Refuse a published graph when its author cannot delegate this grant now."""
        if self.permits(publisher):
            return
        detail = ("grant provenance is missing; enable the trigger again"
                  if not self.grant_permission else "the publisher cannot delegate it")
        raise PublisherAuthorityDenied(
            f"{version} published by {user_display_label(publisher.pk)} cannot run as the workflow principal: "
            f"{self.relation} on {self.target_label(actor=publisher)} is unavailable because {detail}."
        )

    def stored(self) -> dict[str, str]:
        """Retain grant provenance when a source implementation later disappears."""
        return {
            "resource_type": self.resource.resource_type,
            "resource_id": str(self.resource.resource_id),
            "relation": self.relation,
            "grant_permission": self.grant_permission,
            "grant_resource_type": (self.grant_resource or self.resource).resource_type,
            "grant_resource_id": str((self.grant_resource or self.resource).resource_id),
        }

    @classmethod
    def from_stored(cls, value: dict[str, str]) -> DelegationTarget:
        """Restore the exact tuple target that an enabled trigger contributed."""
        return cls(
            ObjectRef(value["resource_type"], value["resource_id"]), value["relation"],
            value.get("grant_permission", ""),
            ObjectRef(value["grant_resource_type"], value["grant_resource_id"])
            if "grant_resource_type" in value and "grant_resource_id" in value else None,
        )


TriggerGrantTarget = DelegationTarget
"""The previous name of :class:`DelegationTarget`, kept for code that imports it."""


class RecordChangedOptIn:
    """A model explicitly declares native record capture and its grant scope."""

    @classmethod
    def record_changed_grant_targets(cls, trigger: Any) -> tuple[DelegationTarget, ...]:
        """Return the bounded source scope; concrete models must implement it."""
        raise NotImplementedError(f"{cls.__name__} must declare record_changed_grant_targets().")


class TriggerSource(ImplBase):
    """An event's model and scope, or a schedule's occurrences; domain policy belongs to Trigger extensions.

    Signal adapters and explicit bulk writers call ``dispatch(model, record)``
    inside their write transaction to feed admission and watches together.
    A registered subclass of a registered source refines it under another key
    and shares its native event: the base alone connects and dispatches.
    A ``scheduled`` source observes no saves; the workflow tick records its
    trigger's recurrence occurrences instead.
    """
    registry_setting: ClassVar[str] = "ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES"

    model_label: ClassVar[str] = ""
    fields: ClassVar[tuple[str, ...]] = ()
    watch_only: ClassVar[bool] = False
    """Observe saves for step watches without becoming an admission source."""
    scheduled: ClassVar[bool] = False
    """Admit the trigger's recurrence occurrences on the workflow tick, with no record."""
    scope_fields: ClassVar[tuple[str, ...]] = ()
    """Trigger fields whose edits invalidate its contributed grants."""

    @classmethod
    def registered(cls) -> tuple[type[TriggerSource], ...]:
        """Return admission-capable sources and refinements in key order."""
        return tuple(source for source in cls.observations() if not source.watch_only)

    @classmethod
    def observations(cls) -> tuple[type[TriggerSource], ...]:
        """Return every registered save observation in key order."""
        return tuple(source for source in resolve_all_impl_classes(TriggerSource) if issubclass(source, cls))

    @classmethod
    def connect_registered(cls) -> None:
        """Connect each native event once, through the source no other one refines."""
        sources = cls.observations()
        watched: dict[Any, type[TriggerSource]] = {}
        for source in sources:
            if not source.watch_only:
                continue
            model = source.model()
            if previous := watched.get(model):
                raise ImproperlyConfigured(
                    f"Multiple watch registrations for {model._meta.label}: {previous.key} and {source.key}."
                )
            watched[model] = source
            for admission in sources:
                if admission.watch_only:
                    continue
                try:
                    admission.validate_model(model)
                except ValidationError:
                    continue
                raise ImproperlyConfigured(
                    f"{model._meta.label} already has native trigger observation {admission.key}."
                )
        for source in sources:
            if not any(issubclass(source, base) for base in sources if base is not source):
                source.connect()

    @classmethod
    def observes(cls, model: Any) -> bool:
        """Whether a registered source captures this model's native changes."""
        for source in cls.observations():
            try:
                source.validate_model(model)
            except ValidationError:
                continue
            return True
        return False

    @classmethod
    def choice(cls) -> Any:
        """Expose the fixed model to editors without duplicating its declaration."""
        choice = super().choice()
        model_label = cls.model()._meta.label if cls.model_label else ""
        return replace(choice, defaults={**choice.defaults, "source_model": model_label})

    @classmethod
    def model(cls, trigger: Any = None) -> Any:
        """Resolve the fixed or opted-in model, refusing recursive engine sources."""
        label = cls.model_label or trigger.model_label
        try:
            model = apps.get_model(label)
        except (LookupError, ValueError) as error:
            raise ValidationError("The trigger source model is unknown.") from error
        if cls.model_label and trigger is not None and trigger.model_label:
            raise ValidationError("A fixed source owns its model; leave model_label empty.")
        cls.validate_model(model)
        return model

    @classmethod
    def validate_model(cls, model: Any) -> None:
        """Keep source eligibility identical at declaration, connection and capture."""
        if model._meta.app_label in {"workflows", "decisions"}:
            raise ValidationError("Workflow and decision models cannot be trigger sources.")
        if cls.model_label and model._meta.label != ModelLabelField.normalize(cls.model_label):
            raise ValidationError("This model does not belong to the fixed workflow source.")
        for name in cls.fields:
            model._meta.get_field(name)

    @classmethod
    def check_model(cls, model: Any) -> None:
        """Require one registered admission or watch-only observation for ``model``."""

        if cls.observes(model):
            return
        raise ValidationError("This model has no registered workflow observation.")

    @classmethod
    def dispatch(
        cls, model: Any, record: Any, *, created_batch: tuple[Any, ...] | None = None,
    ) -> None:
        """Capture one native save or a completed creation batch under target locks.

        Batch-aware capture runs on the final native send. All preceding rows
        have reached their ordinary receivers; admission and watch owners inspect
        their configuration once, retaining per-record scope and failure isolation.
        """
        if created_batch is not None:
            if not created_batch or record is not created_batch[-1]:
                return
            records = created_batch
        else:
            records = (record,)
        try:
            with transaction.atomic(), system_context(reason="workflows.source_dispatch"):
                cls.validate_model(model)
                targets = [(item, generic_target(item)) for item in records]
                groups: dict[type[Model], set[Hashable]] = {}
                for _item, target in targets:
                    target_model = target.content_type.model_class()
                    assert target_model is not None
                    groups.setdefault(target_model, set()).add(target.object_id)
                present: set[tuple[type[Model], Hashable]] = set()
                for target_model, keys in sorted(groups.items(), key=lambda item: item[0]._meta.label_lower):
                    rows = target_model._default_manager.order_by("pk").select_for_update(
                        no_key=True, of=row_lock_paths(target_model),
                    )
                    for locked in by_key(rows, sorted(keys)):
                        # Native model selection keeps a column from every MTI
                        # ancestor, as Django requires for each requested OF lock.
                        present.update((target_model, row.pk) for row in locked)
                targets = [
                    (item, target) for item, target in targets
                    if (target.content_type.model_class(), target.object_id) in present
                ]
                records = tuple(item for item, _target in targets)
                events = apps.get_model("workflows", "TriggerEvent").objects
                for source in cls.registered():
                    events.record_changes(model, records, source=source.key)
                apps.get_model("workflows", "StepWatch").objects.record_changes(
                    locked_targets=tuple(target for _item, target in targets),
                )
        except Exception:
            logger.exception("Workflow source capture failed.")

    @classmethod
    def matching_triggers(cls, queryset: Any, record: Any) -> Any:
        """Let scoped sources narrow emission before a ledger row is written."""
        return queryset

    @classmethod
    def check_access(cls, trigger: Any, actor: Any, record: Any = None) -> None:
        """Scoped sources recheck their scope on enable and every admission."""

    @classmethod
    def grant_targets(cls, trigger: Any) -> tuple[DelegationTarget, ...]:
        """Declare the objects and relations this source grants on enable."""
        raise NotImplementedError(f"{cls.__name__} must declare grant_targets().")

    @classmethod
    def connect(cls) -> None:
        """Connect a native source signal during AppConfig.ready, if needed.

        ``connect_registered`` calls this for the source that owns the event,
        never for its registered refinements.
        """

        if cls.watch_only:
            model = cls.model()
            post_save.connect(
                cls.changed,
                sender=model,
                weak=False,
                dispatch_uid=f"workflows.watch.{model._meta.label_lower}",
            )

    @classmethod
    def changed(
        cls,
        sender: Any,
        *,
        instance: Any,
        raw: bool = False,
        update_fields: frozenset[str] | None = None,
        created_batch: tuple[Any, ...] | None = None,
        **kwargs: Any,
    ) -> None:
        """Ignore fixture loads and saves that cannot change a watched predicate."""

        del kwargs
        if not raw and (update_fields is None or not cls.fields or set(cls.fields).intersection(update_fields)):
            cls.dispatch(sender, instance, created_batch=created_batch)


TriggerSourceField = ImplClassField
"""Historical import required by the host's materialized workflow migration."""


class RecordChanged(TriggerSource):
    """Native saves of models with an explicit grant-bearing opt-in."""

    key = "record_changed"
    label = "Record changed"

    @classmethod
    def validate_model(cls, model: Any) -> None:
        """Only an explicitly opted-in model can produce record-change events."""
        super().validate_model(model)
        if not issubclass(model, RecordChangedOptIn):
            raise ValidationError("This model has not opted in to workflow triggers.")

    @classmethod
    def grant_targets(cls, trigger: Any) -> tuple[DelegationTarget, ...]:
        """Use the opted-in model's declared permission boundary."""
        model = cls.model(trigger)
        return tuple(model.record_changed_grant_targets(trigger))

    @classmethod
    def connect(cls) -> None:
        """Connect opted-in senders independently of live broadcasting policy."""
        connect_for_models(
            post_save,
            cls.changed,
            applies=lambda model: issubclass(model, RecordChangedOptIn),
            prepare=cls.validate_model,
            dispatch_uid="workflows.record_changed",
        )

    @classmethod
    def changed(
        cls, sender: Any, *, instance: Any, raw: bool = False,
        created_batch: tuple[Any, ...] | None = None, **kwargs: Any,
    ) -> None:
        """Ignore fixture loading and delegate all durable capture to its owner."""
        if not raw:
            cls.dispatch(sender, instance, created_batch=created_batch)


class Schedule(TriggerSource):
    """The trigger's own recurrence: one run per due occurrence, about no record.

    An enabled schedule keeps its next occurrence on ``Trigger.next_occurrence_at``.
    The workflow tick records the occurrences that cursor has reached, in pages, and
    moves it on. Only the latest due one is admitted; earlier ones, missed while
    workers were down, are recorded as skipped. The schedule grants the workflow
    principal nothing: its runs reach what the principal already may.
    """

    key = "schedule"
    label = "Schedule"
    scheduled = True

    @classmethod
    def validate_model(cls, model: Any) -> None:
        """A schedule observes no model's saves."""
        raise ValidationError("A schedule observes no record saves.")

    @classmethod
    def grant_targets(cls, trigger: Any) -> tuple[DelegationTarget, ...]:
        """A schedule admits no record, so it delegates no record scope."""
        return ()


def check_record_changed_models(**kwargs: Any) -> list[checks.CheckMessage]:
    """Reject opted-in models lacking their required source grant declaration."""
    del kwargs
    inherited = getattr_static(RecordChangedOptIn, "record_changed_grant_targets")
    return [
        checks.Error(
            f"{model._meta.label} must implement record_changed_grant_targets().",
            obj=model, id="workflows.E001",
        )
        for model in apps.get_models()
        if issubclass(model, RecordChangedOptIn)
        and getattr_static(model, "record_changed_grant_targets") is inherited
    ]


class TriggerEventQuerySet[T: TriggerEvent](AngeeQuerySet[T]):
    """Pending admission is a re-armed, never-admitted, never-skipped ledger fact."""

    def pending(self) -> Any:
        """A later save retries a rejection; admission survives run pruning."""
        return self.filter(
            Q(evaluated_at__isnull=True) | Q(changed_at__gt=F("evaluated_at")), admitted_at=None, skipped_at=None,
        )


_TriggerEventManagerBase = AngeeManager.from_queryset(TriggerEventQuerySet)


class TriggerEventManager[T: TriggerEvent](_TriggerEventManagerBase[T]):
    """Capture without compromising the transaction that changed the record."""

    def discard_exact(self, event_ids: Collection[int], *, actor: Any) -> int:
        """Remove exactly the managed admission facts after their runs have been discarded.

        Admission also locks the event. A surviving run's protected reference refuses
        deletion, including a concurrent admission; the trigger and source survive.
        """
        if actor is None:
            raise PermissionDenied("Discarding trigger events requires an explicit managing actor.")
        expected = frozenset(event_ids)
        with transaction.atomic(), system_context(reason="workflows.discard_events"):
            events = list(self.filter(pk__in=expected).order_by("pk").lock_if_supported())
            if {event.pk for event in events} != expected:
                raise ValidationError("The admitted trigger events changed.")
            for event in events:
                event.require_access("manage", actor)
            self.filter(pk__in=expected).delete()
        return len(expected)

    def record_change(self, model: Any, record: Any, *, source: str = "record_changed") -> None:
        """Capture one source record through the same batch-aware owner."""
        self.record_changes(model, (record,), source=source)

    def record_changes(self, model: Any, records: tuple[Any, ...], *, source: str = "record_changed") -> None:
        """Resolve a batch's source once; retain scoped, failure-isolated upserts."""
        records = tuple(record for record in records if record.pk is not None)
        if not records:
            return
        try:
            triggers = apps.get_model("workflows", "Trigger")
            field = triggers._meta.get_field("source")
            if not isinstance(field, ImplClassField):
                raise ImproperlyConfigured("Workflow trigger sources require an ImplClassField.")
            implementation = cast(ImplClassField[TriggerSource], field).resolve_class(source)
            try:
                implementation.validate_model(model)
            except ValidationError:
                return
            queryset = triggers.system_queryset().filter(enabled=True, source=source)
            if not implementation.model_label:
                queryset = queryset.filter(model_label=model._meta.label)
            if len(records) > 1:
                with system_context(reason="workflows.capture"):
                    if not queryset.exists():
                        return
            content_type = ContentType.objects.get_for_model(model)
        except Exception:
            logger.exception("Workflow trigger capture failed.")
            return
        for record in records:
            try:
                with transaction.atomic(), system_context(reason="workflows.capture"):
                    for trigger in implementation.matching_triggers(queryset, record).order_by("pk"):
                        self.model.system_queryset().update_or_create(
                            trigger=trigger, record_content_type=content_type, record_object_id=record.pk,
                            defaults={"changed_at": Now()},
                        )
            except Exception:
                logger.exception("Workflow trigger capture failed.")

    def record_occurrences(self, trigger: Any, occurrences: Sequence[datetime], *, supersede_before: datetime) -> int:
        """Retain a schedule's due occurrences; skip every pending one before ``supersede_before``.

        After downtime only the latest missed occurrence runs: the caller supersedes
        everything before it, or everything it records when a later occurrence is
        already due. The ``(trigger, occurs_at)`` identity makes repeated recording a
        no-op. Run inside the caller's elevated context; return how many rows were
        recorded.
        """
        existing = set(self.filter(trigger=trigger, occurs_at__in=occurrences).values_list("occurs_at", flat=True))
        missing = sorted(set(occurrences) - existing)
        if missing:
            self.bulk_create(
                [self.model(trigger=trigger, occurs_at=moment) for moment in missing], ignore_conflicts=True,
            )
            self.filter(trigger=trigger, occurs_at__lt=supersede_before).pending().update(skipped_at=Now())
        return len(missing)

    def skip_pending_occurrences(self, trigger: Any) -> int:
        """Skip a schedule's pending occurrences when it stops: a re-enabled schedule never runs them."""
        rows = self.system_context(reason="workflows.schedule_stop")
        return rows.filter(trigger=trigger, occurs_at__isnull=False).pending().update(skipped_at=Now())

    def prune(self) -> int:
        """Delete a bounded batch of occurrence rows past retention that no run cites.

        A row goes once its occurrence is older than ``ANGEE_WORKFLOW_RETENTION_DAYS``
        and it was skipped, or evaluated (admitted or rejected) and its run is pruned.
        Record events and pending occurrences stay; the schedule's window lives on the
        trigger, so pruning its newest row never reopens it.
        """
        with (
            system_context(reason="workflows.retention"),
            isolate_failure("occurrence pruning", lock_timeout=RECOVERY_LOCK_TIMEOUT),
        ):
            stale = self.filter(
                Q(skipped_at__isnull=False) | Q(evaluated_at__isnull=False),
                occurs_at__lt=Now() - timedelta(days=settings.ANGEE_WORKFLOW_RETENTION_DAYS),
                started_run__isnull=True,
            )
            ids = list(stale.order_by("pk").values_list("pk", flat=True)[:OCCURRENCE_PRUNE_LIMIT])
            return self.filter(pk__in=ids).delete()[0] if ids else 0
        return 0


class TriggerQuerySet[T: Trigger](AngeeQuerySet[T]):
    """Keep authored writes at the validating model; engine updates use explicit scope."""

    def _check_bulk_write(self) -> None:
        if not self.is_sudo():
            raise ValidationError("Edit trigger configuration through model save().")

    def update(self, **kwargs: Any) -> int:
        """Reserve bulk transitions for the engine's explicitly elevated queryset."""
        self._check_bulk_write()
        return super().update(**kwargs)

    def bulk_create(self, *args: Any, **kwargs: Any) -> Any:
        """Keep signal-free insertion from bypassing server-owned activation."""
        self._check_bulk_write()
        return super().bulk_create(*args, **kwargs)


_TriggerManagerBase = AngeeManager.from_queryset(TriggerQuerySet)


class TriggerManager[T: Trigger](_TriggerManagerBase[T]):
    """Enablement and admission serialize on the trigger before its ledger row."""

    def lock_grants(self, workflow_id: Any, *, skip_locked: bool = False) -> Any:
        """Serialize grants shared by triggers of one workflow."""
        workflow = apps.get_model("workflows", "Workflow")
        rows = workflow.system_queryset().filter(pk=workflow_id).lock_if_supported(
            no_key=True, skip_locked=skip_locked,
        )
        return rows.first() if skip_locked else rows.get()

    def lock_stored(self, trigger: Any) -> Any:
        """Return ``trigger``'s committed row under its workflow's lock, then its own.

        Every writer that reads a trigger to change it (enabling, disabling, revoking a
        grant, a save, a resource load re-applying its row) takes these two locks, the
        workflow's first. One writer taking them the other way round deadlocks against
        the rest, so the order is written here once.
        """
        self.lock_grants(trigger.workflow_id)
        return self.model.system_queryset().filter(pk=trigger.pk).lock_if_supported(no_key=True).get()

    def reconcile_grants(self, trigger: Any, targets: tuple[DelegationTarget, ...]) -> None:
        """Reconcile this trigger's contributed tuples without dropping shared grants."""
        ordered = sorted(set(targets), key=lambda item: (
            item.resource.resource_type, str(item.resource.resource_id), item.relation,
        ))
        workflow = apps.get_model("workflows", "Workflow").system_queryset().get(pk=trigger.workflow_id)
        subject = to_subject_ref(workflow.sync_service_user())
        grants = [
            RelationshipTuple(resource=target.resource, relation=target.relation, subject=subject)
            for target in ordered
        ]
        origin = "workflows.trigger_grants"
        with system_context(reason=origin):
            reconcile_grants(lambda stage: stage(grants), origin=origin, mark=f"workflows.trigger:{trigger.pk}")
            stored = [target.stored() for target in ordered]
            self.model.system_queryset().filter(pk=trigger.pk).update(granted_targets=stored)
            trigger.granted_targets = stored

    def _enable_targets(
        self, trigger: Any, actor: Any, moment: datetime,
    ) -> tuple[tuple[DelegationTarget, ...], datetime | None]:
        """Use one permission, source and schedule check for preview and enablement.

        Return the source's grant targets and, for a schedule, its first occurrence
        after ``moment``.
        """
        trigger.workflow.require_access("write", actor)
        trigger.validate_configuration()
        if not trigger.workflow.published_id:
            raise ValidationError("Publish the workflow before enabling its trigger.")
        first = trigger.validate_enablement(moment)
        trigger.source_class.check_access(trigger, actor)
        targets = tuple(trigger.source_class.grant_targets(trigger))
        if not targets and not trigger.source_class.scheduled:
            raise ValidationError("A record source must declare at least one grant target.")
        if len(set(targets)) != len(targets):
            raise ValidationError("The trigger source declared a duplicate grant target.")
        for target in targets:
            target.require_grant_access(actor)
        return targets, first

    def enable_preview(self, trigger: Any, *, actor: Any) -> TriggerEnablePreview | None:
        """Disclose source grants and workflow run readers only to eligible enablers."""
        if actor is None:
            return None
        try:
            targets, _first = self._enable_targets(trigger, actor, timezone.now())
        except (PermissionDenied, ValidationError, ImproperlyConfigured):
            return None
        resource = to_object_ref(trigger.workflow)
        readers: list[str] = []
        for subject_type, label in ((user_subject_type(), "User"), (group_subject_type(), "Group")):
            refs = []
            for subject in backend().lookup_subjects(resource=resource, action="read_runs", subject_type=subject_type):
                if isinstance(subject, WildcardSubject):
                    exclusions = f" except {len(subject.excluded)}" if subject.excluded else ""
                    readers.append(f"All {label.lower()}s{exclusions}")
                else:
                    refs.append(subject)
            with system_context(reason="workflows.enable_preview readers"):
                resolved = resolve_subjects(refs)
            readers.extend(f"{label}: {user_label(row) if subject_type == user_subject_type() else row}"
                           for row in resolved.values())
        return TriggerEnablePreview(
            grants=tuple(sorted(
                f"{target.relation_label()} on {target.target_label(actor=actor)}" for target in targets
            )),
            run_readers=tuple(sorted(set(readers))),
        )

    @ensure_evaluator_scope()
    def enable(self, trigger: Any, *, actor: Any) -> Any:
        """Require workflow write and source-declared delegation authority."""
        if is_sudo():
            return Context().run(self.enable, trigger, actor=actor)
        if actor is None:
            raise PermissionDenied("Enabling a trigger requires an acting user.")
        trigger.workflow.require_access("write", actor)
        moment = timezone.now()
        with transaction.atomic(), actor_context(actor):
            current = self.lock_stored(trigger)
            current.with_actor(actor)
            targets, first = self._enable_targets(current, actor, moment)
            self.reconcile_grants(current, targets)
            values: dict[str, Any] = {"enabled": True, "disabled_reason": ""}
            if not current.enabled:
                # A repair of an enabled trigger keeps its enablement and schedule cursor.
                values.update(enabled_at=moment, next_occurrence_at=first)
            self.model.system_queryset().filter(pk=current.pk).update(**values)
            current.refresh_from_db()
            return current

    def disable(self, trigger: Any, *, actor: Any) -> Any:
        """Stop admission and release this trigger's source grants."""
        trigger.workflow.require_access("write", actor)
        with transaction.atomic(), system_context(reason="workflows.disable_trigger"):
            current = self.lock_stored(trigger)
            current.workflow.require_access("write", actor)
            self._disable(current, "")
            current.refresh_from_db()
            return current

    @ensure_evaluator_scope()
    def revoke_grant(
        self, trigger: Any, *, actor: Any, resource_type: str, resource_id: str, relation: str,
    ) -> Any:
        """Revoke one contribution; disable admission when its source still needs it."""
        if is_sudo():
            return Context().run(
                self.revoke_grant, trigger, actor=actor,
                resource_type=resource_type, resource_id=resource_id, relation=relation,
            )
        trigger.workflow.require_access("write", actor)
        target = DelegationTarget(ObjectRef(resource_type, resource_id), relation)
        with transaction.atomic(), actor_context(actor):
            current = self.lock_stored(trigger)
            current.workflow.require_access("write", actor)
            held = {DelegationTarget.from_stored(value) for value in current.granted_targets}
            if target not in held:
                raise ValidationError("This trigger does not hold the selected grant.")
            required = next(
                (candidate for candidate in current.source_class.grant_targets(current) if candidate == target), None,
            ) if current.enabled else None
            if required is not None:
                required.require_grant_access(actor)
                reason = (
                    f"The workflow principal's {relation} grant "
                    "was revoked; enable this trigger again."
                )
                self._disable(current, reason)
            else:
                self.reconcile_grants(current, tuple(held - {target}))
            current.refresh_from_db()
            return current

    def disable_unpublished(self, workflow_id: Any) -> int:
        """Disable each enabled trigger of a workflow just unpublished; return how many.

        The caller holds the workflow's row lock (:meth:`lock_stored` order) and the system
        context. Each trigger is disabled with its reason, its grants released and its
        pending occurrences skipped, as a revoked grant disables one.
        """
        enabled = self.model.system_queryset().filter(workflow_id=workflow_id, enabled=True)
        triggers = list(enabled.order_by("pk").lock_if_supported(no_key=True))
        for trigger in triggers:
            self._disable(trigger, "The workflow was unpublished; publish it and enable this trigger again.")
        return len(triggers)

    def _disable(self, trigger: Any, reason: str) -> None:
        """Stop admission, release grants and skip a schedule's pending occurrences."""
        self.model.system_queryset().filter(pk=trigger.pk).update(
            enabled=False, disabled_reason=reason, enabled_at=None, next_occurrence_at=None,
        )
        apps.get_model("workflows", "TriggerEvent").objects.skip_pending_occurrences(trigger)
        self.reconcile_grants(trigger, ())

    @evaluator_scope()
    def admit(self, event: Any) -> bool:
        """Lock the source record, trigger, then event and recheck current policy.

        Native saves already hold their record before capture. Sharing that order
        lets domain admission hooks write it without a record/event lock cycle.
        Busy records stay pending; deleted records proceed to a durable rejection.
        A schedule's occurrence has no record: its run has no subject and its
        request key is the occurrence instant.
        An isolated context drops a caller's ambient bypass before actor hooks.
        One admission is one unit of the workflow principal's work: its permission
        reads share an evaluator scope of their own, fresh for every event a drain
        admits, so nothing decided for one event is kept for the next.
        """
        if is_sudo():
            return Context().run(self.admit, event)
        events = apps.get_model("workflows", "TriggerEvent")
        admissions = events.objects.system_context(reason="workflows.admit")
        with isolate_failure(f"trigger admission for event {event.pk}", lock_timeout=RECOVERY_LOCK_TIMEOUT):
            event = events.system_queryset().filter(pk=event.pk).select_related(
                "record_content_type", "trigger",
            ).first()
            if event is None:
                return False
            record_model = event.record_content_type.model_class() if event.record_content_type_id else None
            if record_model is not None:
                records = record_model.system_queryset().filter(pk=event.record_object_id)
                if records.lock_if_supported(no_key=True, skip_locked=True).first() is None and records.exists():
                    return False
            trigger = (self.model.system_queryset().filter(pk=event.trigger_id)
                       .lock_if_supported(no_key=True, skip_locked=True).first())
            if trigger is None or not trigger.enabled:
                return False
            current = (admissions.pending().filter(pk=event.pk)
                       .lock_if_supported(no_key=True, skip_locked=True).first())
            if current is None:
                return False
            try:
                model, condition = trigger.validate_configuration()
            except (ValidationError, ImproperlyConfigured, LookupError) as error:
                reason = exception_text(error)
                if self.lock_grants(trigger.workflow_id, skip_locked=True) is None:
                    return False
                self._disable(trigger, reason)
                admissions.filter(pk=current.pk).update(
                    evaluated_at=F("changed_at"), rejection=reason,
                )
                return False
            try:
                principal = trigger.workflow.user
                with transaction.atomic(), actor_context(principal):
                    trigger.with_actor(principal)
                    record = None
                    occurrence = current.occurs_at
                    if model is None:
                        if occurrence is None:
                            raise ValidationError("A schedule admits only its own occurrences.")
                        if trigger.enabled_at is None or occurrence < trigger.enabled_at:
                            raise ValidationError("The occurrence predates the schedule's current enablement.")
                        identity = occurrence.isoformat()
                    else:
                        if current.record_content_type_id != ContentType.objects.get_for_model(model).pk:
                            raise ValidationError("The source model changed after this event was recorded.")
                        queryset = model.objects.with_actor(principal)
                        record = condition(queryset).filter(pk=current.record_object_id).first()
                        if record is None:
                            raise PermissionDenied("The record is inaccessible or no longer matches the condition.")
                        identity = public_id_of(record)
                    trigger.source_class.check_access(trigger, principal, record)
                    trigger.admit_record(record, actor=principal, occurrence=occurrence)
                    apps.get_model("workflows", "WorkflowRun").objects.start(
                        trigger.workflow, actor=principal, subject=record,
                        input=trigger.admission_input(record, occurrence=occurrence),
                        request_key=f"trigger:{public_id_of(trigger)}:{identity}",
                        trigger_event=current,
                    )
            except PublisherAuthorityDenied as error:
                reason = exception_text(error)
                if self.lock_grants(trigger.workflow_id, skip_locked=True) is None:
                    return False
                self._disable(trigger, reason)
                admissions.filter(pk=current.pk).update(
                    evaluated_at=F("changed_at"), rejection=reason,
                )
                return False
            except (ValidationError, PermissionDenied, CreationKeyConflict) as error:
                admissions.filter(pk=current.pk).update(
                    evaluated_at=F("changed_at"), rejection=exception_text(error),
                )
                return False
            admissions.filter(pk=current.pk).update(
                evaluated_at=F("changed_at"), admitted_at=Now(), rejection="",
            )
            return True
        return False

    def record_occurrences(self) -> int:
        """Record one page per available schedule in a bounded batch.

        Prefer the least recently updated due rows. Even a failed capture takes
        its turn without moving the occurrence cursor. Skip locked rows before
        the limit and release each lock as soon as its page commits.
        """
        keys = [source.key for source in TriggerSource.registered() if source.scheduled]
        if not keys:
            return 0
        now = timezone.now()
        recorded = 0
        with system_context(reason="workflows.schedule"):
            rows = self.system_context(reason="workflows.schedule")
            due = (
                rows.filter(enabled=True, source__in=keys, next_occurrence_at__lte=now)
                .order_by("updated_at", "next_occurrence_at", "pk")
                .lock_if_supported(no_key=True, skip_locked=True)
            )
            events = apps.get_model("workflows", "TriggerEvent").objects
            attempted: list[int] = []
            for _ in range(SCHEDULE_BATCH_LIMIT):
                if recovery_expired():
                    break
                with isolate_failure("schedule capture", lock_timeout=RECOVERY_LOCK_TIMEOUT):
                    trigger = due.exclude(pk__in=attempted).first()
                    if trigger is None:
                        break
                    attempted.append(trigger.pk)
                    current = rows.filter(pk=trigger.pk)
                    try:
                        with transaction.atomic():
                            occurrences = trigger.due_occurrences(now)
                            following = trigger.next_occurrence(occurrences[-1] if occurrences else now)
                            count = 0
                            if occurrences:
                                # A later occurrence already due supersedes this whole page.
                                count = events.record_occurrences(
                                    trigger,
                                    occurrences,
                                    supersede_before=following if following and following <= now else occurrences[-1],
                                )
                            current.update(next_occurrence_at=following, updated_at=now)
                        recorded += count
                    except Exception as error:
                        current.update(updated_at=now)
                        if is_lock_timeout(error):
                            logger.info("Workflow schedule %s skipped because a lock was busy.", trigger.pk)
                        else:
                            logger.exception("Workflow schedule capture failed for trigger %s.", trigger.pk)
            if len(attempted) == SCHEDULE_BATCH_LIMIT:
                logger.info(
                    "Workflow schedule cap %s reached, %s due schedules left.", SCHEDULE_BATCH_LIMIT, due.count()
                )
        return recorded

    def drain(self) -> int:
        """Examine an ordered, bounded batch; one broken event cannot stop later rows."""
        events = apps.get_model("workflows", "TriggerEvent")
        candidates = list(
            events.objects.system_context(reason="workflows.drain").pending().filter(trigger__enabled=True)
            .order_by("pk")[:TRIGGER_DRAIN_LIMIT]
        )
        admitted = 0
        for event in candidates:
            if recovery_expired():
                break
            admitted += self.admit(event)
        return admitted
