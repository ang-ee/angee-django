"""Record activities on the timeline, with live attention from the activity queryset."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.apps import apps
from django.db import models

from angee.timeline.kinds import Presentation, RecordIdentity, TimelineKind, actor_label


class ActivityKind(TimelineKind):
    id = "projects.activity"
    sequence = 50
    source_models = ("projects.Activity",)

    def eligible(self, model: type[models.Model]) -> bool:
        return apps.get_model("projects", "Activity").declares_target(model)

    def occurrences(self, record: Any) -> models.QuerySet:
        activity = apps.get_model("projects", "Activity")
        return activity._base_manager.filter(activity.record_filter(record))

    def queryset(self, record: Any, actor: Any) -> models.QuerySet:
        rows = apps.get_model("projects", "Activity").objects.with_actor(actor).for_record(record)
        return rows.scoped().select_related("assignee")

    def waiting_on(self, record: Any, actor: Any) -> models.QuerySet:
        activity = apps.get_model("projects", "Activity")
        return activity._base_manager.filter(
            activity.record_filter(record), activity.objects.assigned_to_filter(actor), state=activity.State.OPEN,
        )

    def present(self, rows: Iterable[Any]) -> dict[int, Presentation]:
        result = {}
        for row in rows:
            due = f" · due {row.due_date.isoformat()}" if row.due_date and row.state == row.State.OPEN else ""
            result[row.pk] = Presentation(row.title, f"{row.get_state_display()}{due}", actor_label(row.assignee))
        return result

    def records(self, row: Any) -> Iterable[RecordIdentity]:
        if row.parent_object_id is not None and (model := row.parent_content_type.model_class()) is not None:
            yield model, row.parent_object_id


def timeline_kinds() -> tuple[TimelineKind, ...]:
    return (ActivityKind(),)
