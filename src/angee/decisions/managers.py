"""Question admission and the decision selections."""

import logging
from collections.abc import Collection, Sequence
from datetime import datetime
from graphlib import TopologicalSorter
from typing import TYPE_CHECKING, Any, Self

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import BooleanField, Exists, ExpressionWrapper, OuterRef, Q, Value
from django.db.models.functions import Now
from rebac import (
    check_permission,
    generic_target,
    system_context,
    to_object_ref,
    to_subject_ref,
    user_subject_type,
)
from rebac.actors import is_sudo
from rebac.backends import backend

from angee.base.changes import mute_changes, publish_change
from angee.base.managers import AngeeManager
from angee.base.models.append_only import AppendOnlyQuerySet
from angee.base.models.identity import actor_user_id, public_id_of
from angee.base.querysets import AngeeQuerySet, reader_queryset
from angee.base.fields.relations import generic_pointer_model
from angee.decisions.contracts import DecisionProposal, DecisionRecordReference, DecisionRequest
from angee.decisions.signals import decision_asked
from angee.iam.roles import platform_admin_role, subject_has_role
from angee.provenance.evidence import readable_records

if TYPE_CHECKING:
    from angee.decisions.models import Decision

logger = logging.getLogger(__name__)


class DecisionQuerySet[T: Decision](AppendOnlyQuerySet[T], AngeeQuerySet[T]):
    def open_expression(self) -> ExpressionWrapper:
        return ExpressionWrapper(Q(verdict__isnull=True), output_field=BooleanField())

    def open(self) -> Any:
        return self.filter(verdict__isnull=True)

    def overdue_expression(self) -> ExpressionWrapper:
        """Open with a due instant that has passed; derived when read, never stored. False when undated."""
        return ExpressionWrapper(
            Q(verdict__isnull=True, due_at__isnull=False, due_at__lt=Now()), output_field=BooleanField(),
        )

    def overdue(self) -> Any:
        return self.filter(self.overdue_expression())

    def waiting_on(self, actor: Any) -> Any:
        """Open questions this actor may act on, assigned to them or unassigned."""

        identity = actor_user_id(to_subject_ref(actor)) if actor is not None else None
        if identity is None:
            return self.none()
        return self.with_actor(actor).with_action("write").open().filter(
            self.model.assignment_filter("", identity) | self.model.assignment_filter("__isnull", True),
        )

    def deciders(self) -> dict[Any, list[Any]]:
        """The active people each of these questions can be put to, keyed by primary key: who may read and answer it.

        Addressed questions start with their retained assignees and check each active
        person's current ``write`` and ``read`` permissions. Other questions use REBAC's
        reverse lookups, including any eligible owner or administrator. Service users
        and inactive accounts are excluded in both modes. Each list is in primary-key
        order. :meth:`put_to` reads the same rule from the person's side for open
        questions in bulk.
        """

        with system_context(reason="decisions.deciders"):
            decisions = tuple(self.only("pk", "kind", "assigned_only").order_by("pk"))
            addressed = {decision.pk: decision for decision in decisions if decision.assigned_only}
            holders = {
                decision.pk: (
                    set() if decision.assigned_only else _holders(decision, "write") & _holders(decision, "read")
                )
                for decision in decisions
            }
            for field, scope in self.model.assignee_scopes().items():
                names = self.model._base_manager.filter(scope, pk__in=addressed, **{field + "__isnull": False})
                for pk, person in names.values_list("pk", field):
                    holders[pk].add(person)
            people = _active_people(holders)
            for pk, decision in addressed.items():
                people[pk] = [person for person in people[pk]
                              if check_permission("write", decision, actor=person).allowed
                              and check_permission("read", decision, actor=person).allowed]
            return people

    def administrators(self) -> dict[Any, list[Any]]:
        """The platform administrators among each of these questions' :meth:`deciders`, keyed by primary key.

        Deciders who are platform administrators, so an administrator is never put a
        question they cannot answer: ``write`` takes an owner's ``owner_managed`` off the
        administrator arm (intake's access questions), and then the question is none of
        theirs. :meth:`for_administrator` is the same rule read from the person's side.
        Each decider is judged by :func:`_is_platform_admin`, once per call.
        """

        deciders = self.deciders()
        judged: dict[Any, bool] = {}
        for people in deciders.values():
            for person in people:
                if person.pk not in judged:
                    judged[person.pk] = _is_platform_admin(person)
        return {pk: [person for person in people if judged[person.pk]] for pk, people in deciders.items()}

    def for_administrator(self, person: Any) -> Any:
        """The open questions here put to ``person`` as an administrator: :meth:`put_to`, if they are one.

        :meth:`administrators` read from the person's side: ``person`` is among a
        question's administrators exactly when the question is in
        ``for_administrator(person)``, so anyone but a platform administrator among the
        question's deciders is put none.
        """

        if person is None:
            return self.none()
        if not _is_platform_admin(person):
            return self.with_actor(person).none()
        return self.put_to(person)

    def put_to(self, person: Any) -> Any:
        """The open questions here that can be put to ``person``: those they hold both ``write`` and ``read`` on.

        :meth:`deciders` read from the person's side, the same rule: ``person`` is one of
        a question's deciders exactly when the question is in ``put_to(person)``, so a
        service user, an inactive account or no person at all is put no question. Unlike
        :meth:`waiting_on` it restricts assignment only for explicitly addressed
        questions. Rows come back in ``person``'s ``write`` scope, filtered by their
        ``read`` scope, in a few statements for all open questions.
        """

        identity = actor_user_id(to_subject_ref(person)) if person is not None else None
        if identity is None:
            return self.none()
        rows = self.with_actor(person)
        if identity not in _active_people_among({identity}):
            return rows.none()
        assigned = self.model._base_manager.filter(self.model.assignment_filter("", identity), pk=OuterRef("pk"))
        return rows.with_action("write").open().filter(
            Q(assigned_only=False) | Q(Exists(assigned)),
            pk__in=self.model.objects.with_actor(person).values("pk"),
        )

    def open_for(self, *records: Any) -> Any:
        return self.open().for_records(*records)

    def held_by_requesting_records_filter(self) -> Q:
        """A requesting record retains the question, such as a workflow step's: one correlated EXISTS per contributor.

        That asker owns the lifecycle of the questions it retains.
        """

        held = Q(pk__in=[])
        for rows in self.model.requester_querysets():
            held |= Q(Exists(rows.filter(_decision_id=OuterRef("pk")).order_by()))
        return held

    def for_records(self, *records: Any) -> Any:
        """Select decisions retaining any of the supplied canonical records."""

        return self.filter(self.for_records_filter(*records))

    @staticmethod
    def for_records_filter(*records: Any) -> Q:
        """Structural concern membership, independent of the decision's read policy."""

        link = apps.get_model("decisions", "DecisionRecord")
        concerns = Q(pk__in=[])
        for record in records:
            concerns |= link.record_filter(record)
        return Q(pk__in=link._base_manager.filter(concerns).order_by().values("decision_id"))

    def attention_expression(self, queryset: Any) -> Exists:
        model = generic_pointer_model(queryset.model)
        # Attention belongs to the readable record, regardless of who can answer
        # or read the question. Only the boolean crosses that permission boundary.
        return Exists(
            self.model.system_queryset()
            .open()
            .filter(
                records__content_type__app_label=model._meta.app_label,
                records__content_type__model=model._meta.model_name,
                records__object_id=OuterRef("pk"),
            )
        )


    def waiting_expression(self, queryset: Any, actor: Any) -> Any:
        """Whether an open question about the row is one ``actor`` may answer.

        A reader's own queue across any record list: :meth:`waiting_on`, an open
        question put to them or to nobody in particular that they may act on.
        Unlike :meth:`attention_expression` it is the reader's, not the record's;
        without a reader no row waits on anyone.
        """

        if actor is None:
            return Value(False)
        model = generic_pointer_model(queryset.model)
        mine = self.waiting_on(actor).filter(
            records__content_type__app_label=model._meta.app_label,
            records__content_type__model=model._meta.model_name,
            records__object_id=OuterRef("pk"),
        )
        # Scoped now: a lazily scoped queryset embedded as a subquery would compile without the reader's scope.
        return Exists(mine.scoped())


def _holders(decision: Any, action: str) -> set[Any]:
    """The user ids REBAC's reverse lookup finds holding ``action`` on ``decision``; the caller is system work."""

    return {
        identity for subject in backend().lookup_subjects(
            resource=to_object_ref(decision), action=action, subject_type=user_subject_type(),
        )
        if (identity := actor_user_id(subject)) is not None
    }


def _active_people_among(identities: set[Any]) -> dict[Any, Any]:
    """The active people (``active_people``) among ``identities``, by primary key: the one spelling of who counts."""

    return get_user_model().system_queryset().active_people().filter(pk__in=identities).in_bulk()


def _active_people(holders: dict[Any, set[Any]]) -> dict[Any, list[Any]]:
    """Each question's holders who are active people, in primary-key order."""

    people = _active_people_among(set().union(*holders.values()))
    return {pk: [people[identity] for identity in sorted(ids) if identity in people] for pk, ids in holders.items()}


def _is_platform_admin(person: Any) -> bool:
    """Whether ``person`` reaches IAM's platform-admin role.

    Composes IAM's ``platform_admin_role`` and ``subject_has_role``, since IAM's
    ``is_platform_admin`` reads the ambient actor rather than its argument. This waits
    for IAM's lane, which makes ``is_platform_admin(user)`` read its argument and adds
    ``platform_admin_holders()``.
    """

    role = platform_admin_role()
    return role is not None and subject_has_role(to_subject_ref(person), role)


_DecisionManagerBase = AngeeManager.from_queryset(DecisionQuerySet)


class DecisionManager[T: Decision](_DecisionManagerBase[T]):
    def discard_exact(self, decision_ids: Collection[int], *, actor: Any) -> int:
        """Withdraw and discard an exact, managed set through its contributed teardown hooks.

        Concern rows cascade from their question. Outside requesters, protected
        receipts and partial supersession chains refuse the entire transaction.
        Addons remove only their owned dependents in ``discard_dependents``.
        """
        if actor is None:
            raise PermissionDenied("Discarding decisions requires an explicit managing actor.")
        expected = frozenset(decision_ids)
        with transaction.atomic(), system_context(reason="decisions.discard"):
            decisions = list(self.filter(pk__in=expected).order_by("pk").lock_if_supported())
            if {decision.pk for decision in decisions} != expected:
                raise ValidationError("The admitted decisions changed.")
            for decision in decisions:
                decision.require_access("manage", actor)
            if (self.filter(superseded_by_id__in=expected).exclude(pk__in=expected).exists()
                    or any(row.superseded_by_id is not None and row.superseded_by_id not in expected
                           for row in decisions)):
                raise ValidationError("A superseded question lies outside the admitted decisions.")
            before: dict[int, set[int]] = {pk: set() for pk in sorted(expected)}
            for decision in decisions:
                if decision.superseded_by_id is not None:
                    before[decision.superseded_by_id].add(decision.pk)
                decision.withdraw(actor=actor, reason="Exact managed discard.")
                decision.discard_dependents(actor=actor)
            ordered = TopologicalSorter({pk: sorted(dependencies) for pk, dependencies in before.items()})
            for pk in ordered.static_order():
                self.filter(pk=pk).owner_delete()
        return len(expected)

    def remind_due(self, *, now: datetime, limit: int = 200) -> int:
        """Remind up to ``limit`` open questions whose ``remind_after`` has passed; return how many were sent.

        Rows another sweep holds are skipped, and each reminder runs in its own
        savepoint, so one failing receiver neither starves nor rolls back the others;
        its question stays unreminded for the next sweep. A question a requesting record
        retains keeps its asker's own timing (a workflow step asks it again).
        """
        if not 1 <= limit <= 1000:
            raise ValueError("Reminder limit must be between 1 and 1000.")
        rows = self.model.system_queryset()
        due = (
            rows.open()
            .filter(remind_after__lte=now, reminded_at__isnull=True)
            .exclude(rows.held_by_requesting_records_filter())
            .lock_if_supported(skip_locked=True)
            .only("pk")
            .order_by("pk")
        )
        reminded = 0
        with transaction.atomic():
            for decision in due[:limit]:
                try:
                    with transaction.atomic():
                        reminded += decision.remind()
                except Exception as error:
                    logger.warning("Reminder for decision %s failed (%s).", decision.pk, type(error).__name__)
        return reminded

    def ask(
        self, request: DecisionRequest, *, actor: Any, evidence_readers: Sequence[Any] = (),
        ownerless: bool = False,
    ) -> Any:
        """Admit one question after checking its participants' standing read access.

        ``ownerless`` composes the native ownership choice for questions raised
        by another lifecycle: its actor gains no implicit answer authority.

        Named system work may supply evidence readers for an actorless question
        without a requester or assignees. These readers prove standing access
        at admission and acquire no role or attribution on the question.

        ``decision_asked`` fires once the question is admitted, inside this transaction
        and outside decisions' own system context; a refused ask sends nothing.
        """
        request = DecisionRequest.model_validate(request)
        if actor is None and not is_sudo():
            raise PermissionDenied("Actorless admission requires a named system context.")
        if evidence_readers and (actor is not None or request.requester is not None or request.assignees):
            raise PermissionDenied("Evidence readers are for actorless questions without a requester or assignees.")
        supplied = (
            *((actor,) if actor is not None else ()),
            *((request.requester,) if request.requester is not None else ()),
            *request.assignees,
            *evidence_readers,
        )
        ids = [identity for person in supplied if (identity := actor_user_id(to_subject_ref(person))) is not None]
        if len(ids) != len(supplied):
            raise PermissionDenied("An active user is required.")
        users = get_user_model().system_queryset().filter(pk__in=ids, is_active=True).in_bulk()
        if any(identity not in users for identity in ids):
            raise PermissionDenied("An active user is required.")
        asking = users[actor_user_id(to_subject_ref(actor))] if actor is not None else None
        assignees = tuple(users[actor_user_id(to_subject_ref(person))] for person in request.assignees)
        requester = users[actor_user_id(to_subject_ref(request.requester))] if request.requester is not None else None
        fresh = readable_records(
            [DecisionRecordReference(model=record._meta.label, id=public_id_of(record)) for record in request.records],
            (asking,) if asking is not None else tuple(users[identity] for identity in ids),
            reference=asking is not None, role="asking",
        )
        fresh_by_key = {(type(row), row.pk): row for row in fresh}
        request = request.model_copy(update={
            "records": tuple(fresh_by_key[(type(row), row.pk)] for row in request.records),
        })
        related_records: list[Any] = []
        try:
            DecisionProposal.model_validate(
                request.proposal.model_dump(mode="json"),
                context={
                    "records": request.records, "actor": actor, "related_records": related_records,
                    "reference": asking is not None,
                },
            )
        except ValueError as error:
            raise ValidationError({"proposal": str(error)}) from error
        references = (
            *request.context.records(),
            *(
                DecisionRecordReference(model=record._meta.label, id=public_id_of(record))
                for record in (*request.records, *related_records)
            ),
        )
        if asking is not None:
            readable_records(references, (asking,), reference=True, role="asking")
        readers = (*((requester,) if requester is not None else ()), *assignees, *evidence_readers)
        if readers:
            readable_records(references, readers, role="asking")
        targets = {generic_target(record) for record in request.records}
        with transaction.atomic():
            prepared = self.model.prepare_request(request, actor=actor)
            values = dict(
                kind=request.kind,
                requester=requester,
                assigned_only=request.assigned_only,
                proposal=request.proposal.model_dump(mode="json"),
                context=request.context.model_dump(mode="json"),
                due_at=request.due_at,
                remind_after=request.remind_after,
            )
            concrete = {
                name: field for field in self.model._meta.concrete_fields for name in (field.name, field.attname)
            }
            contributed = dict(self.model.__dict__.get("compose_contributed_field_origins", ()))
            reserved = {concrete[name].attname for name in values}
            supplied_fields: set[str] = set()
            for name in prepared:
                field = concrete.get(name)
                if (field is None or field.name not in contributed
                        or field.attname in reserved or field.attname in supplied_fields):
                    raise ImproperlyConfigured(
                        "Decision.prepare_request() may only supply distinct contributor-owned concrete fields: "
                        f"{name!r}."
                    )
                supplied_fields.add(field.attname)
            with system_context(reason="decisions.ask"):
                # Capture admission only after its immutable concern links exist.
                with mute_changes():
                    decision = self.model(**values, **prepared)
                    decision.save(ownerless=ownerless, using=self.db)
                decision.assigned_people.set(assignees)
                link = apps.get_model("decisions", "DecisionRecord")
                link.objects.bulk_create(
                    [
                        link(decision=decision, **target.lookups(link, "record"))
                        for target in sorted(targets, key=lambda target: (target.content_type.pk, target.object_id))
                    ]
                )
                if assignees and not any(
                    check_permission("write", decision, actor=person).allowed for person in assignees
                ):
                    raise ValidationError({"assignees": "At least one assignee must be allowed to answer."})
                publish_change(decision, action="create", update_fields=None)
            asked = decision.with_actor(asking) if asking is not None else decision
            decision_asked.send(sender=type(decision), decision=asked)
        return asked

    def supersede(
        self, decision: Any, request: DecisionRequest, *, actor: Any, reason: str,
        evidence_readers: Sequence[Any] = (), held_by: Any = None,
    ) -> Any:
        """Replace one open question with ``request`` in one transaction; the asking owner's system context.

        The replaced question closes withdrawn by ``actor`` with ``reason`` and links
        its replacement as ``superseded_by``, so one question stays open and a stale
        answer to the old one meets the revision refusal. A question a requesting record
        retains (a workflow step's) belongs to that asker: it is replaced only when
        ``held_by`` names that asker as its one requesting record (``requesting_records``),
        and refused otherwise. Escalation is a supersede naming the escalation's
        assignees; no question changes in place. Evidence readers, if supplied, apply
        only to the replacement's admission.
        """
        if not is_sudo():
            raise PermissionDenied("Superseding requires the authorized asking owner's system context.")
        if not reason.strip():
            raise ValidationError({"reason": "Name the reason the question is replaced."})
        with transaction.atomic(), system_context(reason="decisions.supersede"):
            rows = self.filter(pk=decision.pk)
            row = rows.lock_if_supported().get()
            if not row.is_open:
                raise ValidationError({"revision": "The decision has changed; reload it."})
            holders = set(row.requesting_records())
            if holders and holders != {held_by}:
                raise ValidationError({"decision": "Its requesting owner retains this question; replace it there."})
            replacement = self.ask(
                request, actor=actor, evidence_readers=evidence_readers, ownerless=row.owner_id is None,
            )
            _row, _withdrawing, closed = row._withdraw(actor=actor, reason=reason, superseded_by=replacement)
            if not closed:
                raise ValidationError({"revision": "The decision has changed; reload it."})
        return replacement


class DecisionRecordQuerySet(AppendOnlyQuerySet[Any], AngeeQuerySet):
    """Concern links are authored once with their decision."""

    def with_targets(self, reader: Any, *, to_attr: str) -> Self:
        """Read links in record order, resolving readable targets once per referenced model."""
        return reader_queryset(self, reader).select_related("content_type").order_by("pk").prefetch_related(
            self.model.record_targets_prefetch(reader, to_attr=to_attr),
        )


DecisionRecordManager = AngeeManager.from_queryset(DecisionRecordQuerySet)
