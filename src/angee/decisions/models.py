"""One question, its immutable proposal, and its final verdict."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, ClassVar, Self, cast

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import checks
from django.core.exceptions import (
    FieldDoesNotExist,
    ImproperlyConfigured,
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.db import models, transaction
from django.db.models import F
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.text import capfirst
from pydantic import JsonValue, TypeAdapter
from rebac import actor_context, current_actor, generic_target, system_context, to_subject_ref
from rebac.actors import is_sudo

from angee.base.models.append_only import AppendOnlyModel, AppendOnlyQuerySet
from angee.base.models.base import AngeeDataModel, AngeeModel
from angee.base.models.derived import DerivedFrom
from angee.base.models.locks import OptimisticLockMixin
from angee.base.models.merge_references import MergePolicy
from angee.base.models.ownership import OwnerMixin
from angee.base.models.timestamps import auto_now_stamps
from angee.base.permissions import actor_user_id, reader_queryset, require_rebac_queryset
from angee.base.prefetch import ReaderBatch, ReaderMemo
from angee.base.refs import RecordRef, record_view_refs
from angee.base.signals import publish_change
from angee.decisions.contracts import (
    DecisionContext,
    DecisionFact,
    DecisionKind,
    DecisionProposal,
    DecisionRecordReference,
    DecisionRequest,
    OfferedItem,
)
from angee.decisions.managers import DecisionManager, DecisionRecordManager
from angee.decisions.signals import decision_answered, decision_reminder_due
from angee.provenance.evidence import (
    EvidenceReference,
    readable_evidence,
    readable_evidence_records,
    readable_records,
)

_CONCERN_TARGET = "_decision_concern_target"
_READER = ReaderMemo("_decisions_reader_answers")
"""A question's answers from one reader's batch read: its concern labels, its context and its requester's name."""


def _known_model(label: str) -> bool:
    """Whether ``label`` names a model this deployment has; evidence naming one it dropped resolves to nothing."""
    try:
        apps.get_model(label)
    except (LookupError, ValueError):
        return False
    return True


def _user(actor: Any, *, active: bool = True) -> Any:
    identity = actor_user_id(to_subject_ref(actor if actor is not None else current_actor()))
    if identity is None:
        raise PermissionDenied("An active user is required.")
    users = get_user_model().system_queryset().filter(pk=identity)
    user = (users.filter(is_active=True) if active else users).first()
    if user is None:
        raise PermissionDenied("An active user is required.")
    return user


class Decision(OwnerMixin, OptimisticLockMixin, AppendOnlyModel, AngeeDataModel, concrete=True):
    """An immutable question; answering records choices without applying them."""

    rebac_grantable = {"viewer": "share", "commenter": "share", "editor": "share", "manager": "share"}
    # An account merge hands its questions to the account kept (merge_contract);
    # who asked, who answered and who wrote are receipts.
    merge_contract_references = frozenset({"owner"})
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = {
        "owner": MergePolicy.MOVE,
        **dict.fromkeys(("requester", "answered_by", "created_by", "updated_by"), MergePolicy.KEEP),
    }

    sqid_prefix = "dcn_"
    kind = models.CharField(max_length=200)
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
    )
    assignees = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name="+")
    assigned_only = models.BooleanField(default=False, editable=False)
    proposal = models.JSONField()
    context = models.JSONField(default=dict)
    verdict = models.JSONField(null=True, blank=True)
    verdict_values = models.JSONField(null=True, blank=True)
    verdict_items = models.JSONField(null=True, blank=True)
    answered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
    )
    answered_at = models.DateTimeField(null=True, blank=True)
    answered_for = models.JSONField(null=True, blank=True)
    answer_evidence = models.JSONField(null=True, blank=True)
    answer_note = models.TextField(blank=True, default="")
    withdrawal_reason = models.TextField(blank=True, default="")
    superseded_by = models.OneToOneField(
        "decisions.Decision", on_delete=models.PROTECT, null=True, blank=True, related_name="+",
    )
    due_at = models.DateTimeField(null=True, blank=True)
    remind_after = models.DateTimeField(null=True, blank=True)
    reminded_at = models.DateTimeField(null=True, blank=True)
    objects = DecisionManager()
    _reader_concerns = ReaderBatch("concern_labels_for")
    _reader_contexts = ReaderBatch("contexts_for")
    _reader_proposals = ReaderBatch("proposals_for")
    _reader_requesters = ReaderBatch("requester_names_for")

    @classmethod
    def merge_contract(cls, reference: Any, rows: models.QuerySet[Any], *, survivor: models.Model) -> None:
        """Hand a merged account's questions to the account kept, as the question owner's write.

        Questions close their collection to generic edits; the kept account
        answers what stays open.
        """

        del reference
        cast("AppendOnlyQuerySet[Any]", rows).owner_update(
            owner=survivor, revision=F("revision") + 1, **auto_now_stamps(cls, timezone.now()),
        )

    def discard_dependents(self, *, actor: Any) -> None:
        """Cooperative owner hook inside an authorized, locked exact-discard transaction.

        Contributors remove their protected assignment or notice rows through their
        own persistence owners, then call ``super()``. Unrelated retained records
        remain protected by Django's collector; this hook grants no blanket bypass.
        """

    @classmethod
    def assignee_fields(cls) -> Mapping[str, tuple[str, ...]]:
        """Additional user M2Ms and the distinct immutable question kinds each owns.

        Contributors extend ``super().assignee_fields()``; kinds not claimed here
        retain the framework's ``assignees`` relation and its ordinary grants.
        """
        return {}

    @classmethod
    def prepare_request(cls, request: DecisionRequest, *, actor: Any) -> dict[str, Any]:
        """Validate contributor admission and return contributor-owned concrete create fields.

        Runs inside admission's transaction, before its system scope. Refusal rolls
        back the ask. Concerns are fresh rows re-read under the asker's standing
        admission permission. Framework constructor values and assignment M2Ms
        are reserved.
        """
        return {}

    @classmethod
    def assignee_scopes(cls) -> dict[str, models.Q]:
        """The disjoint kind scope of every assignment relation, including the default."""
        seen: set[str] = set()
        scopes: dict[str, models.Q] = {}
        for name, kinds in cls.assignee_fields().items():
            try:
                field = cls._meta.get_field(name)
            except FieldDoesNotExist as error:
                raise ImproperlyConfigured(f"Unknown decision assignment field: {name!r}.") from error
            if (
                name == "assignees" or name in scopes
                or not isinstance(kinds, tuple) or not kinds
                or any(not isinstance(kind, str) or not kind.strip() for kind in kinds)
                or len(set(kinds)) != len(kinds) or seen.intersection(kinds)
                or not isinstance(field, models.ManyToManyField)
                or field.related_model is not get_user_model()
            ):
                raise ImproperlyConfigured(
                    "Decision assignment fields must name distinct nonempty kinds and user relations."
                )
            scopes[name] = models.Q(kind__in=kinds)
            seen.update(kinds)
        return {"assignees": ~models.Q(kind__in=sorted(seen)), **scopes}

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        if not cls._meta.abstract:
            try:
                cls.assignee_scopes()
            except ImproperlyConfigured as error:
                errors.append(checks.Error(str(error), obj=cls, id="decisions.E004"))
        return errors

    @property
    def assigned_people(self) -> Any:
        """The retained assignment manager selected by this question's immutable kind."""
        for name, kinds in self.assignee_fields().items():
            if self.kind in kinds:
                return getattr(self, name)
        return self.assignees

    @classmethod
    def assignment_filter(cls, lookup: str, value: Any) -> models.Q:
        """Apply a native user-relation lookup to each kind's assignment owner."""
        condition = models.Q(pk__in=[])
        for name, scope in cls.assignee_scopes().items():
            condition |= scope & models.Q(**{name + lookup: value})
        return condition

    @classmethod
    def requester_querysets(cls) -> tuple[models.QuerySet, ...]:
        """Structural base-manager rows annotated with ``_decision_id``, in contribution order.

        These queries supply membership predicates, never the viewer's read.
        """
        return ()

    def requesting_records(self) -> Iterable[models.Model]:
        """Owner records retaining this question, contributed by asking capabilities."""
        for rows in type(self).requester_querysets():
            yield from rows.filter(_decision_id=self.pk).order_by("pk").distinct()

    def change_related_records(self) -> tuple[RecordRef, ...]:
        """Publish the question's retained concern identities and their inherited views with its verdict."""
        with system_context(reason="decisions.change_concerns"):
            links = self.records.model.system_queryset().filter(decision_id=self.pk).select_related("content_type")
            return record_view_refs(*(link.record_ref for link in links))

    class Meta:
        abstract = True
        rebac_resource_type = "decisions/decision"
        constraints = [models.CheckConstraint(
            condition=models.Q(verdict__isnull=True, verdict_values__isnull=True, verdict_items__isnull=True,
                               answered_by__isnull=True, answered_at__isnull=True, answered_for__isnull=True,
                               answer_evidence__isnull=True, answer_note="", withdrawal_reason="",
                               superseded_by__isnull=True)
            | (models.Q(verdict__isnull=False, answered_at__isnull=False)
               & (models.Q(verdict=[])
                  | models.Q(answered_by__isnull=False, superseded_by__isnull=True, withdrawal_reason=""))
               & (~models.Q(verdict=[])
                  | models.Q(verdict_values__isnull=True, verdict_items__isnull=True, answered_for__isnull=True,
                             answer_evidence__isnull=True, answer_note=""))),
            name="decisions_verdict_consistent",
        )]
        indexes = [models.Index(
            fields=("remind_after",),
            condition=models.Q(verdict__isnull=True, reminded_at__isnull=True, remind_after__isnull=False),
            name="decisions_reminder_due",
        )]

    @property
    def is_open(self) -> bool:
        """No verdict means the question is still open."""
        return self.verdict is None

    def asks_the_same(self, request: DecisionRequest) -> bool:
        """Whether this question asks exactly what ``request`` would, of the same people.

        The same kind, records, context and proposal.

        An asker that starts again reads it to keep a question it would ask
        unchanged, instead of withdrawing it and asking anew. When it is due and
        when it reminds are left out: an asker computes them from the time it
        asks. It reads structurally: who may read the question changes nothing
        it asks.
        """
        request = DecisionRequest.model_validate(request)
        if self.assigned_only != request.assigned_only:
            return False
        if self.assigned_only:
            requester = actor_user_id(to_subject_ref(request.requester)) if request.requester is not None else None
            if requester != self.requester_id:
                return False
        if (self.kind, self.proposal, self.context) != (
            request.kind, request.proposal.model_dump(mode="json"), request.context.model_dump(mode="json"),
        ):
            return False
        link = apps.get_model("decisions", "DecisionRecord")
        asked = {
            (lookups["content_type"].pk, str(lookups["object_id"]))
            for lookups in (generic_target(record).lookups(link, "record") for record in request.records)
        }
        held = {(content_type, str(object_id)) for content_type, object_id in link._base_manager.filter(
            decision_id=self.pk,
        ).values_list("content_type_id", "object_id")}
        people = {actor_user_id(to_subject_ref(person)) for person in request.assignees}
        manager = self.assigned_people
        through = manager.through
        return asked == held and people == set(
            through._base_manager.filter(**{manager.source_field_name: self.pk}).values_list(
                manager.target_field_name, flat=True,
            ),
        )

    @property
    def is_overdue(self) -> bool:
        """Open with a due instant that has passed, as ``DecisionQuerySet.overdue`` selects."""
        return self.is_open and self.due_at is not None and self.due_at < timezone.now()

    @property
    def kind_label(self) -> str:
        """How this question's kind reads: its declared label (``DecisionKind``), else its key in words."""

        declared = DecisionKind.declared(self.kind)
        return declared.label if declared is not None else capfirst(self.kind.replace("_", " ").replace("-", " "))

    @property
    def kind_description(self) -> str:
        """What this question's kind asks, in a short sentence its asker declared (``DecisionKind``); ``""`` else."""

        declared = DecisionKind.declared(self.kind)
        return declared.description if declared is not None else ""

    @property
    def verdict_label(self) -> str:
        """Read the chosen labels from this question's frozen alternatives."""
        if self.verdict is None:
            return ""
        if not self.verdict:
            return "Superseded" if self.superseded_by_id is not None else "Withdrawn"
        return "; ".join(alternative["label"] for alternative in self.proposal["alternatives"]
                         if alternative["key"] in self.verdict)

    def __str__(self) -> str:
        return self.kind_label

    def get_absolute_url(self) -> str:
        """The console path that opens this question, ``/decisions/<public id>``: the decisions fragment's record route.

        A path, as Django's convention has it; a link sent outside the app joins it to
        ``angee.base.origins.public_origin``.
        """
        return f"/decisions/{self.public_id}"

    @classmethod
    def concern_records_prefetch(cls, reader: Any) -> models.Prefetch:
        """Read a question list's concern labels for ``reader`` once, as a native prefetch hint.

        Each listed question's :meth:`concern_labels` then answers from that batch
        (:meth:`concern_labels_for`).
        """
        return models.Prefetch(
            "_reader_concerns", queryset=require_rebac_queryset(cls, actor=reader), to_attr="_reader_concerns_read",
        )

    @classmethod
    def reader_prefetches(cls, reader: Any) -> tuple[models.Prefetch, ...]:
        """Every per-reader hint a question list needs when it is read another way than through its fields.

        These are the answers ``DecisionType``'s concern and context fields read. A
        GraphQL field declares its own hint, so a selection pays only for what it
        selects; a list a caller reads itself (the record timeline, a mail) takes these
        so its rows' :meth:`concern_labels` and :meth:`context_for` answer from one
        batch each. A mail that names the requester adds
        :meth:`requester_names_prefetch`; a list that shows proposals adds
        :meth:`proposals_prefetch`.
        """
        return cls.concern_records_prefetch(reader), cls.contexts_prefetch(reader)

    @classmethod
    def requester_names_prefetch(cls, reader: Any) -> models.Prefetch:
        """Read a question list's :meth:`requester_name` for ``reader`` once, as a native prefetch hint."""
        return models.Prefetch(
            "_reader_requesters", queryset=require_rebac_queryset(cls, actor=reader), to_attr="_reader_requesters_read",
        )

    @staticmethod
    def _concern_links(reader: Any) -> models.QuerySet[Any]:
        """The concern links ``reader`` reads, in link order, each with its target as ``reader`` reads it."""
        link = apps.get_model("decisions", "DecisionRecord")
        return reader_queryset(link, reader).select_related("content_type").order_by("pk").prefetch_related(
            link.record_targets_prefetch(reader, to_attr=_CONCERN_TARGET),
        )

    def concern_labels(self, reader: Any) -> list[str]:
        """The labels of the records this question concerns that ``reader`` reads (an order number, a supplier).

        In link order. A record ``reader`` may not read, or whose read was revoked, is
        left out, and so is every record of a question ``reader`` may not read. A list
        read with :meth:`concern_records_prefetch` answers from that batch; otherwise
        this reads the row alone (:meth:`concern_labels_for`). The answer is kept per
        reader, so a row read once answers each reader from their own read; without a
        reader (REBAC's ambient scope) or under sudo nothing is kept and every call reads.
        """
        remembered = _READER.get(self, "concerns", reader)
        if remembered is not None:
            return list(cast(list[str], remembered))
        return type(self).concern_labels_for((self,), reader)[self.pk]

    @classmethod
    def concern_labels_for(cls, questions: Sequence[Self], reader: Any) -> dict[Any, list[str]]:
        """Each question's :meth:`concern_labels` for ``reader``, keyed by primary key.

        One read of the concern links ``reader`` reads for every listed question, and
        one read of their targets per referenced type (``record_targets_prefetch``).
        Each question remembers its labels for ``reader`` (a ``ReaderMemo``: never
        without a reader or under sudo).
        """
        labels: dict[Any, list[str]] = {question.pk: [] for question in questions}
        for link in cls._concern_links(reader).filter(decision_id__in=list(labels)):
            if (target := getattr(link, _CONCERN_TARGET)) is not None:
                labels[link.decision_id].append(str(target))
        for question in questions:
            _READER.remember(question, "concerns", reader, labels[question.pk])
        return labels

    def context_for(self, reader: Any) -> DecisionContext:
        """This question's context as ``reader`` is shown it: its reason, and the facts and references they may read.

        Never the stored context whole: a stored reference names a record by its label
        when it was asked, so a reference whose record ``reader`` may not read
        (``readable_evidence``) is left out, label and all, and so is a fact whose
        evidence names one, value and all, so a revoked read hides both. A reference
        or a fact's evidence naming a model this deployment no longer has is left out
        for every reader: no one can read that record, and one stale entry must not
        keep a question from being shown. Nothing else is left out, a fact with an
        empty value included, since a widget reads its ``row`` (a currency), which
        names no record, so a fact's evidence alone is read. The reason and the facts
        with no evidence are the question's own statements, shown as its other fields
        are: the caller reads this row in ``reader``'s scope, as every GraphQL path and
        every mail does. A list read with :meth:`contexts_prefetch` answers from that
        batch; otherwise this reads the row alone (:meth:`contexts_for`).
        """
        remembered = _READER.get(self, "context", reader)
        if remembered is not None:
            return cast(DecisionContext, remembered)
        return type(self).contexts_for((self,), reader)[self.pk]

    @classmethod
    def contexts_for(cls, questions: Sequence[Self], reader: Any) -> dict[Any, DecisionContext]:
        """Each question's :meth:`context_for` ``reader``, keyed by primary key, from one ``readable_evidence`` batch.

        Every listed question's references and fact evidence are read together, one
        read per referenced model whatever the number of questions. Each question
        remembers its answer for ``reader`` (a ``ReaderMemo``: never without a reader
        or under sudo), so its own :meth:`context_for` answers without another read.
        """
        stored = {question.pk: DecisionContext.model_validate(question.context) for question in questions}
        references = {
            pk: [reference for reference in context.references if _known_model(reference.model)]
            for pk, context in stored.items()
        }
        facts = {
            pk: [fact for fact in context.facts if all(_known_model(reference.model) for reference in fact.evidence)]
            for pk, context in stored.items()
        }
        readable = {
            reference.named_record
            for reference in readable_evidence([
                *(reference for listed in references.values() for reference in listed),
                *(reference for listed in facts.values() for fact in listed for reference in fact.evidence),
            ], reader)
        }
        shown = {
            pk: DecisionContext(
                reason=context.reason,
                facts=tuple(fact for fact in facts[pk] if all(ref.named_record in readable for ref in fact.evidence)),
                references=tuple(reference for reference in references[pk] if reference.named_record in readable),
            )
            for pk, context in stored.items()
        }
        for question in questions:
            _READER.remember(question, "context", reader, shown[question.pk])
        return shown

    @classmethod
    def contexts_prefetch(cls, reader: Any) -> models.Prefetch:
        """Read a question list's contexts for ``reader`` once, as a native prefetch hint (:meth:`contexts_for`)."""
        return models.Prefetch(
            "_reader_contexts", queryset=require_rebac_queryset(cls, actor=reader), to_attr="_reader_contexts_read",
        )

    def proposal_for(self, reader: Any) -> dict[str, Any]:
        """This question's proposal as ``reader`` is shown it: an offered item they may not read is its key alone.

        Never the stored proposal whole once an item names a record ``reader`` may not
        read (``readable_evidence``): such an item, its record, label, type and
        evidence are shown as ``{"key": <its key>}``, the identity the verdict keeps,
        so a revoked read hides what the item was. An item naming a model this
        deployment no longer has is shown so to every reader. Every other item, and
        a proposal whose items ``reader`` reads in full, is shown as stored. A list
        read with :meth:`proposals_prefetch` answers from that batch; otherwise this
        reads the row alone (:meth:`proposals_for`).
        """
        remembered = _READER.get(self, "proposal", reader)
        if remembered is not None:
            return cast(dict[str, Any], remembered)
        return type(self).proposals_for((self,), reader)[self.pk]

    @classmethod
    def proposals_for(cls, questions: Sequence[Self], reader: Any) -> dict[Any, dict[str, Any]]:
        """Each question's :meth:`proposal_for` ``reader``, keyed by primary key, from one ``readable_evidence`` batch.

        Each question remembers its answer for ``reader`` (a ``ReaderMemo``: never
        without a reader or under sudo).
        """
        stored = {question.pk: DecisionProposal.model_validate(question.proposal) for question in questions}
        readable = {
            reference.named_record
            for reference in readable_evidence(
                [reference for proposal in stored.values() for reference in proposal.records()], reader,
                ignore_missing_models=True,
            )
        }

        def shown(item: OfferedItem) -> bool:
            return all(reference.named_record in readable for reference in item.records())

        proposals: dict[Any, dict[str, Any]] = {}
        for question in questions:
            proposal = stored[question.pk]
            if all(shown(item) for alternative in proposal.alternatives for item in alternative.items):
                proposals[question.pk] = question.proposal
                continue
            written = proposal.model_dump(mode="json")
            for alternative, entry in zip(proposal.alternatives, written["alternatives"], strict=True):
                if alternative.items:
                    entry["items"] = [
                        item.model_dump(mode="json") if shown(item) else {"key": item.key} for item in alternative.items
                    ]
            proposals[question.pk] = written
        for question in questions:
            _READER.remember(question, "proposal", reader, proposals[question.pk])
        return proposals

    @classmethod
    def proposals_prefetch(cls, reader: Any) -> models.Prefetch:
        """Read a question list's proposals for ``reader`` once, as a native prefetch hint (:meth:`proposals_for`)."""
        return models.Prefetch(
            "_reader_proposals", queryset=require_rebac_queryset(cls, actor=reader), to_attr="_reader_proposals_read",
        )

    def facts_for(self, reader: Any) -> list[DecisionFact]:
        """The facts of this question's context ``reader`` is shown (:meth:`context_for`) that have a value.

        In stored order. A fact with an empty value (``None`` or ``""``) is left out, as
        the card leaves it out. As :meth:`concern_labels` returns labels, the
        caller slices and counts.
        """
        return [fact for fact in self.context_for(reader).facts if fact.value not in (None, "")]

    def requester_name(self, reader: Any) -> str:
        """The requester's name as ``reader`` reads that user, or ``""`` when there is none or ``reader`` may not.

        Read through ``reader``'s scope of users, as GraphQL's ``requester`` field
        reads it (``actor_scoped_to_one``). A list read with
        :meth:`requester_names_prefetch` answers from that batch; otherwise this reads the row alone
        (:meth:`requester_names_for`).
        """
        remembered = _READER.get(self, "requester", reader)
        if remembered is not None:
            return cast(str, remembered)
        return type(self).requester_names_for((self,), reader)[self.pk]

    @classmethod
    def requester_names_for(cls, questions: Sequence[Self], reader: Any) -> dict[Any, str]:
        """Each question's :meth:`requester_name` for ``reader``, keyed by primary key, from one read of users.

        Each question remembers its name for ``reader`` (a ``ReaderMemo``: never
        without a reader or under sudo).
        """
        wanted = {question.requester_id for question in questions if question.requester_id is not None}
        users = reader_queryset(get_user_model(), reader).filter(pk__in=wanted).in_bulk() if wanted else {}
        names = {
            question.pk: users[question.requester_id].get_full_name() if question.requester_id in users else ""
            for question in questions
        }
        for question in questions:
            _READER.remember(question, "requester", reader, names[question.pk])
        return names

    def withdraw(self, *, actor: Any, reason: str = "") -> Self:
        """An authorized asking owner withdraws this question in a named system context.

        ``reason`` is kept as ``withdrawal_reason``. Withdrawing a closed question
        changes nothing. Decisions cannot tell askers apart: any named system context
        is taken as the asking owner's.
        """
        if not is_sudo():
            raise PermissionDenied("Withdrawal requires the authorized asking owner's system context.")
        row, withdrawing, _closed = self._withdraw(actor=actor, reason=reason)
        return row.with_actor(withdrawing) if withdrawing is not None else row

    def replacement_request(
        self,
        *,
        due_at: datetime | None,
        remind_after: datetime | None,
        assignees: Sequence[Any] | None = None,
    ) -> DecisionRequest:
        """Ask this question again, for ``Decision.objects.supersede``; the asking owner's system context.

        Kind, concerned records, proposal, context and requester come from this question.
        ``due_at`` and ``remind_after`` are required and never copied, so a past reminder
        is not replayed. ``assignees`` defaults to this question's; an escalation names
        its own, typically from a ``decision_reminder_due`` receiver.
        """
        if not is_sudo():
            raise PermissionDenied("A replacement request requires the authorized asking owner's system context.")
        with system_context(reason="decisions.replacement_request"):
            links = self.records.model.system_queryset().filter(decision_id=self.pk).select_related("content_type")
            records = tuple(link.record for link in links.order_by("pk"))
            if any(record is None for record in records):
                raise ValidationError({"records": "A record this question concerns no longer exists."})
            return DecisionRequest(
                kind=self.kind,
                records=records,
                assignees=tuple(self.assigned_people.all().system_context(
                    reason="decisions.replacement_request",
                ).order_by("pk")) if assignees is None else tuple(assignees),
                assigned_only=self.assigned_only,
                requester=self.requester,
                proposal=DecisionProposal.model_validate(self.proposal),
                context=DecisionContext.model_validate(self.context),
                due_at=due_at,
                remind_after=remind_after,
            )

    def _withdraw(self, *, actor: Any, reason: str, superseded_by: Any = None) -> tuple[Self, Any, bool]:
        """Close this question with an empty verdict if it is still open; callers hold the asker's system context."""
        # Cleanup must still close a retired principal's retained questions.
        actor = actor if actor is not None else current_actor()
        withdrawing = _user(actor, active=False) if actor is not None else None
        rows = type(self).objects
        with transaction.atomic(), system_context(reason="decisions.withdraw"):
            row = rows.filter(pk=self.pk).lock_if_supported().get()
            closed = row.is_open and bool(
                rows.filter(pk=self.pk).open().owner_update(
                    verdict=[],
                    answered_by=withdrawing,
                    answered_at=Now(),
                    withdrawal_reason=reason.strip(),
                    superseded_by=superseded_by,
                    revision=F("revision") + 1,
                    updated_at=Now(),
                )
            )
            if closed:
                row.refresh_from_db()
                publish_change(row, action="update", update_fields=None)
                decision_answered.send(sender=type(row), decision=row)
        return row, withdrawing, closed

    def remind(self) -> bool:
        """Stamp this open question's one reminder and announce it; True when this call did both.

        ``reminded_at`` is written once, so a repeated or concurrent reminder, or one on
        a closed question, writes and sends nothing. The revision stays: a reminder
        changes no answer. The stamp is decisions' own named system work, so callers need
        no elevation of their own. ``decision_reminder_due`` fires inside the
        transaction but outside that system context: a receiver error rolls the stamp
        back, and receivers carry no authority from decisions.
        """
        rows = type(self).objects
        with transaction.atomic():
            with system_context(reason="decisions.remind"):
                row = rows.filter(pk=self.pk).lock_if_supported().get()
                stamped = row.is_open and row.reminded_at is None and bool(
                    rows.filter(pk=self.pk, reminded_at__isnull=True).open().owner_update(
                        reminded_at=Now(), updated_at=Now(),
                    )
                )
                if stamped:
                    row.refresh_from_db()
                    publish_change(row, action="update", update_fields=None)
            if stamped:
                decision_reminder_due.send(sender=type(row), decision=row)
        return stamped

    def decide(
        self,
        *,
        actor: Any,
        chosen: Sequence[str],
        revision: int | None = None,
        values: object = None,
        items: object = None,
        on_behalf_of: object = None,
        evidence: object = (),
        note: str = "",
    ) -> Self:
        """Record one final verdict on this question. Proposal actions belong to the asker.

        ``values`` maps a concern's public id, or the key of a record a chosen alternative
        ``creates``, to its field values; it is validated here.
        ``items`` maps each chosen alternative that offers items to the keys of those
        the answerer selects, none included (``DecisionProposal.choose``); it is kept
        as ``verdict_items``. The answerer must read every record a selected item names
        (``OfferedItem.records``), or the answer is refused with
        ``ReferenceAdmissionDenied``: an item they may not read cannot be selected.
        ``on_behalf_of`` names the record the answer is given for, any model, and
        ``evidence`` the records that show how it was obtained; each is an
        ``EvidenceReference`` (model, public id, optional pointer) and nothing more.
        Every participant (the answerer, requester and active assignees) must read each
        record, as asking requires of the question's context, and the stored
        ``answered_for`` and ``answer_evidence`` are rebuilt from the resolved records,
        so no caller-written label is kept. ``note`` is the answerer's own account,
        stored as ``answer_note``. ``answered_by`` stays the actor, whose ``write``
        permission still decides.
        """
        answering = _user(actor)
        errors: dict[str, str] = {}
        represented: EvidenceReference | None = None
        cited: tuple[EvidenceReference, ...] = ()
        try:
            represented = TypeAdapter(EvidenceReference | None).validate_python(on_behalf_of)
        except ValueError as error:
            errors["on_behalf_of"] = str(error)
        try:
            cited = TypeAdapter(tuple[EvidenceReference, ...]).validate_python(evidence)
        except ValueError as error:
            errors["evidence"] = str(error)
        if not isinstance(note, str):
            errors["note"] = "Write the note as text."
        if errors:
            raise ValidationError(errors)
        rows = type(self).objects
        with transaction.atomic():
            with system_context(reason="decisions.decide"):
                row = rows.filter(pk=self.pk).lock_if_supported().get()
                row.require_access("write", answering)
                if revision is not None:
                    row.require_revision(revision)
                if not row.is_open:
                    raise ValidationError({"revision": "The decision has changed; reload it."})
                if row.assigned_only and not rows.put_to(answering).filter(pk=row.pk).exists():
                    raise PermissionDenied("This question is not addressed to an active person who may answer it.")
                answered_for, answer_evidence = row._resolved_answer_references(represented, cited, answering)
                try:
                    validated = TypeAdapter(dict[str, dict[str, JsonValue]]).validate_python(
                        {} if values is None else values
                    )
                    selection = TypeAdapter(dict[str, list[str]]).validate_python({} if items is None else items)
                    links = {link.record_public_id: link for link in row.records.with_actor(answering).all()}
                    selected = DecisionProposal.model_validate(row.proposal).choose(
                        chosen,
                        values=validated,
                        items=selection,
                        record_models={
                            identity: model
                            for identity, link in links.items()
                            if identity in validated and (model := link.content_type.model_class()) is not None
                        },
                    )
                except ValueError as error:
                    raise ValidationError({"chosen": str(error)}) from error
                # A chosen field the answer leaves out takes the value its answerer was offered to start from.
                validated = DecisionProposal.answered(selected, validated)
                if named := [reference for alternative in selected for item in alternative.items
                             for reference in item.records()]:
                    readable_records(named, (answering,))
                try:
                    for alternative in selected:
                        for identity, actions in alternative.actions.items():
                            if identity not in validated:
                                continue
                            record = row.action_record(links.get(identity), actions, actor=answering)
                            with actor_context(answering):
                                actions.resolve(record, context={"actor": answering}, values=validated[identity])
                        # A record the answer would create: its values decode as its owner's create would take them.
                        for key, actions in alternative.creates.items():
                            if key not in validated:
                                continue
                            with actor_context(answering):
                                actions.resolve(
                                    actions.new_record(), context={"actor": answering}, values=validated[key],
                                )
                except (ValueError, ObjectDoesNotExist) as error:
                    raise ValidationError({"values": str(error)}) from error
                row.validate_verdict(selected, actor=answering)
                if (
                    not rows.filter(pk=self.pk, revision=row.revision)
                    .open()
                    .owner_update(
                        verdict=[alternative.key for alternative in selected],
                        answered_by=answering,
                        answered_at=Now(),
                        verdict_values=validated or None,
                        verdict_items={
                            alternative.key: [item.key for item in alternative.items]
                            for alternative in selected if alternative.key in selection
                        } or None,
                        answered_for=answered_for,
                        answer_evidence=answer_evidence,
                        answer_note=note.strip(),
                        revision=F("revision") + 1,
                        updated_at=Now(),
                    )
                ):
                    raise ValidationError({"revision": "The decision has changed; reload it."})
                row.refresh_from_db()
                publish_change(row, action="update", update_fields=None)
            answered = row.with_actor(answering)
            with actor_context(answering):
                decision_answered.send(sender=type(row), decision=answered)
        return answered

    def _resolved_answer_references(
        self, represented: EvidenceReference | None, cited: tuple[EvidenceReference, ...], answering: Any,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
        """Admit the answer's records for every participant and rebuild their references from those records."""
        references = (*((represented,) if represented is not None else ()), *cited)
        if not references:
            return None, None
        readable_records(references, self._participants(answering))
        rebuilt = [
            DecisionRecordReference.of(record, pointer=reference.pointer).model_dump(mode="json")
            for reference, record in readable_evidence_records(references, answering)
        ]
        if len(rebuilt) != len(references):
            raise PermissionDenied("The answerer must read every referenced record.")
        if represented is None:
            return None, rebuilt
        return rebuilt[0], rebuilt[1:] or None

    def readable_answered_for(self, reader: Any) -> dict[str, Any] | None:
        """The represented record's reference when ``reader`` may read that record, else None.

        A reference naming a model this deployment no longer has names a record no one
        reads, so it is None for every reader.
        """
        if self.answered_for is None:
            return None
        reference = DecisionRecordReference.model_validate(self.answered_for)
        return self.answered_for if _known_model(reference.model) and readable_evidence([reference], reader) else None

    def readable_answer_evidence(self, reader: Any) -> list[dict[str, Any]]:
        """The answer's evidence references whose records ``reader`` may read, in stored order.

        One naming a model this deployment no longer has is left out for every reader.
        """
        references = [DecisionRecordReference.model_validate(item) for item in self.answer_evidence or ()]
        known = [reference for reference in references if _known_model(reference.model)]
        return [reference.model_dump(mode="json") for reference in readable_evidence(known, reader)]

    def _participants(self, answering: Any) -> tuple[Any, ...]:
        """Read the answerer, active requester and currently eligible addressed participants."""
        assignees: Iterable[Any]
        if self.assigned_only:
            people = type(self).system_queryset().filter(pk=self.pk).deciders()[self.pk]
            assignees = (person.pk for person in people)
        else:
            assignees = self.assigned_people.all().system_context(
                reason="decisions.answer_participants",
            ).values_list("pk", flat=True)
        named = {pk for pk in (self.requester_id, *assignees) if pk is not None and pk != answering.pk}
        return (answering, *get_user_model().system_queryset().filter(pk__in=named, is_active=True).order_by("pk"))

    def validate_verdict(self, chosen: tuple[Any, ...], *, actor: Any) -> None:
        """Allow composed policy to refuse an answer before its verdict is retained."""

    def action_record(self, link: Any, actions: Any, *, actor: Any) -> AngeeModel:
        """Return the record one chosen action changes, which ``actor`` must be able to write.

        ``link`` is this decision's concern link for the action's record, as the
        actor reads it, or ``None``. Raises ``ValueError`` when the record is
        missing or hidden from the actor, its ``DoesNotExist`` when the actor
        cannot select it for a write, and ``PermissionDenied`` when they may
        not write it.
        """

        reference = link.record if link is not None else None
        if reference is None:
            raise ValueError("The record for a chosen action is missing or inaccessible.")
        record = require_rebac_queryset(actions.target_model(reference), actor=actor).for_write().get(pk=reference.pk)
        assert isinstance(record, AngeeModel)
        record.require_access("write", actor)
        return record


class DecisionRecord(DerivedFrom, concrete=True):
    """A concern link: decision, canonical content type and object id, with no payload."""

    system_written = ('create', 'update', 'delete')
    system_write_reasons = (
        "decisions.ask",
        "decisions.decide",
        "decisions.withdraw",
        "decisions.supersede",
        "merge",
    )

    sqid_prefix = "dcr_"
    decision = models.ForeignKey("decisions.Decision", on_delete=models.CASCADE, related_name="records")
    objects = DecisionRecordManager()

    class Meta:
        abstract = True
        rebac_resource_type = "decisions/record"
        constraints = [
            models.UniqueConstraint(fields=("decision", "content_type", "object_id"), name="decisions_record_unique")
        ]
        indexes = [models.Index(fields=("content_type", "object_id"), name="decisions_record_target")]
