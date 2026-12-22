"""The step-notes template, applied through Django's executor to the previous release's columns.

The previous release kept a step's notes on ``StepRun.notes`` and had no
``StepAttempt.notes`` or ``StepRun.reused_from``: the test puts those columns back
on the installed tables, writes runs through the engine, then gives each step the
notes it would have kept. The drop guard judges a copy of the template in a
project's own history (``angee.base.testing.migrations``), as ``migrate`` does.
"""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from django.apps import apps
from django.db import connection, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState
from rebac import system_context

from angee.base.changes import mute_changes
from angee.base.testing.migrations import INITIAL, project_history
from angee.workflows.compose_migrations.workflows import step_notes_to_attempts as template
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows.tests.test_workflows_reprocess import FORK

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("workflow_step_classes")]

StepRun = apps.get_model("workflows", "StepRun")
StepAttempt = apps.get_model("workflows", "StepAttempt")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

_NAME = "0099_step_notes_to_attempts"
_COPY = "0002_step_notes_to_attempts"


def _previous_release_state() -> ProjectState:
    """The installed state with ``StepRun.notes`` and without the two fields the template adds."""

    state = ProjectState.from_apps(apps)
    state.models["workflows", "steprun"].fields["notes"] = models.JSONField(default=list)
    del state.models["workflows", "steprun"].fields["reused_from"]
    del state.models["workflows", "stepattempt"].fields["notes"]
    state.reload_model("workflows", "steprun")
    state.reload_model("workflows", "stepattempt")
    return state


def _columns(model) -> set[str]:
    with connection.cursor() as cursor:
        return {c.name for c in connection.introspection.get_table_description(cursor, model._meta.db_table)}


@contextmanager
def _previous_release() -> Generator[ProjectState]:
    state = _previous_release_state()
    with connection.schema_editor() as editor:
        editor.remove_field(StepAttempt, StepAttempt._meta.get_field("notes"))
        editor.remove_field(StepRun, StepRun._meta.get_field("reused_from"))
        previous = state.apps.get_model("workflows", "StepRun")
        editor.add_field(previous, previous._meta.get_field("notes"))
    try:
        with mute_changes():
            yield state
    finally:
        columns = _columns(StepRun)
        with connection.schema_editor() as editor:
            if "notes" in columns:
                previous = state.apps.get_model("workflows", "StepRun")
                editor.remove_field(previous, previous._meta.get_field("notes"))
            if "reused_from_id" not in columns:
                editor.add_field(StepRun, StepRun._meta.get_field("reused_from"))
            if "notes" not in _columns(StepAttempt):
                editor.add_field(StepAttempt, StepAttempt._meta.get_field("notes"))
        MigrationRecorder(connection).record_unapplied("workflows", _NAME)


def _runs(execution):
    """A run, and a reprocess of it from ``left`` that reuses ``entry`` and ``right`` without attempts."""

    actor, _sent = execution
    workflow = load_workflow(FORK, key="notes-upgrade", actor=actor)
    run = run_until(start_run(workflow, actor=actor, input={"value": 1}))
    replacement = run_until(WorkflowRun.objects.reprocess(run, actor=actor, from_node="left"))
    return run, replacement


def _note(text: str) -> list[dict[str, str]]:
    return [{"tone": "info", "message": text}]


def _notes_of(state: ProjectState) -> dict[tuple[int, str], list]:
    rows = state.apps.get_model("workflows", "StepRun")._base_manager.order_by()
    return {(run, key): notes for run, key, notes in rows.values_list("run_id", "node_key", "notes")}


def test_the_template_moves_notes_to_attempts_links_reused_rows_and_reverses(execution, caplog) -> None:
    executor = MigrationExecutor(connection)
    run, replacement = _runs(execution)
    with system_context(reason="test step notes upgrade"):
        with _previous_release() as before:
            steps = before.apps.get_model("workflows", "StepRun")._base_manager
            for row in steps.filter(run_id=run.pk):
                steps.filter(pk=row.pk).update(notes=_note(f"{row.node_key} ran"))
            # The previous release copied a reused row's notes onto it.
            steps.filter(run_id=replacement.pk, node_key__in=("entry", "right")).update(notes=_note("copied"))
            steps.create(run_id=replacement.pk, node_key="orphan", rank=99, notes=_note("lost"))
            # A readied row of a reprocess ran nothing and reused nothing: it links no row, whatever it copied.
            steps.filter(run_id=replacement.pk, node_key="right").update(status="ready")

            with caplog.at_level(logging.WARNING, logger=template.__name__):
                executor.apply_migration(before.clone(), template.Migration(_NAME, "workflows"))

            assert "notes" not in _columns(StepRun)
            attempts = StepAttempt._base_manager.order_by()
            assert dict(attempts.filter(step_run__run=run).values_list("step_run__node_key", "notes")) == {
                key: _note(f"{key} ran") for key in ("entry", "left", "right", "join")
            }
            reused = dict(StepRun._base_manager.filter(run=replacement).values_list("node_key", "reused_from_id"))
            originals = dict(StepRun._base_manager.filter(run=run).values_list("node_key", "pk"))
            assert reused == {"entry": originals["entry"], "right": None, "left": None, "join": None, "orphan": None}
            assert [record.args for record in caplog.records if record.name == template.__name__] == [(2,)]

            executor.unapply_migration(before.clone(), template.Migration(_NAME, "workflows"))

            assert {"reused_from_id"}.isdisjoint(_columns(StepRun))
            restored = _notes_of(before)
            assert {key: notes for (run_id, key), notes in restored.items() if run_id == run.pk} == {
                key: _note(f"{key} ran") for key in ("entry", "left", "right", "join")
            }
            assert restored[replacement.pk, "orphan"] == []


def test_migrate_applies_a_copy_of_the_template_that_drops_step_notes(execution, tmp_path: Path) -> None:
    """The template declares the drop of ``StepRun.notes``: the drop guard lets the values go."""

    run, _replacement = _runs(execution)
    with system_context(reason="test step notes upgrade under the drop guard"):
        with _previous_release() as before, project_history(tmp_path) as history:
            steps = before.apps.get_model("workflows", "StepRun")._base_manager
            steps.filter(run_id=run.pk).update(notes=_note("kept"))
            history.start(before, "workflows")
            history.copy("workflows", template, _COPY, {"0000_workflows_leaf": INITIAL})

            history.migrate("workflows", _COPY)

            assert history.applied("workflows", _COPY)
            assert "notes" not in _columns(StepRun)
            moved = StepAttempt._base_manager.filter(step_run__run=run).values_list("notes", flat=True)
            assert list(moved) and all(notes == _note("kept") for notes in moved)
