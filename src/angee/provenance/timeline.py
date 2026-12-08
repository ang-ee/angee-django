"""Closed changesets selected through the history owner's document membership."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.apps import apps
from django.db import models
from django.db.models.functions import Cast
from django.utils.translation import gettext as _
from rebac import SubjectRef, resolve_subjects

from angee.provenance.contrib.angee.history import HistoryDocumentMixin, record_history
from angee.timeline.kinds import Presentation, RecordIdentity, TimelineKind


def what_happened(action: str, activity: str) -> str:
    """Say one change in a reader's words: what was done to the record, and by what kind of work.

    The line's own actor says who, so a person's edit reads "Edited" beside
    their name. Work no person did says what did it.
    """

    created, updated, deleted = {
        "manual": (_("Created"), _("Edited"), _("Deleted")),
        "run": (_("Created by a workflow"), _("Changed by a workflow"), _("Deleted by a workflow")),
        "import": (_("Created from an import"), _("Updated from an import"), _("Removed by an import")),
        "pull": (_("Synced in"), _("Synced in"), _("Removed by a sync")),
        "push": (_("Synced out"), _("Synced out"), _("Synced out")),
        "merge": (_("Merged"), _("Merged"), _("Merged away")),
        "revert": (_("Restored by a revert"), _("Reverted"), _("Removed by a revert")),
        "seed": (_("Installed"), _("Updated by an install"), _("Removed by an install")),
        "system": (_("Created automatically"), _("Updated automatically"), _("Removed automatically")),
    }.get(str(activity), (_("Created"), _("Changed"), _("Deleted")))
    return str({"C": created, "U": updated, "D": deleted}.get(str(action), updated))

class ChangeKind(TimelineKind):
    id = "provenance.change"
    sequence = 30
    source_models = ("provenance.Changeset",)
    explicit_publication = True
    at = models.F("occurred_at")

    def eligible(self, model: type[models.Model]) -> bool:
        return issubclass(model, HistoryDocumentMixin) and model.timeline_subject and record_history(model) is not None

    def occurrences(self, record: Any) -> models.QuerySet:
        model = apps.get_model("provenance", "Changeset")
        return model._base_manager.filter(model.objects.closed_for_record_filter(record))

    def queryset(self, record: Any, actor: Any) -> models.QuerySet:
        model = apps.get_model("provenance", "Changeset")
        return model.objects.sudo(reason="provenance.record_history").closed_for_record(record).scoped()

    def fold(self, record: Any) -> tuple[Any, Any]:
        integer_key = models.Q(origin_object_id__regex=r"^[0-9]{1,18}$") | models.Q(
            origin_object_id__regex=r"^[0-9]{19}$",
            origin_object_id__lte="9223372036854775807",
        )
        return models.F("origin_content_type_id"), models.Case(
            models.When(integer_key, then=Cast("origin_object_id", models.BigIntegerField())),
            output_field=models.BigIntegerField(),
        )

    def present(self, rows: Iterable[Any]) -> dict[int, Presentation]:
        rows = list(rows)
        actors = {row.actor_ref: SubjectRef.parse(row.actor_ref) for row in rows if row.actor_ref}
        resolved = resolve_subjects(
            actor for actor in actors.values() if actor.subject_id not in ("", "*") and not actor.optional_relation
        )
        labels = {value: str(resolved.get(actor, actor)) for value, actor in actors.items()}
        return {
            row.pk: Presentation(
                what_happened(row.action, row.activity), row.reason_display, labels.get(row.actor_ref, ""),
            )
            for row in rows
        }

    def records(self, row: Any) -> Iterable[RecordIdentity]:
        if row.state == row.State.CLOSED:
            yield from (
                (model, pk)
                for model, pk in type(row).objects.filter(pk=row.pk).records_touched()
                if self.eligible(model)
            )


def timeline_kinds() -> tuple[TimelineKind, ...]:
    return (ChangeKind(),)
