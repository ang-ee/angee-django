"""Execution-mode defaults and plain settlements at the public step boundary."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.utils import timezone
from pydantic import BaseModel, field_serializer

from angee.workflows import steps
from angee.workflows.context import StepContext
from angee.workflows.runner import runner
from angee.workflows.steps import Fail, NextPage, RetryPolicy, Settlement, Step, StepMode, resolve_step

StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")


class IOContractStep(Step):
    """An IO declaration with the default whole-attempt deadline."""

    key = "io_contract"
    mode = StepMode.IO
    retry = RetryPolicy(max_attempts=3)


def context(step: type[Step]) -> StepContext:
    """Build only contract values; runtime tests obtain claims through the runner."""

    return StepContext(
        run=WorkflowRun(),
        step_run=StepRun(),
        step=step,
        attempt=StepAttempt(),
        input={},
        config=None,
        actor=None,
        now=timezone.now(),
        horizon=0.0,
        runner=runner,
    )


def test_consumer_failure_has_no_runner_diagnostics():
    """A step can state an error without controlling retry or timeout bookkeeping."""
    assert Fail(error="Rejected").error == "Rejected"
    for field in ("retryable", "timed_out", "stacktrace"):
        with pytest.raises(TypeError, match=field):
            Fail(error="Rejected", **{field: True})


def test_mode_defaults_preserve_custom_inherited_timeouts(register_step):
    """Only a mode change chooses a new default; subclassing preserves declared limits."""

    class CustomIO(IOContractStep):
        timeout = timedelta(seconds=90)

    class InheritedIO(CustomIO):
        mode = StepMode.IO

    class DatabaseAgain(InheritedIO):
        mode = StepMode.DATABASE

    assert Step.timeout == timedelta(seconds=30)
    assert IOContractStep.timeout == timedelta(minutes=5)
    assert CustomIO.timeout == InheritedIO.timeout == timedelta(seconds=90)
    assert DatabaseAgain.timeout == timedelta(seconds=30)
    assert not IOContractStep.effect_idempotent
    register_step(IOContractStep)
    assert resolve_step("io_contract") is IOContractStep


@pytest.mark.parametrize("candidate", ["IO", "UNSUPPORTED"])
def test_step_mode_requires_enum_member_at_class_declaration(candidate):
    """A step's transaction boundary is validated before app resolution."""

    with pytest.raises(ImproperlyConfigured, match="DATABASE or IO"):
        class Unsupported(Step):
            key = "unsupported_contract"
            mode = candidate


def test_workload_defaults_to_standard_in_both_modes():
    assert Step.workload is IOContractStep.workload is steps.Workload.STANDARD
    assert Step.workload.value == "standard"


@pytest.mark.parametrize("candidate", ["bulk", "unsupported"])
def test_workload_requires_enum_member_at_class_declaration(candidate):
    with pytest.raises(ImproperlyConfigured, match="workload"):

        class Unsupported(Step):
            key = "unsupported_workload"
            workload = candidate


def test_next_page_serializes_once_at_the_body_boundary():
    """Paging helpers retain body values until the runner checks the settlement."""

    serializations = []

    class Checkpoint(BaseModel):
        position: int

        @field_serializer("position")
        def serialize_position(self, value):
            serializations.append(value)
            return str(value)

    checkpoint = Checkpoint(position=5)
    settlement = context(IOContractStep).next_page(checkpoint)
    assert settlement.state is checkpoint
    assert serializations == []

    checked = IOContractStep.check(settlement)

    assert isinstance(checked, NextPage)
    assert checked.state == {"position": "5"}
    assert serializations == [5]
    assert IOContractStep.check(context(IOContractStep).next_page()).state == {}


@pytest.mark.parametrize("kind", ["done", "wait", "next_page"])
def test_settlement_json_removes_null_bytes_from_nested_values_and_keys(kind):
    """Every JSON settlement payload remains storable in PostgreSQL JSONB."""

    ctx = context(IOContractStep)
    payload = {"na\x00me": ["va\x00lue", {"nested": "\x00"}]}
    if kind == "wait":
        settlement = ctx.wait(until=timezone.now(), state=payload)
    else:
        settlement = getattr(ctx, kind)(payload)
    checked = IOContractStep.check(settlement)
    assert (checked.output if kind == "done" else checked.state) == {"name": ["value", {"nested": ""}]}


@pytest.mark.parametrize("operation", ["begin_effect", "checkpoint", "heartbeat", "raise_if_canceled"])
def test_io_operations_reject_database_contexts(operation):
    """Mode errors surface before a context can touch execution rows."""

    with pytest.raises(ValidationError, match="requires IO mode"):
        getattr(context(Step), operation)()


def test_io_context_rejects_locked_record_lookups():
    """IO bodies cannot retain database locks across external work."""

    ctx = context(IOContractStep)
    with pytest.raises(ValidationError, match="requires DATABASE mode"):
        ctx.subject_for_update()
    with pytest.raises(ValidationError, match="requires DATABASE mode"):
        ctx.load(Workflow, "absent", lock=True)


@pytest.mark.parametrize("retries, is_last", [(0, False), (1, False), (2, True)])
def test_context_retry_allowance_counts_failures_on_the_current_page(retries, is_last):
    """The lifetime attempt counter does not consume a page's retry allowance."""

    ctx = context(IOContractStep)
    ctx.step_run.attempt = 100
    ctx.step_run.retries = retries
    assert ctx.is_last_attempt is is_last


def test_context_acknowledgement_belongs_to_its_claimed_attempt():
    """Pending consent for another claim must not authorize this attempt's effects."""

    ctx = context(IOContractStep)
    ctx.step_run.retry_acknowledged_by_id = 5
    assert not ctx.retry_acknowledged
    ctx.attempt.acknowledged_by_id = 5
    assert ctx.retry_acknowledged


def test_settlement_base_cannot_be_returned_as_an_unimplemented_transition():
    with pytest.raises(TypeError, match="abstract"):
        Settlement()


def test_an_output_over_the_kept_size_is_refused() -> None:
    """A step run keeps at most ``STEP_OUTPUT_MAX_BYTES`` of output; a map multiplies it by its items."""
    from angee.workflows.steps import STEP_OUTPUT_MAX_BYTES, Done

    class Echo(Step[dict, dict, None]):
        key = "test_output_cap_echo"

        def run(self, ctx: StepContext) -> Settlement:
            return ctx.done(ctx.input)

    assert Done(output={"text": "x"}).check(Echo).output == {"text": "x"}
    with pytest.raises(ValidationError, match="over 2 MiB"):
        Done(output={"text": "x" * STEP_OUTPUT_MAX_BYTES}).check(Echo)


def test_a_step_whose_contract_reads_its_config_declares_it() -> None:
    """Each registered step that overrides a schema hook declares ``schema_depends_on_config``, and only those."""
    from angee.base.implementations import impl_registry

    for key in sorted(impl_registry(Step.registry_setting)):
        step = resolve_step(key, validate_deployment=False)
        overrides = any(
            getattr(step, name).__func__ is not getattr(Step, name).__func__
            for name in ("input_schema", "output_schema")
        )
        assert step.schema_depends_on_config is overrides, key


def test_a_live_version_naming_an_unregistered_step_is_listed(execution: tuple[object, object]) -> None:
    """``workflows.W003`` lists a published version whose step key no addon registers any more."""
    from angee.workflows.steps import Done, check_live_version_steps
    from angee.workflows.testing.drivers import load_workflow, register_steps

    class Retiring(Step[dict, dict, None]):
        key = "test_retiring_step"

        def run(self, ctx: StepContext) -> Settlement:
            return Done(output=ctx.input)

    admin, _sent = execution
    with register_steps(Retiring):
        document = {"nodes": {"entry": {"step": "test_retiring_step"}}}
        load_workflow(document, key="retiring", actor=admin, subject_model="")
        assert check_live_version_steps(databases=["default"]) == []
    warnings = check_live_version_steps(databases=["default"])
    assert [warning.id for warning in warnings] == ["workflows.W003"]
    assert "retiring version 1 names unregistered steps: test_retiring_step" in warnings[0].msg
    assert "`manage.py unpublish_workflow retiring`" in (warnings[0].hint or "")


def test_unpublishing_a_workflow_whose_steps_are_gone_clears_w003_and_keeps_its_runs(
    execution: tuple[object, object],
) -> None:
    """``unpublish_workflow`` withdraws the version W003 reads; versions, runs and history stay."""
    from django.core.management import call_command
    from rebac import system_context

    from angee.workflows.steps import Done, check_live_version_steps
    from angee.workflows.testing.drivers import load_workflow, register_steps, run_until, start_run

    class Retiring(Step[dict, dict, None]):
        key = "test_retiring_step"

        def run(self, ctx: StepContext) -> Settlement:
            return Done(output=ctx.input)

    admin, _sent = execution
    with register_steps(Retiring):
        workflow = load_workflow({"nodes": {"entry": {"step": "test_retiring_step"}}}, key="retiring", actor=admin)
        run = run_until(start_run(workflow, actor=admin, input={}))
    assert run.finished_at is not None
    assert check_live_version_steps(databases=["default"])

    call_command("unpublish_workflow", "retiring")

    assert check_live_version_steps(databases=["default"]) == []
    with system_context(reason="test retained publication evidence"):
        workflow.refresh_from_db()
        assert workflow.published_id is None
        versions = apps.get_model("workflows", "WorkflowVersion")._base_manager.filter(workflow=workflow)
        assert list(versions.values_list("number", flat=True)) == [1]
        runs = apps.get_model("workflows", "WorkflowRun")._base_manager.filter(version__workflow=workflow)
        assert list(runs.values_list("pk", flat=True)) == [run.pk]
        assert workflow.history.order_by("-history_id").values_list("published_id", flat=True)[0] is None


def test_the_live_version_check_passes_over_the_previous_release_schema(
    execution: tuple[object, object], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the start of ``migrate`` W003 reads no table or column a pending migration has yet to add."""
    from django.db import connections

    from angee.workflows.steps import Done, check_live_version_steps
    from angee.workflows.testing.drivers import load_workflow, register_steps

    class Retiring(Step[dict, dict, None]):
        key = "test_retiring_step"

        def run(self, ctx: StepContext) -> Settlement:
            return Done(output=ctx.input)

    admin, _sent = execution
    with register_steps(Retiring):
        document = {"nodes": {"entry": {"step": "test_retiring_step"}}}
        load_workflow(document, key="retiring", actor=admin, subject_model="")
    assert check_live_version_steps(databases=["default"])
    introspection = connections["default"].introspection
    described = introspection.get_table_description
    monkeypatch.setattr(introspection, "get_table_description", lambda cursor, table: [
        column for column in described(cursor, table) if column.name != "reference_admission"
    ])
    assert check_live_version_steps(databases=["default"]) == []
    monkeypatch.undo()
    monkeypatch.setattr(introspection, "table_names", lambda *args, **kwargs: [])
    assert check_live_version_steps(databases=["default"]) == []
