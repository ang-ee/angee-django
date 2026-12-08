"""A record's check results on its chronology: one line for its newest round of checks."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models.functions import FirstValue, JSONObject
from rebac.field_backing import canonical_model

from angee.base.expressions import JSONArraySubquery
from angee.checklists.contracts import ATTENTION_STATUSES, ChecklistStatus
from angee.checklists.managers import LATEST_ORDER, RETIRED_LABEL
from angee.checklists.models import ChecklistMixin
from angee.timeline.kinds import Presentation, RecordIdentity, TimelineKind, actor_label

KIND = "checklists.result"
COUNTED = (ChecklistStatus.PASSED, *ATTENTION_STATUSES, ChecklistStatus.NOT_APPLICABLE)
"""The order a round's line counts its statuses in: what passed, then what needs attention, strongest first."""
NAMED = 5
"""How many checks of one status a round's line names before it counts the rest."""


def _labels(target: type[models.Model] | None) -> dict[str, str]:
    """Item labels the checklist types keyed on ``target`` declare."""

    labels: dict[str, str] = {}
    for model in sorted(apps.get_models(), key=lambda model: model._meta.label):
        if issubclass(model, ChecklistMixin) and canonical_model(model) is target:
            labels.update({item.key: item.label for item in model.checklist().items})
    return labels


def _word(status: str) -> str:
    """A status as a reader's word inside a sentence."""
    return str(ChecklistStatus(status).label).lower()


class ChecklistResultKind(TimelineKind):
    """A record's checks as one line: its newest round, with every earlier result folded under it.

    A round is the results recorded at one content token. Twenty checks run
    together would otherwise be twenty lines and bury what else happened. The
    line is the newest result its reader may read; it counts the round's
    statuses in words and names the checks that need attention. A round of one
    result reads as that result. Results are read as each reads: through its
    record and its evidence, so a reader counts only what they may read.
    """

    id = KIND
    sequence = 30
    source_models = ("checklists.ChecklistResult",)

    def eligible(self, model: type[models.Model]) -> bool:
        return issubclass(model, ChecklistMixin)

    def _rows(self) -> Any:
        return apps.get_model("checklists", "ChecklistResult")

    def occurrences(self, record: Any) -> models.QuerySet:
        results = self._rows()
        return results._base_manager.filter(results.record_filter(record))

    def _readable(self, record: Any, actor: Any) -> Any:
        results = self._rows()
        return results.objects.with_actor(actor).filter(results.record_filter(record)).scoped()

    def queryset(self, record: Any, actor: Any) -> models.QuerySet:
        # Each row's round as its reader reads it, newest first. Only a selected line's is ever computed.
        round_ = self._readable(record, actor).filter(revision=models.OuterRef("revision")).order_by(*LATEST_ORDER)
        return (
            self._readable(record, actor)
            .select_related("created_by", "parent_content_type")
            .annotate(
                _round=JSONArraySubquery(
                    round_.values(_item=JSONObject(key=models.F("key"), status=models.F("status")))
                ),
            )
        )

    def fold(self, record: Any) -> tuple[Any, Any]:
        """Fold every result under the newest one its reader may read."""
        newest = models.Window(FirstValue("pk"), order_by=[models.F("created_at").desc(), models.F("pk").desc()])
        return models.Value(ContentType.objects.get_for_model(self._rows()).pk), newest

    def present(self, rows: Iterable[Any]) -> dict[int, Presentation]:
        rows = list(rows)
        labels: dict[Any, dict[str, str]] = {}
        result = {}
        for row in rows:
            names = labels.setdefault(row.parent_content_type_id, _labels(row.parent_content_type.model_class()))
            # The newest result per check: an earlier one of the same round was replaced.
            latest: dict[str, str] = {}
            for item in getattr(row, "_round", None) or [{"key": row.key, "status": row.status}]:
                latest.setdefault(item["key"], item["status"])
            if len(latest) == 1:
                title = f"{names.get(row.key, RETIRED_LABEL)}: {ChecklistStatus(row.status).label}"
                result[row.pk] = Presentation(title, row.detail, actor_label(row.created_by))
                continue
            counts = Counter(latest.values())
            title = ", ".join(f"{counts[status]} {_word(status)}" for status in COUNTED if counts[status])
            attention = []
            for status in ATTENTION_STATUSES:
                named = [names.get(key, RETIRED_LABEL) for key, held in latest.items() if held == status]
                if named:
                    more = f" and {len(named) - NAMED} more" if len(named) > NAMED else ""
                    attention.append(f"{ChecklistStatus(status).label}: {', '.join(named[:NAMED])}{more}")
            result[row.pk] = Presentation(title, " · ".join(attention), actor_label(row.created_by))
        return result

    def records(self, row: Any) -> Iterable[RecordIdentity]:
        if (model := ContentType.objects.get_for_id(row.parent_content_type_id).model_class()) is not None:
            yield model, row.parent_object_id


def timeline_kinds() -> tuple[TimelineKind, ...]:
    return (ChecklistResultKind(),)
