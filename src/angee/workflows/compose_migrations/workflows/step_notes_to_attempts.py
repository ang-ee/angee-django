"""Migration template: a step's notes move from ``StepRun.notes`` to the attempts that wrote them.

Copy this module into the project's ``runtime/workflows/migrations/`` under the
project's next migration name, replace the placeholder dependency with the
project's own workflows leaf (never ``__latest__``), and keep its bytes.

In this order, in one transaction:

1. ``StepAttempt.notes`` and ``StepRun.reused_from`` are added, empty.
2. A row that a reprocess reused (a settled row that ran no attempt, in a run
   that reprocesses another) links the row of the reprocessed run with its node
   key, map index, status and outcome, or the row that one reused: its notes are
   that row's.
3. A row with attempts gives its notes to its latest attempt. The release before
   this one kept no attempt number on a note, so an earlier attempt's notes go
   with them.
4. The notes of the rows left (no attempt and nothing reused) are counted and the
   count is logged. They are dropped with ``StepRun.notes``, a drop the migration
   declares (``IntendedRemoveField``) so that ``migrate``'s drop guard applies it.

The reverse adds ``StepRun.notes`` back and gives each row its attempts' notes in
attempt order. A reused row gets none: the release before this one copied notes,
and the reverse does not.

Every row is read and written through historical models; every query names or
clears its order.
"""

from __future__ import annotations

import logging

import django.db.models.deletion
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django_compose.operations import IntendedRemoveField

logger = logging.getLogger(__name__)


_REUSED_STATUSES = ("succeeded", "skipped", "failed")
"""The settled statuses a reprocess reuses a row in (``WorkflowGraph.reprocess_plan``)."""


def _rows(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor, model: str) -> models.QuerySet:
    return apps.get_model("workflows", model)._base_manager.using(schema_editor.connection.alias).order_by()


def link_reused_rows(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Step 2: a reused row links the reprocessed run's row of the same node and map index."""

    steps = _rows(apps, schema_editor, "StepRun")
    reprocessed = _rows(apps, schema_editor, "WorkflowRun").filter(pk=models.OuterRef(models.OuterRef("run_id")))
    source = steps.filter(
        run_id=models.Subquery(reprocessed.values("reprocess_of_id")[:1]), node_key=models.OuterRef("node_key"),
        map_index=models.OuterRef("map_index"), status=models.OuterRef("status"), outcome=models.OuterRef("outcome"),
    )
    # A reprocess reuses only a settled row and copies its status and outcome; a readied, canceled or planned row
    # of a reprocess ran nothing and links nothing.
    reused = steps.filter(
        run__reprocess_of__isnull=False, attempt=0, attempts__isnull=True, status__in=_REUSED_STATUSES,
    )
    # A reprocess of a reprocess links the row that ran, so one hop reads the notes.
    reused.update(reused_from_id=models.Subquery(
        source.annotate(ran=models.functions.Coalesce("reused_from_id", "pk")).values("ran")[:1],
    ))


def give_notes_to_latest_attempts(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Step 3: a row's notes go to its latest attempt."""

    steps = _rows(apps, schema_editor, "StepRun").exclude(notes=[])
    attempts = _rows(apps, schema_editor, "StepAttempt")
    latest = attempts.filter(step_run_id=models.OuterRef("step_run_id")).order_by("-number").values("pk")[:1]
    attempts.filter(pk=models.Subquery(latest), step_run__in=steps).update(
        notes=models.Subquery(steps.filter(pk=models.OuterRef("step_run_id")).values("notes")[:1]),
    )


def count_dropped_notes(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Step 4: count and log the rows whose notes have no attempt to go to."""

    left = _rows(apps, schema_editor, "StepRun").exclude(notes=[]).filter(
        attempts__isnull=True, reused_from__isnull=True,
    ).count()
    logger.warning(
        "%s step run(s) kept notes without an attempt or a reused row; their notes are dropped when this "
        "migration commits.",
        left,
    )


def restore_step_notes(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Reverse: each row takes its attempts' notes in attempt order."""

    steps = _rows(apps, schema_editor, "StepRun")
    attempts = _rows(apps, schema_editor, "StepAttempt").exclude(notes=[]).order_by("step_run_id", "number")
    kept: dict[int, list] = {}
    for step_run_id, notes in attempts.values_list("step_run_id", "notes"):
        kept.setdefault(step_run_id, []).extend(notes)
    for step_run_id, notes in kept.items():
        steps.filter(pk=step_run_id).update(notes=notes)


class Migration(migrations.Migration):
    # Placeholder: replace with this project's explicit workflows leaf, the migration
    # whose state still has ``StepRun.notes``.
    dependencies = [
        ("workflows", "0000_workflows_leaf"),
    ]
    operations = [
        migrations.AddField(
            model_name="stepattempt",
            name="notes",
            field=models.JSONField(
                default=list, help_text="Reader-facing notes this attempt left, kept when it fails.",
            ),
        ),
        migrations.AddField(
            model_name="steprun",
            name="reused_from",
            field=models.ForeignKey(
                blank=True, editable=False, null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name="+", to="workflows.steprun",
                help_text="The step run whose attempts produced this reprocessed row's reused result.",
            ),
        ),
        migrations.RunPython(link_reused_rows, migrations.RunPython.noop),
        migrations.RunPython(give_notes_to_latest_attempts, restore_step_notes),
        migrations.RunPython(count_dropped_notes, migrations.RunPython.noop),
        IntendedRemoveField(model_name="steprun", name="notes"),
    ]
