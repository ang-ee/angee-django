"""Upgrade a populated host from the previous attempt result vocabulary."""

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.state import ProjectState

from angee.base.fields.state import StateField
from angee.base.testing.migrations import INITIAL, project_history
from angee.workflows.compose_migrations.workflows import attempt_interrupted as template
from angee.workflows.runner import runner
from angee.workflows.steps import StepMode
from angee.workflows.testing.drivers import load_workflow, start_run
from angee.workflows.testing.steps import Echo, document

StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")


@pytest.mark.django_db(transaction=True)
def test_attempt_result_upgrade_from_historical_schema(execution, register_step, tmp_path):
    """The host widens varchar(10), preserving existing values and the optional, unindexed field."""
    actor, _ = execution
    current = StepAttempt._meta.get_field("result")
    assert current.max_length == 11

    class Paged(Echo):
        mode = StepMode.IO

        def run(self, ctx):
            if ctx.attempt.number == 1:
                return ctx.next_page()
            ctx.begin_effect()
            return ctx.done(ctx.input)

    register_step(Paged)
    run = start_run(load_workflow(document("entry"), actor=actor), actor=actor)
    step = StepRun.system_queryset().get(run=run)
    assert runner.execute(step.pk)
    state = ProjectState.from_apps(apps)
    state.models["workflows", "stepattempt"].fields["result"] = StateField(
        choices=[
            ("succeeded", "Succeeded"),
            ("failed", "Failed"),
            ("timed_out", "Timed out"),
            ("superseded", "Superseded"),
        ],
        max_length=10,
        null=True,
        blank=True,
        db_index=False,
    )
    state.reload_model("workflows", "stepattempt")
    legacy = state.apps.get_model("workflows", "StepAttempt")._meta.get_field("result")
    (operation,) = template.Migration.operations
    assert (operation.model_name, operation.name) == ("stepattempt", "result")
    assert operation.field.deconstruct()[3] == current.deconstruct()[3]
    assert (current.null, current.blank, current.db_index) == (True, True, False)
    with connection.schema_editor() as editor:
        editor.alter_field(StepAttempt, current, legacy)
    with project_history(tmp_path) as history:
        history.start(state, "workflows")
        history.copy("workflows", template, "0002_attempt_interrupted", {"0000_workflows_leaf": INITIAL})
        history.migrate("workflows", "0002_attempt_interrupted")
        # Check the host chain in both directions while every historical value still fits.
        history.migrate("workflows", INITIAL)
        history.migrate("workflows", "0002_attempt_interrupted")
    runner.stopping.set()
    try:
        assert runner.execute(step.pk)
    finally:
        runner.stopping.clear()
    results = StepAttempt.system_queryset().filter(step_run=step).order_by("number").values_list("result", flat=True)
    assert list(results) == ["succeeded", "interrupted"]
