"""Review changes to the workflow engine's public Python contracts."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from dataclasses import fields

from django.apps import apps
from django.db import models
from django.db.models.deletion import PROTECT

import angee.workflows as workflows
from angee.base.models.refs import RecordRefMixin
from angee.workflows import runner as historical_runner
from angee.workflows.autoconfig import SETTINGS
from angee.workflows.execution import WorkflowExecutor, executor
from angee.workflows.managers import PublishResult
from angee.workflows.states import RunOrigin
from angee.workflows.steps import Settlement, Step
from angee.workflows.testing import drivers as test_drivers
from angee.workflows.triggers import RecordChanged, RecordChangedOptIn, TriggerGrantTarget, TriggerSource

EXPECTED_MODELS = (
    "HistoricalStepWatch HistoricalWorkflow StepAttempt StepRecord StepRun StepWatch Trigger TriggerEvent "
    "Workflow WorkflowRun WorkflowVersion"
)

EXPECTED_VERBS = {
    "StepAttempt.queryset": "close mark_effect_started",
    "StepRecord.queryset": "change_related_records",
    "StepRun.manager": "record_await retry_step",
    "StepRun.queryset": (
        "answered_decisions cancel_open changed_records claim collect_map due expire expired "
        "extend_deadline fail_attempt fenced for_map graph_rows holding in_active_runs item_counts nodes "
        "overdue_deliveries ready_for_delivery ready_stamps reserve_delivery return_delivery settle terminal_runs "
        "to_ready to_running to_succeeded to_waiting"
    ),
    "StepWatch.manager": "record_changes register wait_kind",
    "Trigger.manager": (
        "admit disable drain enable enable_preview lock_grants lock_stored reconcile_grants record_occurrences "
        "revoke_grant"
    ),
    "Trigger.queryset": "bulk_create update",
    "TriggerEvent.manager": "prune record_change record_changes record_occurrences skip_pending_occurrences",
    "TriggerEvent.queryset": "pending",
    "Workflow.manager": (
        "acquire_publication_hold authoring_outcomes install_definition publish published_step_config "
        "release_publication_hold save_draft save_identity verify_publication_hold"
    ),
    "Workflow.queryset": "bulk_create update",
    "WorkflowRun.manager": "cancel cancel_abandoned prune reap_interrupted reprocess start",
    "WorkflowRun.queryset": (
        "about about_filter blocking concerns for_subject lock_owned_runs lock_run lock_run_tree retention_candidates "
        "with_ancestors with_descendants working_on"
    ),
}

# Transitions the row owns.
EXPECTED_ROW_VERBS = {
    "WorkflowRun": "advance cancel_on_commit fail_advance reopen",
    "StepRun": "reap wake",
}

EXPECTED_TYPES = {
    "awaits": "AwaitRun AwaitRunConfig AwaitRunInput",
    "context": "StepContext",
    "maps": "Map MapInput MapItem",
    "decision_steps": "AskDecision DecisionConfig DecisionStep",
    "scheduling": "ExecutionLimits MissingWorkflowScheduler WorkflowScheduler",
    "steps": (
        "Ask AttemptRecord Done EmptyOutput Fail NextPage RetryPolicy Retryable Settlement Step StepMode Superseded "
        "Wait"
    ),
}

EXPECTED_RUNNER = tuple(
    f"WorkflowExecutor.{name}" for name in (
        "advance", "begin_effect", "cancel", "execute", "heartbeat", "raise_if_canceled", "reap", "record", "recover",
        "redispatch", "tick", "wake", "wake_decisions", "wake_records", "wake_runs",
    )
)

EXPECTED_TEST_DRIVERS = (
    "RunFactory", "decide", "load_workflow", "publish_draft", "register_steps",
    "replay_cancel", "replay_decision_wakes", "run_until", "start_run",
)


def _public_verbs(cls: type, base: type) -> tuple[str, ...]:
    """Count only addon-owned methods, including those behind generated managers."""
    return tuple(sorted({
        name
        for owner in cls.__mro__
        if owner.__module__.startswith("angee.workflows.") and issubclass(owner, base)
        for name, member in vars(owner).items()
        if not name.startswith("_") and (callable(member) or isinstance(member, (classmethod, staticmethod)))
    }))


def test_workflow_models_and_verbs() -> None:
    """Review additions and removals at the model and persistence boundary."""
    registered = {model.__name__: model for model in apps.get_app_config("workflows").get_models()}
    assert tuple(sorted(registered)) == tuple(EXPECTED_MODELS.split())

    verbs = {}
    for name, model in registered.items():
        manager = model._default_manager
        for owner, cls, base in (
            ("manager", type(manager), models.Manager),
            ("queryset", type(manager.all()), models.QuerySet),
        ):
            if names := _public_verbs(cls, base):
                verbs[f"{name}.{owner}"] = names
    assert verbs == {owner: tuple(names.split()) for owner, names in EXPECTED_VERBS.items()}
    for name, names in EXPECTED_ROW_VERBS.items():
        assert all(callable(getattr(registered[name], verb, None)) for verb in names.split()), name


def test_workflow_step_and_executor_surface() -> None:
    """Review the engine's public step types, settlements and executor verbs."""
    types = {}
    runner = []
    for module_info in pkgutil.iter_modules(workflows.__path__):
        if module_info.ispkg:
            continue
        module = importlib.import_module(f"angee.workflows.{module_info.name}")
        public_types = tuple(sorted(
            name for name, member in vars(module).items()
            if name.isidentifier() and not name.startswith("_")
            and inspect.isclass(member) and member.__module__ == module.__name__
            and (module_info.name in EXPECTED_TYPES or issubclass(member, (Step, Settlement)))
        ))
        if public_types:
            types[module_info.name] = public_types
        if module_info.name == "execution":
            runner = sorted(
                name for name, member in vars(module).items()
                if not name.startswith("_") and inspect.isfunction(member) and member.__module__ == module.__name__
            )
            runner.extend(
                f"{name}.{verb}"
                for name, cls in vars(module).items()
                if not name.startswith("_") and inspect.isclass(cls) and cls.__module__ == module.__name__
                for verb in _public_verbs(cls, object)
            )
    assert types == {module: tuple(names.split()) for module, names in EXPECTED_TYPES.items()}
    settlements = [member for member in Settlement.__subclasses__() if member.__module__ == Settlement.__module__]
    assert tuple(member.__name__ for member in settlements) == ("Done", "Wait", "NextPage", "Fail", "Ask")
    assert all("kind" not in member.__dataclass_fields__ for member in settlements)
    assert tuple(sorted(runner)) == EXPECTED_RUNNER


def test_workflow_setting_surface() -> None:
    assert {name for name in SETTINGS if name.startswith("ANGEE_WORKFLOW_")} == {
        "ANGEE_WORKFLOW_MAP_CONCURRENCY",
        "ANGEE_WORKFLOW_RETENTION_DAYS",
        "ANGEE_WORKFLOW_STEP_CLASSES",
        "ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES",
    }


def test_workflow_test_driver_surface() -> None:
    """Changes to the public test harness require an inventory edit."""
    public = tuple(sorted(
        name for name, member in vars(test_drivers).items()
        if not name.startswith("_") and getattr(member, "__module__", None) == test_drivers.__name__
        and (inspect.isfunction(member) or inspect.isclass(member))
    ))
    assert public == EXPECTED_TEST_DRIVERS


def test_workflow_publication_result_surface() -> None:
    """Publication reports a version and explicit republish targets."""
    assert tuple(field.name for field in fields(PublishResult)) == ("version", "dependents")


def test_run_origin_and_trigger_event_surface() -> None:
    """Admission has one stored origin and one protected link to its sole cause."""
    run = apps.get_model("workflows", "WorkflowRun")
    event = apps.get_model("workflows", "TriggerEvent")
    assert run._meta.get_field("origin").choices_enum is RunOrigin
    assert not isinstance(run._meta.get_field("origin"), models.GeneratedField)
    assert tuple(RunOrigin.values) == ("manual", "workflow", "reprocess", "trigger", "record")
    for name in ("parent_step", "reprocess_of", "trigger_event"):
        assert run._meta.get_field(name).remote_field.on_delete is PROTECT
    assert run._meta.get_field("trigger_event").one_to_one
    assert "run" not in {field.name for field in event._meta.get_fields()}
    assert event._meta.get_field("trigger").remote_field.on_delete is PROTECT
    assert {constraint.name for constraint in run._meta.constraints} >= {"workflows_run_origin_cause"}
    assert {constraint.name for constraint in event._meta.constraints} >= {"workflows_event_admission_evaluated"}
    assert {index.name for index in event._meta.indexes} >= {"workflows_event_pending"}


def test_trigger_principal_and_source_grant_surface() -> None:
    """A workflow owns a user principal and sources declare its grant scope."""
    workflow = apps.get_model("workflows", "Workflow")
    trigger = apps.get_model("workflows", "Trigger")
    assert workflow._meta.get_field("user").one_to_one
    assert workflow._meta.get_field("user").remote_field.on_delete is PROTECT
    assert isinstance(trigger._meta.get_field("granted_targets"), models.JSONField)
    assert issubclass(RecordChanged, TriggerSource)
    assert callable(TriggerSource.grant_targets)
    assert callable(RecordChangedOptIn.record_changed_grant_targets)
    assert tuple(TriggerGrantTarget.__dataclass_fields__) == (
        "resource", "relation", "grant_permission", "grant_resource",
    )


def test_step_evidence_uses_the_shared_record_reference() -> None:
    assert issubclass(apps.get_model("workflows", "StepRecord"), RecordRefMixin)


def test_historical_execution_imports_alias_their_owner() -> None:
    assert historical_runner.Runner is WorkflowExecutor
    assert historical_runner.runner is executor
