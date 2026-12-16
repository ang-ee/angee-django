"""Governed work belongs to the run generation in which it was posted."""

from contextlib import contextmanager

import pytest
from django.apps import apps
from django.db import OperationalError, connection, transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext
from psycopg.errors import LockNotAvailable
from rebac import system_context

from angee.workflows import signals
from angee.workflows.compose_migrations.workflows import run_generation
from angee.workflows.managers import CancellationBusy
from angee.workflows.steps import AttemptRecord
from angee.workflows.testing.drivers import load_workflow, start_run
from angee.workflows.testing.steps import document

WorkflowRun = apps.get_model("workflows", "WorkflowRun")
pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("workflow_step_classes")]


@pytest.fixture
def ready(execution):
    actor, _ = execution
    return start_run(load_workflow(document("entry"), actor=actor), actor=actor)


def test_first_terminal_transition_bumps_the_generation(ready, execution):
    actor, _ = execution
    assert ready.generation == 0
    with system_context(reason="workflows.advance"), WorkflowRun.objects.lock_run(ready.pk) as run:
        run.advance()
        assert run.generation == 0
        run.fail_advance(None, None, AttemptRecord.failure("Failed"))
        assert (run.status, run.generation) == ("failed", 1)
        run.reopen()
        assert (run.status, run.generation) == ("running", 1)

    def busy(sender, *, contexts, **kwargs):
        def release():
            raise OperationalError from LockNotAvailable()

        contexts.callback(release)

    signals.run_lock_scope.connect(busy)
    try:
        with pytest.raises(CancellationBusy):
            WorkflowRun.objects.cancel(run, actor=actor)
    finally:
        signals.run_lock_scope.disconnect(busy)
    ready.refresh_from_db()
    assert (ready.status, ready.generation) == ("running", 1)
    WorkflowRun.objects.cancel(ready, actor=actor)
    ready.refresh_from_db()
    assert (ready.status, ready.generation) == ("canceled", 2)


def test_cancel_owned_work_does_not_bump_a_failed_run(ready, execution):
    actor, _ = execution
    with system_context(reason="workflows.advance"), WorkflowRun.objects.lock_run(ready.pk) as run:
        run.fail_advance(None, None, AttemptRecord.failure("Failed"))
        run.cancel_owned_work(actor=actor)
        run.refresh_from_db()
        assert (run.status, run.generation) == ("failed", 1)


def test_admits_compares_the_locked_generation(ready):
    with system_context(reason="workflows.advance"), transaction.atomic():
        with CaptureQueriesContext(connection) as captured:
            assert WorkflowRun.objects.admits(ready.pk, 0, lock=True)
        if connection.vendor == "postgresql":
            assert any("FOR NO KEY UPDATE" in q["sql"] for q in captured)
        with WorkflowRun.objects.lock_run(ready.pk) as run:
            run.fail_advance(None, None, AttemptRecord.failure("Failed"))
            assert not WorkflowRun.objects.admits(run.pk, 0, lock=False)
            run.reopen()
            assert not WorkflowRun.objects.admits(run.pk, 0, lock=True)
            assert WorkflowRun.objects.admits(run.pk, 1, lock=False)
            assert not WorkflowRun.objects.admits(-1, 0, lock=True)


def test_run_lock_scope_contexts_exit_before_commit(ready):
    events = []

    @contextmanager
    def resource():
        events.append("entered")
        try:
            yield
        except ValueError:
            events.append("failed")
            raise
        else:
            assert connection.in_atomic_block
            events.append("released")

    def attach(sender, *, contexts, **kwargs):
        assert sender is WorkflowRun
        contexts.enter_context(resource())

    signals.run_lock_scope.connect(attach)
    try:
        with system_context(reason="workflows.lock_run_tree"), WorkflowRun.objects.lock_run(ready.pk):
            with WorkflowRun.objects.lock_run_tree([ready.pk]), WorkflowRun.objects.lock_run(ready.pk):
                events.append("nested")
                transaction.on_commit(lambda: events.append("committed"))
        with pytest.raises(ValueError), WorkflowRun.objects.lock_run(ready.pk):
            raise ValueError
    finally:
        signals.run_lock_scope.disconnect(attach)
    assert events == ["entered", "nested", "released", "committed", "entered", "failed"]


def test_run_generation_template_matches_model_state():
    old = ProjectState.from_apps(apps)
    old.remove_field("workflows", "workflowrun", "generation")
    migrated = run_generation.Migration("generation", "workflows").mutate_state(old)
    assert not MigrationAutodetector(migrated, ProjectState.from_apps(apps))._detect_changes().get("workflows")
