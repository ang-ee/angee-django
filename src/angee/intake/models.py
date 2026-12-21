"""Request evidence targeting exactly one task or project, and channel capture."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from types import NotImplementedType
from typing import TYPE_CHECKING, Any, ClassVar, Final, Self, cast

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.validators import DomainNameValidator, validate_email
from django.db import models, transaction
from django.db.models.expressions import BaseExpression
from django.db.models.functions import Coalesce, NullIf
from django_compose.models import Composable
from rebac import (
    PermissionDenied,
    actor_context,
    check_new,
    current_actor,
    system_context,
    to_object_ref,
    user_subject_type,
)
from rebac.backends import backend
from rebac.relation_loading import relation_actor
from rebac.resources import model_resource_type

from angee.base.exceptions import DomainError, RecordAccessSubjectRefused
from angee.base.fields.state import StateField
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel
from angee.base.models.locks import OptimisticLockMixin
from angee.base.permissions import actor_user_id, instance_actor, require_save_allowed
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.iam.models import UserAudience
from angee.iam.roles import platform_admin_role, subject_has_role
from angee.intake.choices import NeedAccessAction
from angee.intake.resources import NeedResource
from angee.provenance.context import changeset, changeset_model, require_changeset
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.provenance.contrib.angee.managers import AngeeHistoryManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet
from angee.resources.mixins import ResourceLoadMixin

if TYPE_CHECKING:
    from angee.iam.models import User
    from angee.messaging.models import Message
    from angee.projects.models import Project, Task
    from angee.work.models import Queue, TaskWork


logger = logging.getLogger(__name__)


def _require_user_create() -> None:
    """Require the ambient actor to pass the native account-create gate."""

    actor = current_actor()
    resource_type = model_resource_type(get_user_model())
    if (
        actor is None
        or resource_type is None
        or not check_new(
            subject=actor,
            action="create",
            resource_type=resource_type,
        ).allowed
    ):
        raise PermissionDenied("Account create access is required.")


class NeedImportance(models.TextChoices):
    """Binary requester signal, deliberately distinct from planning priority."""

    NORMAL = "normal", "Normal"
    IMPORTANT = "important", "Important"


class NeedQuerySet[NeedT: Need](AngeeHistoryQuerySet[NeedT]):
    """Request collections follow their stored target, including project tasks."""

    def for_project(self, project: models.Model) -> Self:
        """Include direct requests and requests on the project's tasks."""

        return self.filter(models.Q(project=project) | models.Q(task__project=project))


_NeedManagerBase = AngeeHistoryManager.from_queryset(NeedQuerySet)


class NeedManager[NeedT: Need](_NeedManagerBase[NeedT]):
    """Own manual capture, message capture, and triage-task construction."""

    TARGET_FIELDS = {
        "projects.project": "project",
        "projects.task": "task",
    }

    def file_task(
        self,
        *,
        queue: Any,
        title: str,
        body: str,
        party: Any,
        idempotency_key: str,
        due_date: Any = None,
        estimate: float | None = None,
        importance: str = "normal",
    ) -> Any:
        """File an actor-owned task and its need atomically, replaying the whole request."""

        if not queue.has_access("read"):
            raise PermissionDenied("Queue read access is required to select a task container.")
        if not party.has_access("read"):
            raise PermissionDenied("Party read access is required to file a request.")
        task_model = apps.get_model("projects", "Task")
        actor = current_actor()
        scope = actor_user_id(actor)
        if scope is None:
            raise PermissionDenied("Filing a task requires a user actor.")
        values = dict(queue_id=queue.pk, title=title, note=body, due_date=due_date, estimate=estimate)
        claim_values = {"task": values, "party": party, "importance": importance}

        with changeset(fresh=True), transaction.atomic():
            created = changeset_model().objects.claim_created(
                f"intake.file-task:{scope}",
                idempotency_key,
                values=claim_values,
                model=task_model,
                unavailable=ValidationError(
                    {"idempotency_key": "The claimed task is unavailable."},
                ),
            )
            if created is not None:
                # A task merged since replays as its survivor, which the actor may not read.
                task = task_model.objects.with_actor(actor).filter(pk=created.pk).first()
                if task is None:
                    raise PermissionDenied("The claimed task is not readable.")
                return task
            task = task_model.objects.with_actor(actor).create(**values, created_by_id=scope)
            self.capture(target=task, party=party, body=body, importance=importance)
            require_changeset().record_created(task)
            return task

    def target_model(self, model_label: str) -> type[Project] | type[Task]:
        """Return the declared relation target for one allowed need target label."""

        normalized = str(model_label).strip().lower()
        if normalized not in self.TARGET_FIELDS:
            raise ValidationError({"target": "Needs may target only projects or tasks."})
        field = self.TARGET_FIELDS[normalized]
        return self.model.task.field.related_model if field == "task" else self.model.project.field.related_model

    @classmethod
    def target_field(cls, target: models.Model) -> str:
        """Return the stored target field owned by ``target``'s model."""

        try:
            return cls.TARGET_FIELDS[target._meta.label_lower]
        except KeyError as error:
            raise ValidationError({"target": "Needs may target only projects or tasks."}) from error

    def capture(
        self,
        *,
        target: Project | Task,
        body: str,
        party: models.Model | None = None,
        importance: str = "normal",
    ) -> NeedT:
        """Capture one exact manual request onto ``target`` under its write lock.

        The authored action has no separate idempotency token, so its replay
        identity is the normalized manual payload: target, body, party, and
        importance. A caller intentionally recording distinct identical evidence
        can edit the wording; ordinary action retries converge on the existing row.
        PostgreSQL makes that convergence exact with a target-row lock; SQLite
        provides the single-writer boundary through database-level serialization.
        """

        if target.pk is None:
            raise ValidationError({"target": "A saved project or task is required."})
        body = str(body or "").strip()
        if not body:
            raise ValidationError({"body": "A manual need requires a body."})
        try:
            importance_value = NeedImportance(importance)
        except ValueError as error:
            raise ValidationError({"importance": "Choose normal or important."}) from error

        target_field = self.target_field(target)
        target_filter = {f"{target_field}_id": target.pk}
        actor = current_actor()
        with transaction.atomic():
            with system_context(reason="intake.need.capture.lookup"):
                locked_target = type(target).objects.sudo(reason="intake.need.capture.target").locked_get(pk=target.pk)
                existing = (
                    self.model._base_manager.filter(
                        **target_filter,
                        party_id=None if party is None else party.pk,
                        body=body,
                        importance=importance_value,
                        source_message__isnull=True,
                    )
                    .order_by("pk")
                    .first()
                )
            if existing is not None:
                return existing.with_actor(actor)

            need = self.model(
                **{target_field: locked_target},
                party=party,
                body=body,
                importance=importance_value,
            )
            # Decided as the save below will be: a refused caller runs none of the need's field validators.
            require_save_allowed(need.with_actor(actor))
            need.full_clean(validate_unique=False, validate_constraints=False)
            if party is not None:
                need.validate_party_assignment()
            # ``Need.save()`` deliberately persists an authorized party assignment
            # as a second, elevated write after the actor-scoped insert.  Keep the
            # actor on the instance rather than wrapping the whole save in the
            # queryset insertion scope: that scope would also pin the nested write
            # and defeat the instance-local elevation.
            need.with_actor(actor).save(force_insert=True)
            return need

    def take_requester_reply(self, message: Message) -> bool:
        """Take ``message`` as its requester's reply to a request still under review.

        An inbound message replies to a request when it answers a message on a
        conversation bound as a task's source (its ``In-Reply-To`` resolved a
        ``parent`` there), that task is still in triage, and it comes from one of
        the task's captured requests: from its sender, through handle merges, or
        from an address its ``Reply-To`` named (``Need.reply_to_addresses``), where
        a relayed requester answers. Any other sender on the thread is not the
        requester. It files no new request: the thread already holds it as the task's evidence,
        and work wakes the task's hold when it awaits that requester's account
        (``TaskWorkQuerySet.wake_replied``). Any other message is a new request: a
        fresh one that only reuses a subject, and one that arrives after the
        review ended. Returns whether ``message`` was such a reply.
        """

        if message.pk is None or message.thread_id is None or message.sender_id is None or message.reply_to_id is None:
            return False
        if message.direction != type(message).Direction.INBOUND:
            return False
        attachment_model = apps.get_model("messaging", "ThreadAttachment")
        task_model = apps.get_model("projects", "Task")
        triage = apps.get_model("work", "Stage").StageCategory.TRIAGE
        with system_context(reason="intake.need.requester_reply"):
            if self.model._base_manager.filter(source_message_id=message.pk).exists():
                return False
            sender = message.sender
            thread = message.thread
            assert sender is not None and thread is not None
            bound = attachment_model._base_manager.filter(
                thread_id__in=thread.member_threads().values("pk"),
                role=attachment_model.AttachmentRole.SOURCE,
                content_type=ContentType.objects.get_for_model(task_model),
            ).values("object_id")
            canonical = sender.canonical()
            senders = set(type(sender)._base_manager.redirect_group(canonical).values_list("pk", flat=True))
            candidates = (
                self.model._base_manager.filter(task_id__in=models.Subquery(bound), task__stage__category=triage)
                .select_related("party", "source_message")
                .order_by("pk")
            )
            requests = [
                need
                for need in candidates
                if need.source_message is not None
                and (
                    need.source_message.sender_id in senders
                    # The handle's address in any letter case or domain spelling, as the handle owner lands one.
                    or any(canonical.is_spelling_of(address) for address in need.reply_to_addresses())
                )
            ]
            repliers = {need.task_id: need.requester_account_id() for need in requests if need.task_id is not None}
        tasks = task_model.work.sudo(reason="intake.need.requester_reply.wake")
        for task_id, account_id in sorted(repliers.items()):
            tasks.filter(pk=task_id).wake_replied(message, replier_id=account_id)
        return bool(requests)

    def capture_from_message(
        self,
        message: Message,
        *,
        queue: Queue,
        values: dict[str, Any] | None = None,
    ) -> NeedT:
        """Capture one message into triage and return an unpinned, non-elevated need.

        Its clean replay no-op is SELECT-FOR-UPDATE-backed.
        """

        if message.pk is None or queue.pk is None:
            raise ValidationError("A saved message and intake queue are required.")
        message_model = type(message)
        with system_context(reason="intake.need.capture_message"), transaction.atomic():
            locked_message = (
                message_model.objects.sudo(reason="intake.need.capture_message.message")
                .lock_if_supported()
                .select_related("sender", "thread__title")
                .get(pk=message.pk)
            )
            existing = (
                self.model._base_manager.select_related("task").filter(source_message_id=locked_message.pk).first()
            )
            if existing is not None:
                return existing

            channel = locked_message.transport_channel(reason="intake.capture.configuration")
            if channel is None:
                raise ValidationError("Message capture requires its intake channel.")
            mapped = dict(channel.mapped_task_values(locked_message) if values is None else values)
            claimed_name = mapped.pop("claimed_name", "")
            submission = locked_message.webform_submission()
            task = apps.get_model("projects", "Task").work.capture_triage(
                queue=queue,
                title=mapped.pop("title", self._message_title(locked_message)),
                note=mapped.pop("note", str(locked_message.preview or "")),
                created_by_id=locked_message.created_by_id,
                values=mapped,
            )
            need = self.model(
                task=task,
                claimed_name=claimed_name,
                claimed_email=(submission.unverified_submitter_email or "") if submission else "",
                source_message=locked_message,
                importance=NeedImportance.NORMAL,
                created_by_id=locked_message.created_by_id,
                updated_by_id=locked_message.updated_by_id,
            )
            need.full_clean(validate_unique=False, validate_constraints=False)
            need.sudo(reason="intake.need.capture_message.create").save(_access_decision=True)
            attachment_model = apps.get_model("messaging", "ThreadAttachment")
            attachment_model.objects.bind_source_thread(task, locked_message.thread)
            try:
                # Identity refusals roll back linking, never the captured evidence.
                with transaction.atomic():
                    need.party_id = self._resolved_sender_party_id(locked_message)
                    if need.party_id is None and need.claimed_email and channel.intake_requester_domains:
                        need._link_requester(
                            allow_create=channel.creates_requester_account(need.claimed_email.rsplit("@", 1)[-1]),
                            system_reason=f"intake.requester_domain:{channel.sqid}",
                        )
                    if need.party_id is not None:
                        need.save(_access_decision=True, update_fields=("party",))
            except DomainError, ValidationError, PermissionDenied:
                logger.info("Requester linking was refused for need %s; capture is retained.", need.pk)
                need.refresh_from_db()
            # Capture owns the initial question only after identity hydration;
            # no transient actorless question needs to be withdrawn.
            need.access_decision = need._new_access_decision()
            self.model.system_queryset().filter(pk=need.pk).update(access_decision=need.access_decision)
            return self.model._base_manager.using(self.db).get(pk=need.pk)

    @staticmethod
    def _message_title(message: Message) -> str:
        """Return a stable task title from the message preview or thread title."""

        preview = str(message.preview or "").strip()
        if preview:
            return preview
        thread = message.thread
        title = thread.title.text if thread is not None and thread.title is not None else ""
        return str(title or "Captured message")

    @staticmethod
    def _resolved_sender_party_id(message: Message) -> Any | None:
        """Resolve the sender through parties' matching owner and return its party id.

        A merged sender handle resolves through its redirect to the survivor.
        """

        sender = message.sender
        if sender is None:
            return None
        sender = sender.canonical()
        if sender.party_id is None:
            party_model = apps.get_model("parties", "Party")
            party_model.objects.suggest_for(sender)
            sender.refresh_from_db(fields=("party", "party_link_confirmed"))
        return sender.party_id if sender.party_link_confirmed else None


class Need(ResourceLoadMixin, HistoryMixin, OptimisticLockMixin, AuditMixin, AngeeDataModel, concrete=True):
    """One external or manually-authored request attached to one semantic target."""

    resource_class = NeedResource
    sqid_prefix = "ned_"
    # The requester's name is a sort axis through the linked party: an empty
    # name and an unreadable party both tie as NULL through the shared guard.
    hasura_aliases = {
        "filer_name": NullIf(models.F("party__display_name"), models.Value(""), output_field=models.TextField()),
    }

    party = models.ForeignKey(
        "parties.Party",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="needs",
    )
    task = models.ForeignKey(
        "projects.Task",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="needs",
    )
    project = models.ForeignKey(
        "projects.Project",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="needs",
    )
    claimed_name = models.TextField(blank=True, default="", editable=False)
    claimed_email = models.TextField(blank=True, default="", editable=False)
    access_decision = models.ForeignKey(
        "decisions.Decision",
        null=True,
        blank=True,
        editable=False,
        on_delete=models.PROTECT,
        related_name="access_needs",
    )
    admitted_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        editable=False,
        on_delete=models.PROTECT,
        related_name="+",
    )
    importance = StateField(choices_enum=NeedImportance, default=NeedImportance.NORMAL)
    body = models.TextField(blank=True, default="")
    source_message = models.ForeignKey(
        "messaging.Message",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="captured_need",
    )
    objects = NeedManager()

    class Meta:
        """Django model options for request evidence."""

        abstract = True
        ordering = ("-importance", "-created_at", "sqid")
        rebac_resource_type = "intake/need"
        constraints = (
            models.CheckConstraint(
                condition=(
                    models.Q(task__isnull=False, project__isnull=True)
                    | models.Q(task__isnull=True, project__isnull=False)
                ),
                name="ck_intake_need_exactly_one_target",
            ),
            models.UniqueConstraint(
                fields=("source_message",),
                condition=models.Q(source_message__isnull=False),
                name="uq_intake_need_source_message",
            ),
        )
        indexes = (
            models.Index(fields=("project", "importance")),
            models.Index(fields=("task", "importance")),
            models.Index(fields=("party", "importance")),
            # Each task's first request (task_requester_rows) is an ordered LIMIT 1 probe.
            models.Index(fields=("task", "created_at", "id")),
        )

    @classmethod
    def merge_contract(cls, reference: Any, rows: Any, *, survivor: Any) -> NotImplementedType | None:
        """Retarget requests through their assignment owner."""

        if reference.name != "task":
            return NotImplemented
        for need in rows.order_by("pk"):
            need.task = survivor
            try:
                need.save(update_fields=("task", "updated_at"))
            except RecordAccessSubjectRefused as error:
                raise ValidationError({"canonical": error.code}) from error
        return None

    def _lock_access_question(self) -> Any:
        """Lock the observed question before its Need; callers recheck the FK."""

        decision_id = type(self).system_queryset().filter(pk=self.pk).values_list(
            "access_decision_id", flat=True,
        ).get()
        if decision_id is not None:
            apps.get_model("decisions", "Decision").objects.sudo(
                reason="intake.need.assignment_question",
            ).locked_get(pk=decision_id)
        return decision_id

    @property
    def requester_access_granted(self) -> bool:
        """The request owner has applied approval to this account."""
        return self.admitted_user_id is not None

    @property
    def access_verdict(self) -> list[str] | None:
        return self.access_decision.verdict if self.access_decision is not None else None

    @property
    def access_answered_by_id(self) -> Any:
        """Project the readable decision's answerer identity for server-side consumers."""
        return self.access_decision.answered_by_id if self.access_decision is not None else None

    @property
    def access_answered_by(self) -> Any:
        """Project the readable decision's answerer."""
        return self.access_decision.answered_by if self.access_decision is not None else None

    @property
    def access_answered_at(self) -> Any:
        """Project the readable decision's retained answer time."""
        return self.access_decision.answered_at if self.access_decision is not None else None

    def _withdraw_access_decision(self, decision_id: Any, *, actor: Any) -> None:
        """Close a replaced unanswered question through its existing lifecycle owner."""

        if decision_id is not None:
            with system_context(reason="intake.need.replace_access_question"):
                apps.get_model("decisions", "Decision").objects.get(pk=decision_id).withdraw(actor=actor)

    def _new_access_decision(self) -> Any:
        """Ask one question assigned to the target's current managers."""
        with system_context(reason="intake.need.access_question"):
            readers = backend().lookup_subjects(
                resource=to_object_ref(self), action="manage", subject_type=user_subject_type(),
            )
            assignees = tuple(
                get_user_model().objects.filter(pk__in=[actor_user_id(ref) for ref in readers], is_active=True)
            )
            return apps.get_model("decisions", "Decision").objects.ask(
                DecisionRequest(
                    kind="intake.access",
                    records=(self,),
                    assignees=assignees,
                    requester=None,
                    proposal=DecisionProposal.model_validate(
                        {
                            "alternatives": (
                                {
                                    "key": NeedAccessAction.INTAKE_APPROVE,
                                    "label": "Approve access",
                                    "outcome": "approved",
                                },
                                {"key": NeedAccessAction.INTAKE_DENY, "label": "Deny access", "outcome": "denied"},
                            )
                        }
                    ),
                ),
                actor=None,
            )

    @property
    def target(self) -> Task | Project:
        """Load the target for server-side validation, without exposing its projection."""

        if self.task_id is not None:
            return type(self).task.field.related_model._base_manager.get(pk=self.task_id)
        assert self.project_id is not None
        return type(self).project.field.related_model._base_manager.get(pk=self.project_id)

    def clean(self) -> None:
        """Reject missing or double targets; a task's project is never copied."""

        super().clean()
        if (self.task_id is None) == (self.project_id is None):
            raise ValidationError("Exactly one of task or project must be targeted.")

    def validate_party_assignment(self) -> None:
        """Check a hand-authored share and every new holder before saving it."""

        actor, elevated = self.effective_actor()
        if not elevated and not self.target.with_actor(actor).has_access("share"):
            raise PermissionDenied("Setting a request's party requires target share permission.")
        if self.party_id is not None:
            user = self._account_for_party(self.party_id)
            if user is not None:
                self.validate_record_access_subject("party", user)

    def _account_for_party(self, party_id: Any) -> Any | None:
        """Resolve an assignment through the parties identity owner."""

        if party_id is None:
            return None
        party_model = type(self).party.field.related_model
        with system_context(reason="intake.need.party_subject"):
            return party_model.objects.user_for(party_model._base_manager.get(pk=party_id))

    def validate_record_access_subject(self, relation: str, subject: Any) -> None:
        """A request's holder must also satisfy the target's holder invariant."""

        super().validate_record_access_subject(relation, subject)
        self.target.validate_record_access_subject(relation, subject)

    def save(self, *, _access_decision: bool = False, **kwargs: Any) -> None:
        """Validate assignment, reset its old decision, and follow atomically.

        Capture and access verbs supply ``_access_decision`` when they own question
        creation or answering, so assignment persistence does not replace it.
        Mixed edits stamp audit and revision once through the actor before the
        assignment-only ``save_base`` persists the authorized relation change.
        """

        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            kwargs["update_fields"] = update_fields
            if not update_fields or (
                not self._state.adding
                and not update_fields.intersection(
                    {
                        "task",
                        "task_id",
                        "project",
                        "project_id",
                        "party",
                        "party_id",
                    }
                )
            ):
                super().save(**kwargs)
                return
        with transaction.atomic():
            observed_decision = None
            if not self._state.adding:
                observed_decision = self._lock_access_question()
            previous: Mapping[str, object] | None = (
                None
                if self._state.adding
                else (
                    type(self)
                    .objects.sudo(reason="intake.need.assignment_before")
                    .lock_if_supported()
                    .filter(pk=self.pk)
                    .values("task_id", "project_id", "party_id", "access_decision_id")
                    .first()
                )
            )
            if previous is not None and previous["access_decision_id"] != observed_decision:
                raise ValidationError({"revision": "The access question has changed; reload it."})
            assignment_names: Final = ("task_id", "project_id", "party_id")
            values = {
                name: getattr(self, name)
                if previous is None or update_fields is None or {name, name.removesuffix("_id")} & update_fields
                else previous[name]
                for name in assignment_names
            }
            candidate = type(self)(pk=self.pk, **values)
            candidate.clean()
            assignment_changed = (
                previous is None or any(values[name] != previous[name] for name in assignment_names)
            ) and (values["party_id"] is not None or (previous is not None and previous["party_id"] is not None))
            if assignment_changed:
                actor, elevated = self.effective_actor()
                if elevated:
                    candidate.sudo(reason="intake.need.assignment")
                else:
                    candidate.with_actor(actor)
                candidate.validate_party_assignment()
            reset_decision = False
            if previous is not None and values["party_id"] != previous["party_id"] and not _access_decision:
                old_user = self._account_for_party(previous["party_id"])
                new_user = self._account_for_party(values["party_id"])
                reset_decision = values["party_id"] is None or old_user != new_user
            if assignment_changed and not elevated:
                if previous is not None and not self.has_access("manage"):
                    raise PermissionDenied("Changing a request's assignment requires need manage permission.")
                assignment_fields = {name for attname in values for name in (attname, attname.removesuffix("_id"))}
                separate_assignment = (
                    previous is None or update_fields is None or update_fields - assignment_fields - {"updated_at"}
                )
                if separate_assignment:
                    # Keep ordinary fields under their actor gates. Inserts first
                    # establish the target without assigning a party.
                    before: Mapping[str, object] = previous or {**values, "party_id": None}
                    for name, value in before.items():
                        setattr(self, name, value)
                    try:
                        super().save(**kwargs)
                    finally:
                        for name, value in values.items():
                            setattr(self, name, value)
                with actor_context(actor):
                    self.sudo(reason="intake.assign_party")
                    try:
                        if separate_assignment:
                            self.save_base(force_update=True, update_fields=set(values))
                        else:
                            super().save(**{**kwargs, "update_fields": set(values)})
                    finally:
                        self.with_actor(actor)
            else:
                super().save(**kwargs)
            if (previous is None and not _access_decision) or reset_decision:
                # The row must exist before its decision can concern it.
                # This owner-controlled FK write is part of the same save/revision.
                self.access_decision = self._new_access_decision()
                self.admitted_user = None
                type(self).system_queryset().filter(pk=self.pk).update(
                    access_decision=self.access_decision,
                    admitted_user=None,
                )
            if reset_decision and previous is not None:
                self._withdraw_access_decision(previous["access_decision_id"], actor=instance_actor(self))
            if reset_decision:
                apps.get_model("messaging", "ThreadFollower").objects.end_unreadable_for_record(self.target)
            if assignment_changed and values["task_id"] is not None and values["party_id"] is not None:
                with system_context(reason="intake.need.follow_requester"):
                    account = candidate._account_for_party(values["party_id"])
                    if account is None or account.kind != "person" or candidate.target.thread_reader_allowed(account):
                        candidate.target.message_subscribe(party=candidate.party)

    def _link_requester(self, *, allow_create: bool, system_reason: str | None = None, address: str = "") -> Any:
        """Resolve and assign the account; the caller persists it atomically.

        Ingress uses its channel's authorization and a named IAM system reason.
        The decision uses IAM's actor-gated factory. No credential or membership
        is written, and an existing person is never attached to a user.
        ``address`` replaces the claimed email when the caller knows the
        requester's address another way. Every creation path makes a guest,
        unless that email domain is in the source channel's explicit member
        domains. The claimed address is unverified; existing accounts keep their tier.
        """

        users = get_user_model().objects
        existing = self._account_for_party(self.party_id)
        if existing is not None and not existing.is_active:
            raise ValidationError({"conflict": "The assigned account is inactive."})
        if existing is not None:
            return existing
        email = users.normalize_email(address or self.claimed_email)
        if not email:
            raise ValidationError({"conflict": "This request has no claimed email."})
        validate_email(email)
        user = users.person_for_email(email)
        if user is not None and not user.is_active:
            raise ValidationError({"conflict": "The matching account is inactive."})
        if user is None:
            if not allow_create:
                return None
            audience: str = UserAudience.GUEST
            with system_context(reason="intake.requester.audience"):
                message = self.source_message
                channel = message.channel if message is not None else None
                if channel is not None:
                    audience = channel.requester_audience(email)
            if system_reason is None:
                user = users.create_person(username=email, email=email, audience=audience)
            else:
                user = users.create_person_as_system(
                    username=email, email=email, audience=audience, reason=system_reason,
                )
        with system_context(reason="intake.need.link_requester"):
            party = apps.get_model("parties", "Party").objects.for_user(user)
            handle = apps.get_model("parties", "Handle").objects.upsert(platform="email", value=email)
            # A claimed address is unverified: parties' claim owner records it for
            # review, with this request as its readable evidence, and it decides
            # nothing. Both callers' gates already authorized it, so it runs as their
            # system work, never as a decider's write on the requester's party.
            apps.get_model("parties", "Party").objects.propose_claimed_handle_as_system(
                party, handle, evidence=self, reason="intake.need.link_requester"
            )
            self.party = party
        return user

    def requester_account_id(self) -> Any | None:
        """Return the requester's account id: the admitted account, else the account of the request's party."""

        if self.admitted_user_id is not None:
            return self.admitted_user_id
        account = self._account_for_party(self.party_id)
        return account.pk if account is not None else None

    def reply_to_addresses(self) -> tuple[str, ...]:
        """Return the addresses the emailed request's ``Reply-To`` names (``Message.reply_addresses``).

        A relayed request (a web form, a mailing list) names its requester here;
        messaging's email reply goes to these addresses before the sender
        (``MessageManager.compose``), so the requester answers from one of them.
        """

        source = self.source_message
        if source is None or source.platform != "email":
            return ()
        with system_context(reason="intake.need.reply_to"):
            return tuple(source.reply_addresses())

    def requester_address(self) -> str:
        """Return the requester's address as its source gives it: the claimed email, else an emailed request's
        Reply-To as the header first spells it, else its sender as the handle stores it, whom messaging answers it
        at (``Message.reply_addressees``); none for a request whose Reply-To names no address, whose sender may be
        a relay, and none for one with neither."""

        if self.claimed_email:
            return self.claimed_email
        source = self.source_message
        if source is None or source.platform != "email":
            return ""
        with system_context(reason="intake.need.reply_to"):
            try:
                addressees = source.reply_addressees()
            except ValidationError as refused:
                if "reply_to" not in refused.error_dict:
                    raise
                return ""
        if addressees.addresses:
            return addressees.addresses[0][0]
        # As the handle stores it: a value a non-ASCII space pads is an address of its own, never the plain one's.
        return "" if addressees.handle is None else str(addressees.handle.canonical().value or "")

    def provide_requester_account(self, *, reason: str) -> Any:
        """Return the requester's account, giving a requester without one a passwordless person.

        This is the linking capture's any-domain policy runs: no credential,
        admission or membership, and the unverified address is proposed to the
        requester's party for review. The party assignment is system work under
        ``reason`` and keeps the request's open access question.
        New accounts are guests unless their email domain is in the channel's
        explicitly configured member domains, just as capture and access answers are.
        """

        account_id = self.requester_account_id()
        if account_id is None:
            with transaction.atomic():
                need = type(self)._base_manager.get(pk=self.pk).sudo(reason=reason)
                address = need.requester_address()
                account = need._link_requester(allow_create=True, system_reason=reason, address=address)
                need.save(_access_decision=True, update_fields=("party", "updated_at"))
            self.refresh_from_db()
            account_id = account.pk
        return get_user_model()._base_manager.get(pk=account_id)

    def decide_access(self, action: str, expected_revision: int | None = None) -> Any:
        """Link the account and delegate the final answer to the decisions owner."""

        if action not in NeedAccessAction.values:
            raise ValidationError({"action": "Choose approve or deny."})
        actor = instance_actor(self)
        if not self.with_actor(actor).has_access("write") or not self.target.with_actor(actor).has_access("share"):
            raise PermissionDenied("Deciding request access requires need write and target share.")
        # The question FK is redacted for actors without share permission.
        if self.access_decision_id is None:
            raise ValidationError({"action": "This need has no access question; create a new access request."})
        # Both entrypoints lock the decision first, then its asking owner.
        with actor_context(actor), transaction.atomic():
            decision = (
                apps.get_model("decisions", "Decision")
                .objects.sudo(
                    reason="intake.answer.lock",
                )
                .locked_get(pk=self.access_decision_id)
            )
            locked = type(self).objects.sudo(reason="intake.answer.need").locked_get(pk=self.pk)
            if expected_revision is not None:
                locked.require_revision(expected_revision)
            if locked.access_decision_id != decision.pk:
                raise ValidationError({"revision": "The access question has changed; reload it."})
            if not locked.with_actor(actor).has_access("write") or not locked.target.with_actor(actor).has_access(
                "share"
            ):
                raise PermissionDenied("Deciding request access requires need write and target share.")
            if not decision.is_open:
                if decision.verdict == [action]:
                    self.refresh_from_db()
                    return locked.admitted_user
                if decision.verdict == [NeedAccessAction.INTAKE_APPROVE]:
                    raise ValidationError({"action": "Approved access is final."})
                decision = locked._new_access_decision()
                type(self).objects.filter(pk=locked.pk).update(access_decision=decision)
            decision = decision.decide(actor=actor, chosen=[action], revision=decision.revision)
        self.refresh_from_db()
        return self.admitted_user

    def apply_access_answer(self, decision: Any) -> Any:
        """Consume only the current question; create a guest unless its email domain is a channel member domain."""
        if not decision.verdict:
            return None
        return self._decide_access(
            decision.verdict[0],
            decision=decision,
            decision_revision=decision.revision,
        )

    @transaction.atomic
    def admit_requester(self, user: User | None) -> Any:
        """Assign, approve, and follow one person through the existing decision owner."""

        if user is None or not user.is_person:
            raise ValidationError({"user": "Choose a person account."})
        with system_context(reason="intake.need.admit_requester.party"):
            party = apps.get_model("parties", "Party").objects.for_user(user)
        self.party = party
        self.save(update_fields=("party", "updated_at"))
        approved = self.decide_access(str(NeedAccessAction.INTAKE_APPROVE))
        if approved is None or not self.target.thread_reader_allowed(user):
            raise PermissionDenied("The admitted requester must be able to read the record.")
        with system_context(reason="intake.need.admit_requester.follow"):
            self.target.message_subscribe(user=user)
        return approved

    @transaction.atomic
    def remove_requester(self) -> None:
        """Clear the requester and admission receipt; explicit target grants remain independent."""

        self.party = None
        self.save(update_fields=("party", "updated_at"))

    def reset_access(self, *, confirmed: bool, expected_revision: int) -> Any:
        """Retain requester identity and ask a fresh independent access question.

        A fresh pending decision clears the admission receipt. Explicit target
        grants, account credentials and prior decision history stay with their owners.
        """

        if not confirmed:
            raise ValidationError({"confirmed": "Confirm resetting requester access."})
        actor = instance_actor(self)
        with actor_context(actor), transaction.atomic():
            observed_decision = self._lock_access_question()
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            if locked.access_decision_id != observed_decision:
                raise ValidationError({"revision": "The access question has changed; reload it."})
            if not locked.with_actor(actor).has_access("write") or not locked.target.with_actor(actor).has_access(
                "share",
            ):
                raise PermissionDenied("Resetting access requires need write and target share.")
            locked.require_revision(expected_revision)
            decision = locked._new_access_decision()
            locked.admitted_user = None
            locked.save(
                _access_decision=True,
                expected_revision=expected_revision,
                update_fields=("admitted_user", "updated_at"),
            )
            type(self).system_queryset().filter(pk=locked.pk).update(access_decision=decision)
            locked._withdraw_access_decision(observed_decision, actor=actor)
            apps.get_model("messaging", "ThreadFollower").objects.end_unreadable_for_record(locked.target)
        self.refresh_from_db()
        return self

    def _decide_access(
        self,
        action: str,
        *,
        expected_revision: int | None = None,
        decision: Any = None,
        decision_revision: int | None = None,
    ) -> Any:
        """Orchestrate both request and inbox entrypoints under the same request lock."""
        if action not in NeedAccessAction.values:
            raise ValidationError({"action": "Choose approve or deny."})
        actor = instance_actor(self)
        with actor_context(actor), transaction.atomic():
            locked = type(self).objects.sudo(reason="intake.need.decide_access.lock").locked_get(pk=self.pk)
            # Authorization uses the actor; the locked copy retains unredacted facts.
            if not self.with_actor(actor).has_access("write") or not locked.target.with_actor(actor).has_access(
                "share"
            ):
                raise PermissionDenied("Deciding request access requires need write and target share.")
            if action == NeedAccessAction.INTAKE_APPROVE and locked._account_for_party(locked.party_id) is None:
                _require_user_create()
            if expected_revision is not None:
                locked.require_revision(expected_revision)
            if decision is not None:
                if locked.access_decision_id != decision.pk:
                    raise ValidationError({"revision": "The access question has changed; reload it."})
                locked_decision = locked.access_decision
                assert locked_decision is not None  # Its stored key matched the provided decision.
                locked_decision.require_revision(decision_revision)
            if decision is None or locked.access_verdict != [action]:
                raise ValidationError({"action": "Apply the request's current answer."})
            user = None
            if action == NeedAccessAction.INTAKE_APPROVE:
                try:
                    user = locked._link_requester(allow_create=True)
                except ValidationError:
                    raise
                except DomainError as error:
                    raise ValidationError({"conflict": error.code}) from error
            locked.admitted_user = user
            locked.save(
                _access_decision=True,
                expected_revision=expected_revision,
                update_fields=("party", "access_decision", "admitted_user"),
            )
            if (
                action == NeedAccessAction.INTAKE_APPROVE
                and user is not None
                and user.is_person
            ):
                with system_context(reason="intake.need.follow_approved_requester"):
                    if locked.target.thread_reader_allowed(user):
                        locked.target.message_subscribe(user=user)
        self.refresh_from_db()
        return user

    def convert_to_task(self, queue: Queue) -> Task:
        """Return this need's task; its clean concurrent no-op is SELECT-FOR-UPDATE-backed."""

        if self.pk is None or queue.pk is None:
            raise ValidationError("A saved need and queue are required for conversion.")
        actor = current_actor()
        with system_context(reason="intake.need.convert_to_task"), transaction.atomic():
            observed_decision = self._lock_access_question()
            locked = (
                type(self)
                .objects.sudo(reason="intake.need.convert_to_task.need")
                .lock_if_supported()
                .select_related("task", "project", "source_message")
                .get(pk=self.pk)
            )
            if locked.access_decision_id != observed_decision:
                raise ValidationError({"revision": "The access question has changed; reload it."})
            task: Task
            if locked.task is not None:
                task = locked.task
            else:
                title = locked.body or (locked.source_message.preview if locked.source_message is not None else "")
                task = apps.get_model("projects", "Task").work.capture_triage(
                    queue=queue,
                    project=locked.project,
                    title=title,
                    note=locked.body,
                    created_by_id=locked.created_by_id,
                )
                locked.task = task
                locked.project = None
                locked.save(update_fields=("task", "project", "updated_at"))
        if actor is not None:
            task.with_actor(actor)
        self.refresh_from_db()
        return task


def task_requester_rows(task: str = "pk") -> models.QuerySet[Any]:
    """A task's requests in attribution order; the first is the one the task shows as filed by.

    ``task`` names the outer query's column holding the task id.
    """

    return (
        apps.get_model("intake", "Need")
        ._base_manager.filter(
            task_id=models.OuterRef(task),
        )
        .order_by("created_at", "pk")
    )


def task_requester_name() -> models.Subquery:
    """The name a task shows for its requester: the first request's party, else the name it claimed."""

    blank = models.Value("", output_field=models.TextField())
    return models.Subquery(
        task_requester_rows()
        .annotate(
            name=Coalesce(
                NullIf(models.F("party__display_name"), blank),
                NullIf(models.F("claimed_name"), blank),
                output_field=models.TextField(),
            )
        )
        .values("name")[:1],
        output_field=models.TextField(null=True),
    )


def _requester_name_filter(queryset: models.QuerySet[Any]) -> models.Subquery:
    """Filter on the first request's shown name, never its email or a later request's name."""

    del queryset
    return task_requester_name()


def _requested_by_viewer_filter(queryset: models.QuerySet[Any]) -> models.Expression:
    """Whether the first Need's party is the viewer's person (MTI child), regardless of later Needs.

    It compares the actor with itself only, so it reveals nothing about anyone else's requests;
    no viewer, including system context, or a viewer without a user matches nothing.
    This is viewer-identity policy, not a relation read. REBAC's broader requester relation
    can include later approved requests; this filter only attributes the first.
    """

    user_id = actor_user_id(relation_actor(queryset))
    if user_id is None:
        return models.Value(False, output_field=models.BooleanField())
    # Uncorrelated, so the database evaluates it once from the viewer's own requests.
    filed = (
        apps.get_model("intake", "Need")
        ._base_manager.filter(
            party__person__user=user_id,
            pk=models.Subquery(task_requester_rows("task_id").values("pk")[:1]),
        )
        .values("task_id")
    )
    return models.Case(
        models.When(pk__in=filed, then=models.Value(True)),
        default=models.Value(False),
        output_field=models.BooleanField(),
    )


class TaskIntake(Composable, extends="projects.Task"):
    """Intake's task contribution: who filed it, as the task shows it, and asking them to clarify it."""

    hasura_filter_expressions: ClassVar[Mapping[str, Callable[[models.QuerySet[Any]], BaseExpression]]] = {
        "requester_name": _requester_name_filter,
        "requested_by_viewer": _requested_by_viewer_filter,
    }

    class Meta:
        abstract = True

    @transaction.atomic
    def clarify(
        self,
        question: str,
        *,
        to: Need | None = None,
        reply_by: datetime | None = None,
        expected_revision: int | None = None,
    ) -> Any:
        """Ask this triage task's requester ``question``, then hold the task for their reply.

        The task's row is locked first, under the task write and revision check
        that ``TaskWork.snooze`` repeats; ``to`` names the request to ask about
        when several requesters filed the task. A requester without an account
        gets a passwordless one (``Need.provide_requester_account``) and the hold
        awaits that account, so only their reply wakes it, on the task's chatter
        or on their own conversation (``TaskWorkQuerySet.wake_replied``);
        ``reply_by`` passing wakes it with ``due``. A hold never awaits the asker.
        After the hold, the question is a comment on the task's chatter, addressed
        to the requester when their account may reply there. A requester without
        an admitted account also gets it by email when their request came as an
        email messaging can answer (``Message.reply_error``): messaging's
        ``compose`` addresses, titles and threads that reply and queues its
        delivery, so the answer returns onto the request's conversation. A
        requester reachable neither way is refused rather than held for an
        answer that cannot come.
        """

        question = str(question or "").strip()
        if not question:
            raise ValidationError({"question": "Write the question to ask."})
        actor = self.require_access("write")
        locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
        if expected_revision is not None:
            locked.require_revision(expected_revision)
        requests = self._requests_to_ask(to)
        account = None
        for need in requests:
            account = need.provide_requester_account(reason="intake.clarify.requester")
        assert account is not None
        posts = type(self)._base_manager.get(pk=self.pk).with_actor(account).has_access(self.thread_post_access)
        admitted = any(need.admitted_user_id is not None for need in requests)
        source, refused = (None, None) if admitted else self._email_reply_route(requests, actor=actor)
        if source is None and not posts:
            if refused is not None:
                # The requester can be reached by email; it is the reviewer who may not send it.
                raise refused
            raise ValidationError(
                {"to": "The requester can neither reply on this task nor be reached by email; "
                 "share the task with them."}
            )
        cast("TaskWork", self).snooze(reply_by, awaiting=account, expected_revision=expected_revision)
        self.message_post(question, recipient_user_ids=(account.pk,) if posts else ())
        if source is not None:
            message_model = apps.get_model("messaging", "Message")
            message_model.objects.compose(reply_to=source, text=question, actor=actor, queued=True)
        return self

    def _requests_to_ask(self, to: Need | None) -> list[Need]:
        """Return the task's requests from one requester: ``to``'s, or the only requester's."""

        requests = list(
            apps.get_model("intake", "Need")
            ._base_manager.filter(task_id=self.pk)
            .select_related("party", "source_message__sender")
            .order_by("created_at", "pk")
        )
        if to is not None:
            named = next((need for need in requests if need.pk == to.pk), None)
            if named is None:
                raise ValidationError({"to": "Choose a request filed on this task."})
            key = self._requester_key(named)
            if key is None:
                raise ValidationError({"to": "This request has no requester to ask."})
            return [need for need in requests if self._requester_key(need) == key]
        requesters = {key for need in requests if (key := self._requester_key(need)) is not None}
        if not requesters:
            raise ValidationError({"to": "This task has no requester to ask."})
        if len(requesters) > 1:
            raise ValidationError({"to": "Several requesters filed this task; choose the request to ask about."})
        return [need for need in requests if self._requester_key(need) in requesters]

    @staticmethod
    def _requester_key(need: Need) -> tuple[str, Any] | None:
        """Identify a request's requester: its party, else their address, else the sender of a source message on
        another platform than email.

        The requests of one requester are given one account to await
        (``Need.provide_requester_account``), so an address is keyed as iam keys
        an account's email (``normalize_email``): two spellings iam keeps as two
        accounts are two requesters, and the task names the request to ask
        rather than await an account the answer would not come from. An emailed
        request with no address (``Need.requester_address``: one whose Reply-To
        names none) has no requester, never its sender, which may be a relay.
        """

        if need.party_id is not None:
            return ("party", need.party_id)
        address = need.requester_address()
        if address:
            return ("address", get_user_model().objects.normalize_email(address))
        source = need.source_message
        if source is not None and source.sender is not None and source.platform != "email":
            return ("sender", source.sender.canonical().pk)
        return None

    @staticmethod
    def _email_reply_route(
        requests: list[Need], *, actor: Any,
    ) -> tuple[Message | None, PermissionDenied | None]:
        """Return the first emailed request's source message ``actor`` may answer and messaging can.

        Asked as ``compose`` decides it, under the actor: who may answer
        (``Message.require_reply``) and whether it can be answered
        (``Message.reply_error``). With no such message, the second value is the
        reviewer's own refusal when it alone kept a request from being asked by
        email: messaging could answer it, or the reviewer may not even read it.
        """

        refused = None
        for need in requests:
            source = need.source_message
            if source is None or source.message_type != type(source).MessageKind.EMAIL:
                continue
            try:
                channel = source.require_reply(actor)
            except PermissionDenied as error:
                if refused is None and (not source.has_access("read") or source.reply_error(actor=actor) is None):
                    refused = error
                continue
            if source.reply_error(actor=actor, channel=channel) is None:
                return source, None
        return None, refused


class ProjectIntakeSetup(Composable, extends="projects.Project"):
    """Link unassigned request parties before downstream setup admits people."""


    class Meta:
        abstract = True

    def apply_setup(self, *, party: Any | None = None, **options: Any) -> None:
        """Retain existing request identities; a new assignment uses its share gate."""

        need_model = apps.get_model("intake", "Need")
        needs = (
            need_model.objects.none()
            if self.converted_from_id is None
            else need_model.objects.filter(task_id=self.converted_from_id, party__isnull=True)
        )
        for need in needs:
            if party is None:
                raise ValidationError({"party": "Choose a party for the unassigned request."})
            need.party = party
            need.save(update_fields=("party", "updated_at"))
        super().apply_setup(**options)


class ChannelIntake(Composable, extends="messaging.Channel"):
    """Same-row intake fields and capture behavior for ``messaging.Channel``.

    A channel with an ``intake_queue`` captures each ingested message as a Need,
    except a requester's reply on a conversation it already captured.
    ``intake_requester_domains`` lists the lower-case domains whose claimed
    webform addresses get a passwordless account on capture; ``["*"]`` names
    every domain.
    """

    hasura_readable_fields: ClassVar[tuple[str, ...]] = (
        "intake_queue",
        "intake_field_map",
        "intake_requester_domains",
        "intake_member_domains",
    )
    hasura_filterable_fields: ClassVar[tuple[str, ...]] = ("intake_queue",)
    hasura_sortable_fields: ClassVar[tuple[str, ...]] = hasura_filterable_fields
    hasura_aggregatable_fields: ClassVar[tuple[str, ...]] = ()
    hasura_groupable_fields: ClassVar[tuple[str, ...]] = hasura_filterable_fields
    hasura_updatable_fields: ClassVar[tuple[str, ...]] = hasura_readable_fields

    intake_queue = models.ForeignKey(
        "work.Queue",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="intake_channels",
    )
    intake_field_map = models.JSONField(default=dict, blank=True)
    intake_requester_domains = models.JSONField(default=list, blank=True)
    intake_member_domains = models.JSONField(default=list, db_default=[], blank=True)

    intake_map_targets = frozenset({"title", "note", "due_date", "priority", "estimate", "claimed_name"})
    ANY_REQUESTER_DOMAIN: ClassVar[str] = "*"

    class Meta:
        """Abstract contribution folded into the concrete channel table."""

        abstract = True

    def clean(self) -> None:
        """Hold the field map to its shape and intake's own targets, and authorize domains.

        The map names the answers of a form submission by question name. Which
        questions a form asks is not intake's to know, so a name a submission
        does not carry maps nothing (:meth:`mapped_task_values`).
        """

        super().clean()
        mapping = self.intake_field_map
        if not isinstance(mapping, dict):
            raise ValidationError({"intake_field_map": "Use an object mapping target fields to form answers."})
        if mapping:
            if str(self.backend_class) != "webform":
                raise ValidationError({"intake_field_map": "Field mapping requires the webform backend."})
            used: set[str] = set()
            for target, name in mapping.items():
                if target not in self.intake_map_targets:
                    raise ValidationError({"intake_field_map": f"Unsupported target field: {target}."})
                if not isinstance(name, str) or not name:
                    raise ValidationError({"intake_field_map": f"{target} requires the name of a form answer."})
                if name in used:
                    raise ValidationError({"intake_field_map": "Map each form answer only once."})
                used.add(name)
        self._validate_requester_domains()
        self._validate_requester_domains("intake_member_domains")

    def _validate_requester_domains(self, field: str = "intake_requester_domains") -> None:
        """A domain configuration is ingress authorization, checked before writing."""

        domains = getattr(self, field)
        if not isinstance(domains, list):
            raise ValidationError({field: "Use a list of lower-case domains."})
        if domains and str(self.backend_class) != "webform":
            raise ValidationError({field: "Requester domains require the webform backend."})
        for domain in domains:
            if not isinstance(domain, str) or domain != domain.strip().lower():
                raise ValidationError({field: "Use lower-case domains without whitespace."})
            if domain == self.ANY_REQUESTER_DOMAIN and field == "intake_requester_domains":
                continue
            try:
                DomainNameValidator()(domain)
            except ValidationError as error:
                raise ValidationError({field: "Enter valid domain names."}) from error
        if self.ANY_REQUESTER_DOMAIN in domains and len(domains) > 1:
            raise ValidationError({field: 'Use "*" alone to cover every domain.'})
        previous = (
            []
            if self._state.adding
            else type(self)
            ._base_manager.filter(pk=self.pk)
            .values_list(
                field,
                flat=True,
            )
            .get()
        )
        if previous != domains:
            actor, elevated = self.effective_actor()
            if not elevated:
                if not self.has_access("write"):
                    raise PermissionDenied("Configuring requester domains requires channel write permission.")
                with actor_context(actor):
                    _require_user_create()
                if field == "intake_member_domains":
                    role = platform_admin_role()
                    if role is None or not subject_has_role(actor, role):
                        raise PermissionDenied("Configuring member domains requires a platform administrator.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Protect the ingress setting even for writers that do not call full_clean."""

        update_fields = kwargs.get("update_fields")
        for field in ("intake_requester_domains", "intake_member_domains"):
            if self._state.adding or update_fields is None or field in update_fields:
                self._validate_requester_domains(field)
        super().save(*args, **kwargs)

    def creates_requester_account(self, domain: str) -> bool:
        """Whether capture gives a requester claiming an address at ``domain`` a passwordless account."""

        domains = self.intake_requester_domains if isinstance(self.intake_requester_domains, list) else []
        return self.ANY_REQUESTER_DOMAIN in domains or domain.lower() in domains

    def requester_audience(self, email: str) -> str:
        """Classify a new ingress account by explicitly named member domains; all others are guests."""

        domain = get_user_model().objects.normalize_email(email).rpartition("@")[2]
        return UserAudience.MEMBER if domain and domain in self.intake_member_domains else UserAudience.GUEST

    def mapped_task_values(self, message: Message) -> dict[str, Any]:
        """Clean each mapped answer through its field; an absent or malformed answer maps nothing."""

        submission = message.webform_submission()
        if submission is None or not isinstance(self.intake_field_map, dict):
            return {}
        task_model = apps.get_model("projects", "Task")
        need_model = apps.get_model("intake", "Need")
        values: dict[str, Any] = {}
        for target, name in self.intake_field_map.items():
            if target not in self.intake_map_targets or not isinstance(name, str):
                continue
            value = submission.answers.get(name)
            if value is None or value == "":
                continue
            model = need_model if target == "claimed_name" else task_model
            try:
                field = model._meta.get_field(target)
                assert isinstance(field, models.Field)
                values[target] = field.clean(value, model())
            except ValidationError, TypeError, ValueError, OverflowError:
                logger.warning("Invalid intake value for %s on message %s; using its default.", target, message.pk)
        return values

    def capture_ingested_message(self, message: Message) -> Need | None:
        """Dispatch an ingested message to the Need owner when the channel has an intake queue.

        A requester's reply on a captured conversation is taken onto its request;
        any other message is captured as a new one.
        """

        queue = self.intake_queue
        if queue is None:
            return None
        need_model = apps.get_model("intake", "Need")
        if need_model.objects.take_requester_reply(message):
            return None
        return need_model.objects.capture_from_message(message, queue=queue)
