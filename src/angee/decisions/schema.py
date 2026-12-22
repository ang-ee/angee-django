"""Readable questions and their sole verdict mutation."""

from __future__ import annotations

from functools import partial
from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import models
from rebac import generic_target
from rebac.graphql.strawberry_django import optimize
from strawberry import auto
from strawberry.scalars import JSON
from strawberry_django.auth.utils import get_current_user
from strawberry_django_hasura.filtering import comparison_to_q

from angee.base.pagination import clamp_page_size
from angee.graphql.actions import ActionResult, action_guard, authorized_permission_target
from angee.graphql.capabilities import permission_expression, permissions_field
from angee.graphql.data.hasura import (
    declared_hasura_resource_fields,
    hasura_model_resource,
    public_pk_decoder,
    with_filter_aliases,
)
from angee.graphql.ids import PublicID, require_instance_for_id
from angee.graphql.node import AngeeNode
from angee.graphql.related_counts import RelatedCount
from angee.graphql.relations import (
    RECORD_REFERENCE_READ,
    RecordReferenceNode,
    actor_scoped_to_many,
    actor_scoped_to_one,
    readable_record_references,
)
from angee.graphql.subscriptions import changes
from angee.iam.schema import UserType

Decision = apps.get_model("decisions", "Decision")
DecisionRecord = apps.get_model("decisions", "DecisionRecord")

def _concern_records(info: strawberry.Info) -> models.Prefetch:
    """The reader's batch of readable concern links and targets (``Decision.concern_records_prefetch``)."""

    return Decision.concern_records_prefetch(get_current_user(info))


def _contexts(info: strawberry.Info) -> models.Prefetch:
    """The reader's batch of the listed questions' contexts (``Decision.contexts_prefetch``)."""

    return Decision.contexts_prefetch(get_current_user(info))


def _proposals(info: strawberry.Info) -> models.Prefetch:
    """The reader's batch of the listed questions' proposals (``Decision.proposals_prefetch``)."""

    return Decision.proposals_prefetch(get_current_user(info))


def _assigned_people(field: str, info: strawberry.Info) -> models.Prefetch:
    users = get_user_model().objects.with_actor(get_current_user(info))
    return models.Prefetch(field, queryset=optimize(users, info))


def _assignment_predicate(comparison: Any) -> models.Q:
    """Keep native relation operators and public identities on each kind's assignment field."""
    condition = models.Q(pk__in=[])
    for field, scope in Decision.assignee_scopes().items():
        condition |= scope & comparison_to_q(field, comparison, decode=public_pk_decoder(get_user_model()))
    return condition


@strawberry_django.type(DecisionRecord)
class DecisionRecordType(RecordReferenceNode):
    decision: DecisionType = actor_scoped_to_one("decision")
    record_model: str | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_model, only=["content_type_id", "object_id"],
        annotate=RECORD_REFERENCE_READ,
    )
    record_id: PublicID | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_id, only=["content_type_id", "object_id"],
        annotate=RECORD_REFERENCE_READ,
    )


@strawberry_django.type(Decision)
class DecisionType(AngeeNode):
    @classmethod
    def get_queryset(cls, queryset: models.QuerySet, info: strawberry.Info) -> models.QuerySet:
        return with_filter_aliases(queryset)

    kind: auto
    kind_label: str = strawberry_django.field(only=["kind"])
    kind_description: str = strawberry_django.field(only=["kind"])
    requester: UserType | None = actor_scoped_to_one("requester")
    records: list[DecisionRecordType] = actor_scoped_to_many("records")
    verdict: JSON | None
    verdict_values: JSON | None
    verdict_items: JSON | None
    verdict_label: str = strawberry_django.field(only=["verdict", "proposal", "superseded_by"])
    answered_by: UserType | None = actor_scoped_to_one("answered_by")
    answered_at: auto
    answer_note: auto
    withdrawal_reason: auto
    superseded_by: DecisionType | None = actor_scoped_to_one("superseded_by")
    due_at: auto
    remind_after: auto
    reminded_at: auto
    revision: auto
    created_at: auto
    updated_at: auto
    display_name: str = strawberry_django.field(resolver=AngeeNode.display_name, only=["kind"])
    is_open: bool = strawberry_django.field(only=["verdict"])
    is_overdue: bool = strawberry_django.field(only=["verdict", "due_at"])
    permissions = permissions_field(("write",))

    @strawberry_django.field(
        only=["kind"],
        prefetch_related=[partial(_assigned_people, field) for field in Decision.assignee_scopes()],
    )
    def assignees(self) -> list[UserType]:
        """The people this question names, read through its assignment owner's prefetched relation."""
        return list(cast(Any, self).assigned_people.all())

    @strawberry_django.field(only=["context"], prefetch_related=[_contexts])
    def context(self, info: strawberry.Info) -> JSON:
        """The question's context as this reader is shown it (``Decision.context_for``), never the stored one whole."""
        return cast(Any, self).context_for(get_current_user(info)).model_dump(mode="json")

    @strawberry_django.field(only=["proposal"], prefetch_related=[_proposals])
    def proposal(self, info: strawberry.Info) -> JSON:
        """The question's proposal as this reader is shown it (``Decision.proposal_for``), not the stored one whole."""
        return cast(Any, self).proposal_for(get_current_user(info))

    @strawberry_django.field(only=["answered_for"])
    def answered_for(self, info: strawberry.Info) -> JSON | None:
        """The record the answer was given for, shown only to a reader of that record."""
        return cast(Any, self).readable_answered_for(get_current_user(info))

    @strawberry_django.field(only=["answer_evidence"])
    def answer_evidence(self, info: strawberry.Info) -> list[JSON]:
        """The answer's evidence references whose records this reader may read."""
        return cast(Any, self).readable_answer_evidence(get_current_user(info))

    @strawberry_django.field(only=["id"], prefetch_related=[_concern_records])
    def concerns_label(self, info: strawberry.Info) -> str:
        """The readable records this question concerns, by their own labels (``Decision.concern_labels``)."""
        return "; ".join(cast(Any, self).concern_labels(get_current_user(info)))


_DECISIONS = hasura_model_resource(
    DecisionType, model=Decision, name="decisions",
    filterable=["id", "kind", "assignees", "requester", "is_open", "is_overdue", "can_act", "due_at",
                *declared_hasura_resource_fields(Decision, "hasura_filterable_fields")],
    record_search_fields=("kind",),
    sortable=["id", "created_at", "due_at"], aggregatable=["id"], groupable=["kind"],
    insert=False, update=False, delete=False,
    field_id_decode={"assignees": public_pk_decoder(Decision._meta.get_field("assignees").related_model)},
    filter_predicates={"assignees": _assignment_predicate},
    filter_expressions={
        "is_open": Decision.objects.open_expression(),
        "is_overdue": Decision.objects.overdue_expression(),
        "can_act": partial(permission_expression, name="write"),
    },
)
_RECORDS = hasura_model_resource(
    DecisionRecordType, model=DecisionRecord, name="decision_records", filterable=["id", "decision"],
    sortable=["id"], aggregatable=["id"], insert=False, update=False, delete=False,
    record_ref_filters=("record_model", "record_id"), record_ref_requires_read=True,
)


@strawberry.type
class DecideResult(ActionResult):
    """The accepted decision projection alongside the action's refusal contract."""

    decision_row: strawberry.Private[Any] = None

    @strawberry.field
    def decision(self, info: strawberry.Info) -> DecisionType | None:
        """Return the answer only through the caller's optimized read scope."""
        if self.decision_row is None:
            return None
        actor = get_current_user(info)
        rows = Decision.objects.with_actor(actor).filter(pk=self.decision_row.pk)
        return optimize(DecisionType.get_queryset(rows, info), info).first()


@strawberry.type
class DecisionMutation:
    @strawberry.mutation
    @action_guard("Could not decide.", camel_case_keys=False, result_type=DecideResult)
    def decide(
        self, info: strawberry.Info, id: PublicID, chosen: list[str], revision: int, values: JSON | None = None,
        items: JSON | None = None, on_behalf_of: JSON | None = None, evidence: JSON | None = None, note: str = "",
    ) -> DecideResult:
        decision = authorized_permission_target(info, Decision, id, "write")
        actor = get_current_user(info)
        answered = decision.decide(
            actor=actor, revision=revision, chosen=chosen, values=values, items=items,
            on_behalf_of=on_behalf_of, evidence=evidence or (), note=note,
        )
        return DecideResult(ok=True, message="Decision recorded.", id=answered.sqid, decision_row=answered)


@strawberry.type
class DecisionQuery:
    @strawberry_django.field
    def record_decision_answers(
        self, info: strawberry.Info, model: str, id: PublicID, limit: int = 25,
    ) -> list[DecisionType]:
        """Newest answered decisions attached to one actor-readable record."""

        actor = get_current_user(info)
        record_model = apps.get_model(model)
        record = require_instance_for_id(record_model, str(id), queryset=record_model.objects.with_actor(actor))
        queryset = (
            Decision.objects.with_actor(actor)
            .for_records(record)
            .exclude(answered_at=None)
            .order_by("-answered_at", "-pk")[: clamp_page_size(limit)]
        )
        return list(optimize(DecisionType.get_queryset(queryset, info), info))


def related_counts() -> tuple[RelatedCount, ...]:
    """The decisions concerning a record and the readable records a decision concerns.

    A decision's Concerns group lists ``decisions_by_pk.records`` and drops the
    references whose target the reader cannot see; the count keeps the same rows.
    """

    return (
        RelatedCount("decisions.decisions", lambda record: DecisionRecord.objects.filter(
            **generic_target(record).lookups(DecisionRecord, "record"),
        )),
        RelatedCount(
            "decisions.concerns",
            lambda decision: readable_record_references(DecisionRecord.objects.filter(decision=decision)),
            target="decisions.Decision",
        ),
    )


schemas = {"console": {
    "query": [DecisionQuery, _DECISIONS.query, _RECORDS.query],
    "mutation": [DecisionMutation],
    "subscription": [changes(Decision, field="decisionChanged")],
    "types": [DecisionType, DecisionRecordType, *_DECISIONS.types, *_RECORDS.types],
}}
