"""GraphQL contributions for checklists: the record projection and the checklist filters.

Owners of a checklist type compose :class:`ChecklistNode` onto the type's node,
which reads the record's ``checklist`` through the one status rule and prefetches
only the rows that the page materializes. The
filters reach every checklist type's resource through GraphQL's resource-filter
hook (:func:`resource_filters`), so no model names them. Statuses are the
stored lowercase values on every surface, filters included.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.db import models
from rebac import ObjectRef, current_actor
from rebac.field_visibility import check_field_access

from angee.base.models.identity import public_id_for
from angee.base.permissions import require_rebac_queryset
from angee.base.refs import generic_pointer_model
from angee.checklists.contracts import ChecklistWait
from angee.checklists.managers import (
    ChecklistAssessment,
    checklist_category_status,
    checklist_next_blocking,
    checklist_status,
)
from angee.checklists.models import ChecklistMixin
from angee.graphql.access import ChangeReadGate
from angee.graphql.events import ChangeEvent, ChangePayload
from angee.graphql.subscriptions import changes
from angee.provenance.evidence import readable_evidence_records

ChecklistResult = apps.get_model("checklists", "ChecklistResult")

_ASSESSMENT_ATTR = "_checklist_page_assessment"


@strawberry.type(name="ChecklistEvidenceReference")
class ChecklistEvidenceType:
    """A readable record that produced a result, addressed publicly and named by its own label."""

    model: str
    id: str
    label: str


@strawberry.type(name="ChecklistItemWaiting")
class ChecklistWaitingType:
    """What an item waits on, as its reader meets it (``ChecklistWait``)."""

    model: str | None
    id: str | None
    label: str
    people: list[str]
    mine: bool


@strawberry.type(name="ChecklistItemAssessment")
class ChecklistItemType:
    """One item's status and its latest readable result."""

    key: str
    label: str
    category: str | None
    blocking: bool
    status: str
    detail: str
    stale: bool
    recorded_at: datetime | None
    evidence: list[ChecklistEvidenceType]
    waiting: ChecklistWaitingType | None


@strawberry.type(name="ChecklistGroupAssessment")
class ChecklistGroupType:
    """One category's status over its items."""

    key: str
    label: str
    status: str
    detail: str
    item_keys: list[str]


@strawberry.type(name="ChecklistAssessment")
class ChecklistType:
    """A record's checklist as its reader sees it."""

    status: str
    detail: str
    complete: bool
    stale: bool
    recorded_at: datetime | None
    groups: list[ChecklistGroupType]
    items: list[ChecklistItemType]


def _waiting(wait: ChecklistWait | None) -> ChecklistWaitingType | None:
    if wait is None:
        return None
    record = wait.record
    return ChecklistWaitingType(
        model=None if record is None else generic_pointer_model(type(record))._meta.label,
        id=None if record is None else public_id_for(generic_pointer_model(type(record)), record.pk),
        label="" if record is None else str(record),
        people=list(wait.people),
        mine=wait.mine,
    )


def _project(assessed: ChecklistAssessment, waiting: Mapping[str, ChecklistWait]) -> ChecklistType:
    reader = current_actor()
    cited = [ref for item in assessed.items for ref in item.evidence]
    labels = {
        (ref.model.lower(), ref.id): str(record) for ref, record in readable_evidence_records(cited, reader)
    } if cited else {}
    return ChecklistType(
        status=assessed.status,
        detail=assessed.detail,
        complete=assessed.complete,
        stale=assessed.stale,
        recorded_at=assessed.recorded_at,
        groups=[
            ChecklistGroupType(
                key=group.key,
                label=group.label,
                status=group.status,
                detail=group.detail,
                item_keys=list(group.item_keys),
            )
            for group in assessed.groups
        ],
        items=[
            ChecklistItemType(
                key=item.key,
                label=item.label,
                category=item.category,
                blocking=item.blocking,
                status=item.status,
                detail=item.detail,
                stale=item.stale,
                recorded_at=item.recorded_at,
                evidence=[
                    ChecklistEvidenceType(model=ref.model, id=ref.id, label=labels.get((ref.model.lower(), ref.id), ""))
                    for ref in item.evidence
                ],
                waiting=_waiting(waiting.get(item.key)),
            )
            for item in assessed.items
        ],
    )


def _assessment_prefetch(info: strawberry.Info) -> models.Prefetch:
    """The page's assessment and latest evidence, for its reader."""
    del info
    rows = require_rebac_queryset(ChecklistResult, actor=current_actor())
    return models.Prefetch("_checklist_page", queryset=rows, to_attr=_ASSESSMENT_ATTR)


class ChecklistResultChangeGate(ChangeReadGate):
    """Admit a result's change to its record's readers, naming only the record.

    A reader holding the record's ``target_read`` learns that its checklist
    changed even when the result's evidence hides the result itself: the event
    carries no result identity or values, only the record references the reader
    may read. A deleted result has no row left to check; its record references
    decide.
    """

    def filter(self, payload: Mapping[str, Any] | ChangePayload) -> ChangeEvent | None:
        change = self._change(payload)
        if change.action != "delete":
            assert self.resource_type is not None
            resource = ObjectRef(self.resource_type, change.resource_identifier)
            held = check_field_access(self.active_backend, subject=self.actor, action="target_read", resource=resource)
            if not held.allowed:
                return None
        change = self._filter_related_records(change)
        if not change.related_records:
            return None
        return ChangeEvent.from_payload(
            replace(change, id="", resource_id=None, changed_fields=None, changed_values=None),
        )


@strawberry.type
class ChecklistNode:
    """Project a model's checklist on its node type.

    Compose alongside the node base, e.g. ``class InspectionType(ChecklistNode, AngeeNode)``;
    the model composes :class:`~angee.checklists.models.ChecklistMixin`.
    """

    @strawberry_django.field(prefetch_related=[_assessment_prefetch])
    def checklist(self) -> ChecklistType:
        """Return the row's checklist: its summary, categories and items, as the reader sees them."""

        record = cast(ChecklistMixin, self)
        return _project(record._checklist_projection(), record.checklist_waiting(actor=current_actor()))


def resource_filters(model: type[models.Model]) -> dict[str, Any]:
    """Give each checklist type's resource its status filters, with no model declaration.

    ``checklist_status`` filters on the record's summary and ``checklist_<category>``
    on each category; ``checklist_next_blocking`` names the first blocking item not
    yet passed, so records still blocked filter on it being set.
    """

    if not issubclass(model, ChecklistMixin) or not (checklist := model.checklist()).items:
        return {}
    filters: dict[str, Any] = {"checklist_status": checklist_status}
    filters.update(
        {
            f"checklist_{category.key}": partial(checklist_category_status, category=category.key)
            for category in checklist.categories
        }
    )
    if any(item.blocking for item in checklist.items):
        filters["checklist_next_blocking"] = checklist_next_blocking
    return filters


schemas: dict[str, Any] = {
    "console": {
        "types": [ChecklistType],
        "subscription": [
            changes(ChecklistResult, field="checklistResultChanged", read_gate=ChecklistResultChangeGate),
        ],
    },
}
"""The projection types, present wherever checklists is installed so web documents can name them, and the
change feed through which a recorded result refreshes its record's reads."""
