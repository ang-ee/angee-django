"""Native execution reads and manager-backed operator mutations under REBAC."""

from typing import Any
from uuid import uuid4

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from pydantic import BaseModel, Field
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.base.models.base import record_display_label
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows import schema as workflow_schema
from angee.workflows.definition import Definition
from angee.workflows.runner import runner
from angee.workflows.states import AttemptResult, RunStatus, StepRunStatus
from angee.workflows.steps import Step, StepMode
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows.testing.steps import Value, document

StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRecord = apps.get_model("workflows", "StepRecord")
StepRun = apps.get_model("workflows", "StepRun")
Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = pytest.mark.usefixtures("workflow_step_classes")


@pytest.fixture
def schema():
    """Compose the same console bucket the installed addon contributes."""

    parts = {key: tuple(workflow_schema.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS}
    return GraphQLSchemas([SchemaAddon({"console": parts})]).build("console")


@pytest.fixture
def callers(execution):
    """Separate workflow author, execution principal and unrelated requester."""

    admin, _sent = execution
    with system_context(reason="workflow GraphQL caller fixtures"):
        owner = get_user_model().objects.create_user(username="workflow-owner", audience="member")
        other = get_user_model().objects.create_user(username="workflow-other", audience="member")
    return admin, owner, other


def action(schema, name, target, actor, *, attempt=None):
    """Send an operator request through the assembled GraphQL execution boundary."""

    declaration = ", $attempt: Int!" if attempt is not None else ""
    argument = ", attempt: $attempt" if attempt is not None else ""
    return execute_schema(
        schema,
        f"mutation($id: ID!{declaration}) {{ {name}(id: $id{argument}) {{ ok id }} }}",
        {"id": target.sqid, **({"attempt": attempt} if attempt is not None else {})},
        user=actor,
    )


def test_execution_resources_expose_reads_without_engine_crud(schema):
    """Resource metadata and roots provide no generic engine-row mutation path."""

    resources = {resource.model_label: resource for resource in schema.angee_resources}
    assert set(resources) == {
        "workflows.Workflow",
        "workflows.WorkflowVersion",
        "workflows.WorkflowRun",
        "workflows.StepRecord",
        "workflows.StepRun",
        "workflows.StepAttempt",
        "workflows.StepRecord",
        "workflows.Trigger",
        "workflows.TriggerEvent",
        "workflows.StepWatch",
    }
    fields = set(schema._schema.mutation_type.fields)
    assert fields == {
        "start_workflow_run",
        "start_workflow_run_without_subject",
        "cancel_workflow_run",
        "reprocess_workflow_run",
        "reprocess_workflow_run_from_step",
        "reprocess_workflow_run_from_step_accepting_duplicate",
        "retry_step",
        "retry_step_accepting_duplicate",
        "enable_workflow_trigger",
        "disable_workflow_trigger",
        "revoke_workflow_trigger_grant",
        # A workflow's identity is created and renamed here; its graph only through draft and publish.
        "insert_workflow_one",
        "update_workflow_by_pk",
        "insert_trigger_one",
        "update_trigger_by_pk",
        "delete_trigger_by_pk",
        "trigger_delete",
        "save_workflow_draft",
        "publish_workflow",
    }
    for name in ("workflow", "workflowversion", "workflowrun", "steprun", "stepattempt", "steprecord"):
        assert {name, f"{name}_by_pk", f"{name}_aggregate"} <= set(schema._schema.query_type.fields)
    assert "draft" in schema._schema.get_type("WorkflowType").fields
    assert "layout" in schema._schema.get_type("WorkflowType").fields
    for type_name, pair, obsolete in (
        ("WorkflowRunType", {"subject_model", "subject_id", "subject_label"}, set()),
        ("StepRecordType", {"record_model", "record_id"}, {"model_label"}),
        ("StepWatchType", {"record_model", "record_id"}, {"record_model_label", "record_public_id"}),
        ("TriggerEventType", {"record_model", "record_id"}, set()),
    ):
        fields = set(schema._schema.get_type(type_name).fields)
        assert pair <= fields
        assert not obsolete & fields


def test_workflow_commenters_read_each_others_execution_evidence(schema, callers, register_step):
    """Run, step, attempt and artifact reads inherit the same execution visibility."""

    admin, owner, other = callers

    class EvidenceStep(Step[Value, Value, None]):
        """Record a real artifact through the body context before settlement."""

        key = "graphql_evidence"

        def run(self, ctx):
            """Retain the run's public identity as neutral execution evidence."""
            ctx.record(ctx.run, label="Execution evidence")
            return ctx.done(ctx.input)

    register_step(EvidenceStep)
    workflow = load_workflow(document("entry", step=EvidenceStep.key), actor=admin)
    for actor in (owner, other):
        workflow.with_actor(admin).grant_record_access("commenter", actor)
    run = start_run(workflow, actor=owner, input={"value": 7})
    run_until(run)
    assert run.status == RunStatus.SUCCEEDED
    step = StepRun.system_queryset().get(run=run)
    attempt = StepAttempt.system_queryset().get(step_run=step)
    artifact = StepRecord.system_queryset().get(step_run=step)
    query = """{
      workflowrun { id origin run_as { id display_name } input output version { workflow { name } } }
      steprun { id node_key run { id } attempts { id } records { label } }
      stepattempt { id number result step_run { id } }
      steprecord { id label record_model record_id step_run { id } }
    }"""
    visible = result_data(execute_schema(schema, query, user=owner))
    assert visible["workflowrun"][0]["input"] == {"value": 7}
    assert visible["workflowrun"][0]["output"] == {"value": 7}
    assert visible["workflowrun"][0]["origin"] == "MANUAL"
    assert visible["workflowrun"][0]["run_as"] == {"id": owner.sqid, "display_name": str(owner)}
    assert visible["steprun"][0]["attempts"] == [{"id": attempt.sqid}]
    assert visible["steprecord"][0]["record_id"] == run.sqid
    assert visible["steprecord"][0]["record_model"] == "workflows.WorkflowRun"
    assert len(result_data(execute_schema(schema, query, user=other))["workflowrun"]) == 1
    for name, record in (("workflowrun", run), ("steprun", step), ("stepattempt", attempt), ("steprecord", artifact)):
        hidden = result_data(
            execute_schema(
                schema,
                f"query($id: String!) {{ {name}_by_pk(id: $id) {{ id }} }}",
                {"id": record.sqid},
                user=other,
            )
        )
        assert hidden == {f"{name}_by_pk": {"id": record.sqid}}
    with pytest.raises(PermissionDenied), transaction.atomic():
        StepRecord.objects.with_actor(owner).create(step_run=step, record=run, label="Forbidden insertion")

    labels = """{
      workflow { display_name }
      workflowversion { display_name }
      workflowrun { display_name }
      steprun { display_name }
      stepattempt { display_name }
      steprecord { display_name }
    }"""
    run_label = str(run)
    with CaptureQueriesContext(connection) as one:
        assert result_data(execute_schema(schema, labels, user=owner)) == {
            "workflow": [{"display_name": workflow.name}],
            "workflowversion": [{"display_name": "Version 1"}],
            "workflowrun": [{"display_name": run_label}],
            "steprun": [{"display_name": "Entry"}],
            "stepattempt": [{"display_name": "Attempt 1"}],
            "steprecord": [{"display_name": "Execution evidence"}],
        }
    second = start_run(workflow, actor=owner)
    run_until(second)
    with CaptureQueriesContext(connection) as many:
        expanded = result_data(execute_schema(schema, labels, user=owner))
    assert len(expanded["workflowrun"]) == len(expanded["steprecord"]) == 2
    assert len(many) == len(one)
    artifact.label = ""
    assert str(artifact) == artifact.sqid


def test_artifact_reference_is_redacted_for_run_reader_without_source_read(schema, callers, register_step):
    admin, owner, reader = callers
    source = vault_for(owner, name="Private artifact")

    class ArtifactStep(Step[Value, Value, None]):
        key = "private_artifact"

        def run(self, ctx):
            ctx.record(source, label="Private source")
            return ctx.done(ctx.input)

    register_step(ArtifactStep)
    workflow = load_workflow(document("entry", step=ArtifactStep.key), actor=admin)
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    run = start_run(workflow, actor=owner, input={"value": 1})
    run_until(run)
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access('viewer', reader)
    query = "{ steprecord { record_model record_id } steprun { records { record_model record_id } } }"
    hidden = {"record_model": None, "record_id": None}
    assert result_data(execute_schema(schema, query, user=reader)) == {
        "steprecord": [hidden],
        "steprun": [{"records": [hidden]}],
    }


def test_run_subject_label_follows_the_record_reference_proof(schema, callers):
    """A run reader who cannot read the subject sees no subject identity, its label included."""

    admin, owner, reader = callers
    workflow = load_workflow(document("entry"), key="subject_label", actor=admin, subject_model="knowledge.vault")
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    subject = vault_for(owner, name="Private subject")
    run = start_run(workflow, actor=owner, subject=subject)
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access('viewer', reader)
    query = "{ workflowrun { subject_model subject_id subject_label } }"
    assert result_data(execute_schema(schema, query, user=owner)) == {"workflowrun": [{
        "subject_model": subject._meta.label, "subject_id": subject.sqid,
        "subject_label": record_display_label(subject),
    }]}
    assert result_data(execute_schema(schema, query, user=reader)) == {"workflowrun": [{
        "subject_model": None, "subject_id": None, "subject_label": None,
    }]}


def test_run_subject_labels_cost_the_same_for_one_or_twenty_five_rows(schema, callers):
    """A run list reads its subjects' labels once per subject type, never once per row."""

    admin, owner, _ = callers
    workflow = load_workflow(document("entry"), key="subject_labels", actor=admin, subject_model="knowledge.vault")
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    subjects = [vault_for(owner, name=f"Labelled subject {index}") for index in range(25)]
    for subject in subjects:
        start_run(workflow, actor=owner, subject=subject)
    labels = {record_display_label(subject) for subject in subjects}
    query = "query($limit: Int!) { workflowrun(limit: $limit) { subject_label } }"
    counts = []
    for limit in (1, 25):
        with CaptureQueriesContext(connection) as queries:
            rows = result_data(execute_schema(schema, query, {"limit": limit}, user=owner))["workflowrun"]
        counts.append(len(queries))
        assert len(rows) == limit and {row["subject_label"] for row in rows} <= labels
    assert {row["subject_label"] for row in rows} == labels
    assert counts[0] == counts[1], counts


def test_run_input_reads_declared_mti_sources_under_their_own_permission(schema, callers, register_step):
    """Canonical retained edges neither hide a readable child nor authorize it by its parent."""
    from tests.mtidemo.models import MtiChild, MtiParent

    admin, owner, reader = callers
    with system_context(reason="workflow input MTI source fixture"):
        source = MtiChild.objects.create(title="Shared source", detail="Concrete source")
    write_relationships([
        RelationshipTuple(to_object_ref(source), "reader", to_subject_ref(owner)),
        RelationshipTuple(to_object_ref(source.mtiparent_ptr), "reader", to_subject_ref(owner)),
        RelationshipTuple(to_object_ref(source.mtiparent_ptr), "reader", to_subject_ref(reader)),
    ])

    class SourceInput(BaseModel):
        source: str = Field(json_schema_extra={"relation": {"resource": "mtidemo.MtiChild"}})
        note: str = "Retained text"

    class SourceStep(Step[SourceInput, SourceInput, None]):
        key = "concrete_input_source"

        def run(self, ctx):
            return ctx.done(ctx.input)

    register_step(SourceStep)
    workflow = load_workflow(document("entry", step=SourceStep.key), actor=admin)
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    run = start_run(workflow, actor=owner, input={"source": source.sqid})
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access('viewer', reader)
    retained = StepRecord.objects.with_actor(owner).get(run=run)
    assert retained.record_model_label == MtiParent._meta.label
    assert retained.record_public_id == source.sqid
    assert MtiParent.objects.with_actor(reader).filter(pk=source.pk).exists()
    assert not MtiChild.objects.with_actor(reader).filter(pk=source.pk).exists()
    query = "query($id: String!) { workflowrun_by_pk(id: $id) { input } }"

    def projected(actor):
        return result_data(execute_schema(schema, query, {"id": run.sqid}, user=actor))["workflowrun_by_pk"]["input"]

    assert projected(owner) == {"source": source.sqid, "note": "Retained text"}
    assert projected(reader) == {"source": None, "note": "Retained text"}
    write_relationships([RelationshipTuple(to_object_ref(source), "reader", to_subject_ref(reader))])
    assert projected(reader) == {"source": source.sqid, "note": "Retained text"}


def test_cancel_action_checks_requester_before_calling_owner(schema, callers):
    """An unrelated or anonymous requester cannot cancel another user's run."""

    admin, owner, other = callers
    workflow = load_workflow(document("entry"), actor=admin)
    for actor in (owner, other):
        workflow.with_actor(admin).grant_record_access("commenter", actor)
    run = start_run(workflow, actor=owner)
    assert not workflow.with_actor(owner).has_access("write")
    denied = result_data(action(schema, "cancel_workflow_run", run, other))
    assert not denied["cancel_workflow_run"]["ok"]
    assert action(schema, "cancel_workflow_run", run, None).errors
    assert WorkflowRun.system_queryset().get(pk=run.pk).status == RunStatus.RUNNING
    assert result_data(action(schema, "cancel_workflow_run", run, owner))["cancel_workflow_run"]["ok"]
    assert WorkflowRun.system_queryset().get(pk=run.pk).status == RunStatus.CANCELED


def test_reprocess_action_returns_replacement_id_and_operator_attribution(schema, callers):
    """Reprocessing delegates current-version admission and preserves its predecessor."""

    admin, owner, operator = callers
    workflow = load_workflow(document("entry"), actor=admin)
    for actor in (owner, operator):
        workflow.with_actor(admin).grant_record_access("commenter", actor)
    run = start_run(workflow, actor=owner, input={"value": 3})
    run_until(run)
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access("editor", operator)
    result = result_data(action(schema, "reprocess_workflow_run", run, operator))["reprocess_workflow_run"]
    assert result["ok"] and result["id"] != run.sqid
    replacement = WorkflowRun.system_queryset().get(reprocess_of=run)
    assert result["id"] == replacement.sqid
    assert replacement.run_as_id == operator.pk and replacement.input == run.input
    assert replacement.origin == "reprocess"
    rows = result_data(
        execute_schema(
            schema,
            "query($id: String!) { workflowrun_by_pk(id: $id) { origin reprocess_of { id } } }",
            {"id": replacement.sqid},
            user=operator,
        )
    )
    assert rows["workflowrun_by_pk"] == {"origin": "REPROCESS", "reprocess_of": {"id": run.sqid}}


def test_confirmation_without_attempt_is_refused(schema, callers):
    admin, _, _ = callers
    workflow = load_workflow(document("entry", step="reject"), actor=admin)
    run = start_run(workflow, actor=admin)
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    result = action(schema, "retry_step_accepting_duplicate", step, admin)
    assert result.errors and "attempt" in result.errors[0].message and "required" in result.errors[0].message
    step.refresh_from_db()
    assert step.status == StepRunStatus.FAILED


def test_retry_action_uses_run_permission_instead_of_engine_row_write(schema, callers):
    """A workflow editor can retry while persistence rejects actor writes to engine rows."""

    admin, owner, reader = callers
    workflow = load_workflow(document("entry", step="reject"), actor=admin)
    workflow.with_actor(admin).grant_record_access("editor", owner)
    run = start_run(workflow, actor=owner)
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access('viewer', reader)
    for name in ("retry_step", "retry_step_accepting_duplicate"):
        attempt = step.attempt if name == "retry_step_accepting_duplicate" else None
        assert not result_data(action(schema, name, step, reader, attempt=attempt))[name]["ok"]
        assert action(schema, name, step, None, attempt=attempt).errors
    assert StepRun.system_queryset().get(pk=step.pk).status == StepRunStatus.FAILED
    assert step.with_actor(owner).has_access("write")
    with pytest.raises(PermissionDenied, match="audited system scope"):
        StepRun.objects.with_actor(owner).filter(pk=step.pk).update(status=StepRunStatus.READY)
    assert result_data(action(schema, "retry_step", step, owner))["retry_step"]["ok"]
    assert StepRun.system_queryset().get(pk=step.pk).status == StepRunStatus.READY
    assert WorkflowRun.system_queryset().get(pk=run.pk).status == RunStatus.RUNNING


@pytest.mark.django_db(transaction=True)
def test_duplicate_retry_action_records_requesting_operator(schema, callers, register_step):
    """Only explicit acknowledgment permits retry after an uncertain external effect."""

    admin, owner, operator = callers

    class UncertainStep(Step[Value, Value, None]):
        """Time out after an external-effect marker on the initial attempt."""

        key = "graphql_uncertain"
        mode = StepMode.IO
        effect_idempotent = False

        def run(self, ctx):
            """Finish only the explicitly retried attempt."""
            if ctx.attempt.number == 1:
                ctx.begin_effect()
                raise TimeoutError()
            return ctx.done(ctx.input)

    register_step(UncertainStep)
    workflow = load_workflow(document("entry", step=UncertainStep.key), actor=admin)
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    run = start_run(workflow, actor=owner)
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access("editor", operator)
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    assert step.status == StepRunStatus.FAILED
    initial = StepAttempt.system_queryset().get(step_run=step)
    assert initial.result == AttemptResult.TIMED_OUT and initial.effect_started_at is not None
    facts = result_data(
        execute_schema(
            schema,
            """{
      workflowrun { version { id } can_reprocess step_runs { can_retry requires_duplicate_acknowledgement } }
    }""",
            user=operator,
        )
    )["workflowrun"]
    assert facts == [
        {
            "version": {"id": run.version.sqid},
            "can_reprocess": True,
            "step_runs": [{"can_retry": True, "requires_duplicate_acknowledgement": True}],
        }
    ]
    steps = result_data(execute_schema(
        schema,
        """query($id: String!) { workflowrun_by_pk(id: $id) {
          graph_step_runs { can_retry requires_duplicate_acknowledgement }
        } }""",
        {"id": run.sqid}, user=operator,
    ))["workflowrun_by_pk"]["graph_step_runs"]
    assert steps == [{"can_retry": True, "requires_duplicate_acknowledgement": True}]
    assert not result_data(action(schema, "retry_step", step, operator))["retry_step"]["ok"]
    confirm = "retry_step_accepting_duplicate"
    assert not result_data(action(schema, confirm, step, operator, attempt=step.attempt - 1))[confirm]["ok"]
    assert result_data(action(schema, confirm, step, operator, attempt=step.attempt))[confirm]["ok"]
    run_until(run)
    attempts = list(StepAttempt.system_queryset().filter(step_run=step).order_by("number"))
    assert [attempt.acknowledged_by_id for attempt in attempts] == [None, operator.pk]
    visible = result_data(
        execute_schema(
            schema,
            "{ stepattempt(order_by: {number: asc}) { number acknowledged_by } }",
            user=operator,
        )
    )
    assert visible["stepattempt"] == [
        {"number": 1, "acknowledged_by": None},
        {"number": 2, "acknowledged_by": operator.sqid},
    ]


def test_narrow_origin_and_actor_projection_does_not_fetch_each_run(schema, execution):
    """Computed execution identity declares its native optimizer field dependencies."""

    actor, _sent = execution
    workflow = load_workflow(document("entry"), actor=actor)
    counts = []
    for count in (1, 4):
        while WorkflowRun.system_queryset().count() < count:
            start_run(workflow, actor=actor)
        with CaptureQueriesContext(connection) as queries:
            data: dict[str, Any] = result_data(
                execute_schema(
                    schema,
                    "{ workflowrun { origin run_as { id display_name } display_name } }",
                    user=actor,
                )
            )
        assert len(data["workflowrun"]) == count
        counts.append(len(queries))
    assert counts[0] == counts[1]


def test_narrow_outcome_label_uses_published_vocabulary_without_row_queries(schema, execution):
    actor, _sent = execution
    workflow = load_workflow(document("entry"), actor=actor)
    counts = []
    for count in (1, 4):
        while WorkflowRun.system_queryset().count() < count:
            run_until(start_run(workflow, actor=actor))
        with CaptureQueriesContext(connection) as queries:
            data = result_data(execute_schema(schema, "{ workflowrun { outcome outcome_label } }", user=actor))
        assert data["workflowrun"] == [{"outcome": "done", "outcome_label": "Done"}] * count
        counts.append(len(queries))
    assert counts[0] == counts[1]


def test_narrow_step_run_relation_projection_does_not_fetch_each_foreign_key(schema, execution):
    """A selected forward relation includes its FK column in the parent query."""

    actor, _sent = execution
    workflow = load_workflow(document("entry"), actor=actor)
    counts = []
    for count in (1, 5):
        while StepRun.system_queryset().count() < count:
            run_until(start_run(workflow, actor=actor))
        with CaptureQueriesContext(connection) as queries:
            data = result_data(execute_schema(schema, "{ steprun { run { id } } }", user=actor))
        assert len(data["steprun"]) == count
        counts.append(len(queries))
    assert counts[0] == counts[1]


def test_run_validation_failure_retains_field_context(schema, execution, monkeypatch):
    """A run-level failure renders validation text without replacing successful step evidence."""
    actor, _sent = execution
    workflow = load_workflow(document("entry"), actor=actor)
    run = start_run(workflow, actor=actor)

    def invalid_result(*args, **kwargs):
        raise ValidationError({"result": "The result is no longer available."})

    monkeypatch.setattr(Definition, "result_for", invalid_result)
    run_until(run)
    assert run.status == RunStatus.FAILED
    assert result_data(
        execute_schema(
            schema,
            """{
      workflowrun { error }
      stepattempt { error result }
    }""",
            user=actor,
        )
    ) == {
        "workflowrun": [{"error": "result: The result is no longer available."}],
        "stepattempt": [{"error": "", "result": "SUCCEEDED"}],
    }


def test_terminal_cancel_reports_open_step_cleanup_without_claiming_run_cancellation(schema, execution):
    """Decision 38 leaves terminal facts intact and accurately reports row cleanup."""
    actor, _sent = execution
    workflow = load_workflow(
        {
            "nodes": {
                "entry": {"step": "echo", "next": {"done": ["failure", "remaining"]}},
                "failure": {"step": "reject"},
                "remaining": {"step": "echo"},
            }
        },
        actor=actor,
    )
    run = start_run(workflow, actor=actor)
    run_until(run)
    assert run.status == "failed"
    assert run.can_cancel(actor)
    retained = (run.status, run.outcome, run.output, run.error, run.finished_at)
    query = "mutation($id: ID!) { cancel_workflow_run(id: $id) { ok message } }"
    first = result_data(execute_schema(schema, query, {"id": run.sqid}, user=actor))
    assert first["cancel_workflow_run"] == {
        "ok": True,
        "message": "Run already finished; 1 open step canceled.",
    }
    second = result_data(execute_schema(schema, query, {"id": run.sqid}, user=actor))
    assert second["cancel_workflow_run"] == {"ok": True, "message": "Nothing to cancel."}
    run = WorkflowRun.system_queryset().get(pk=run.pk)
    assert (run.status, run.outcome, run.output, run.error, run.finished_at) == retained
    assert not run.can_cancel(actor)


def test_origin_enum_has_native_choice_labels(schema):
    """The stored origin uses the same labelled enum projection as its choices."""
    origin = schema._schema.get_type("RunOrigin")
    assert {key: value.description for key, value in origin.values.items()} == {
        "MANUAL": "Manual",
        "WORKFLOW": "Workflow",
        "REPROCESS": "Reprocess",
        "TRIGGER": "Trigger",
        "RECORD": "Record",
    }


@pytest.mark.parametrize("starter_write", [False, True], ids=["starter", "writer"])
@pytest.mark.parametrize(
    ("step_key", "settle", "cancel", "reprocess", "retry"),
    [
        ("echo", False, True, False, False),
        ("echo", True, False, True, False),
        ("reject", True, True, True, True),
        ("pause", True, True, False, False),
    ],
)
def test_viewer_facts_share_state_and_permission_owners(
    schema, callers, step_key, settle, cancel, reprocess, retry, starter_write,
):
    """Console cancellation follows cancel; recovery and diagnostics still follow write."""
    admin, owner, reader = callers
    workflow = load_workflow(document("entry", step=step_key), actor=admin)
    workflow.with_actor(admin).grant_record_access("editor" if starter_write else "commenter", owner)
    run = start_run(workflow, actor=owner)
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access('viewer', reader)
    row = StepRun.system_queryset().get(run=run)
    if settle:
        runner.execute(row.pk)
    query = """{
      workflowrun { permissions can_cancel can_reprocess step_runs { can_retry requires_duplicate_acknowledgement } }
    }"""
    for actor, expected in (
        (owner, (cancel, reprocess and starter_write, retry and starter_write)), (reader, (False, False, False)),
    ):
        data = result_data(execute_schema(schema, query, user=actor))["workflowrun"]
        assert data == [
            {
                "permissions": ["write"] if actor == owner and starter_write else [],
                "can_cancel": expected[0],
                "can_reprocess": expected[1],
                "step_runs": [{"can_retry": expected[2], "requires_duplicate_acknowledgement": False}],
            }
        ]


def test_error_routed_failure_does_not_offer_retry(schema, callers):
    """Routing an error consumes recovery even while its successor remains waiting."""
    admin, owner, _reader = callers
    workflow = load_workflow(
        {
            "nodes": {
                "entry": {"step": "reject", "next": {"error": "recovery"}},
                "recovery": {"step": "pause"},
            }
        },
        actor=admin,
    )
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    run = start_run(workflow, actor=owner)
    runner.execute(StepRun.system_queryset().get(run=run, node_key="entry").pk)
    data = result_data(
        execute_schema(
            schema,
            """{
      steprun(where: {node_key: {_eq: "entry"}}) { status can_retry }
    }""",
            user=owner,
        )
    )
    assert data["steprun"] == [{"status": "FAILED", "can_retry": False}]


def test_step_rows_follow_graph_order_even_when_database_order_differs(schema, callers):
    """Stored ranks survive out-of-order planning and a viewer-redacted version."""
    admin, owner, operator = callers
    workflow = load_workflow(
        {
            "nodes": {
                "start": {"step": "echo", "next": {"done": ["branch_a", "branch_b"]}},
                "branch_a": {"step": "echo", "next": {"done": "a_child"}},
                "branch_b": {"step": "echo", "next": {"done": "b_child"}},
                "a_child": {"step": "echo", "next": {"done": "finish"}},
                "b_child": {"step": "echo", "next": {"done": "finish"}},
                "finish": {"step": "echo", "join": "all", "input": {"from": "a_child"}},
            },
            "results": [{"from": "finish"}],
        },
        actor=admin,
    )
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    run = start_run(workflow, actor=owner)
    runner.execute(StepRun.system_queryset().get(run=run, node_key="start").pk)
    runner.execute(StepRun.system_queryset().get(run=run, node_key="branch_b").pk)
    run_until(run)
    assert run.status == "succeeded"
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access("editor", operator)
    rows = StepRun.system_queryset().filter(run=run)
    assert list(rows.order_by("pk").values_list("node_key", flat=True)) == [
        "start",
        "branch_a",
        "branch_b",
        "b_child",
        "a_child",
        "finish",
    ]
    expected = ["start", "branch_a", "branch_b", "a_child", "b_child", "finish"]
    assert list(rows.values_list("node_key", flat=True)) == expected
    for actor in (owner, operator):
        data = result_data(
            execute_schema(
                schema,
                """{
          workflowrun { version { id } step_runs { node_key } }
        }""",
                user=actor,
            )
        )["workflowrun"][0]
        assert [row["node_key"] for row in data["step_runs"]] == expected
        assert data["version"] == {"id": run.version.sqid}


@pytest.mark.parametrize("relation,visible", [("viewer", False), ("commenter", False), ("editor", True)])
def test_studio_native_field_reads_require_write_on_every_path_and_batch(
    schema, callers, monkeypatch, relation, visible
):
    """Zed redaction agrees on root, run, version and trigger reads at every list size."""
    from rebac import actor_context

    from angee.base.testing.packages import make_addon
    from angee.knowledge import schema as knowledge_schema
    from angee.workflows.testing.models import Trigger

    admin, editor, reader = callers
    discovered = GraphQLSchemas([make_addon(schemas=knowledge_schema.schemas)])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: discovered))

    def create(key):
        workflow = load_workflow(document("entry"), key=key, actor=admin, subject_model="knowledge.vault")
        workflow.with_actor(admin).grant_record_access(relation, reader)
        run = start_run(workflow, actor=admin, subject=vault_for(admin, name=key))
        with system_context(reason="fixtures.load"):
            run.version.workflow.system_grant_record_access('viewer', reader)
        with actor_context(admin):
            Trigger.objects.create(workflow=workflow, source="record_changed", model_label="knowledge.vault")
        return workflow

    workflow = create("studio_one")
    fields = "id permissions draft draft_revision layout"
    query = f"""query($id: String!) {{
      workflow_by_pk(id: $id) {{ {fields} }}
      workflow {{ {fields} }}
      workflowrun {{ version {{ workflow {{ {fields} }} }} }}
      workflowversion {{ workflow {{ {fields} }} }}
      trigger {{ workflow {{ {fields} }} }}
    }}"""
    with CaptureQueriesContext(connection) as one:
        data = result_data(execute_schema(schema, query, {"id": workflow.sqid}, user=reader))
    rows = [
        data["workflow_by_pk"],
        *data["workflow"],
        *(row["version"]["workflow"] for row in data["workflowrun"]),
        *(row["workflow"] for row in data["workflowversion"]),
        *(row["workflow"] for row in data["trigger"]),
    ]
    assert len(rows) == 5
    for row in rows:
        assert row["permissions"] == (
            {"viewer": ["read"], "commenter": ["comment", "read"],
             "editor": ["comment", "publish", "read", "write"]}[relation]
        )
        assert row["draft"] == (document("entry") if visible else None)
        assert row["draft_revision"] == (1 if visible else None)
        assert row["layout"] == ({} if visible else None)
    create("studio_two")
    with CaptureQueriesContext(connection) as many:
        larger = result_data(execute_schema(schema, query, {"id": workflow.sqid}, user=reader))
    assert len(larger["workflow"]) == 2
    assert len(many) == len(one)


def test_studio_save_conflict_precedes_validation_and_publish_checks_revision(schema, callers):
    """Native errors keep stale writes and stale publications from changing the row."""
    admin, editor, reader = callers
    workflow = load_workflow(document("entry"), actor=admin)
    workflow.with_actor(admin).grant_record_access("editor", editor)
    workflow.with_actor(admin).grant_record_access("viewer", reader)
    revision = workflow.draft_revision
    draft = document("renamed")
    query = """mutation($id: ID!, $draft: JSON!, $layout: JSON!, $revision: Int!) {
      save_workflow_draft(id: $id, draft: $draft, layout: $layout, expected_revision: $revision) {
        revision diagnostics { node path code message }
      }
    }"""
    variables = {"id": workflow.sqid, "draft": draft, "layout": {"renamed": [120, 80]}, "revision": revision}
    assert execute_schema(schema, query, variables, user=reader).errors
    saved = result_data(execute_schema(schema, query, variables, user=editor))["save_workflow_draft"]
    assert saved == {"revision": revision + 1, "diagnostics": []}
    variables["draft"] = {"invalid": True}
    stale = execute_schema(schema, query, variables, user=editor)
    assert stale.errors[0].extensions == {"code": "STALE_REVISION", "current_revision": revision + 1}
    assert Workflow.system_queryset().get(pk=workflow.pk).draft == draft
    publish = """mutation($id: ID!, $revision: Int!) {
      publish_workflow(id: $id, expected_revision: $revision) { number dependents document }
    }"""
    stale = execute_schema(schema, publish, {"id": workflow.sqid, "revision": revision}, user=editor)
    assert stale.errors[0].extensions["code"] == "STALE_REVISION"
    published = result_data(
        execute_schema(schema, publish, {"id": workflow.sqid, "revision": revision + 1}, user=editor)
    )
    assert published["publish_workflow"] == {
        "number": 2,
        "dependents": [],
        "document": Workflow.system_queryset().get(pk=workflow.pk).published.document,
    }
    unchanged = result_data(
        execute_schema(schema, publish, {"id": workflow.sqid, "revision": revision + 1}, user=editor)
    )
    assert unchanged == published
    variables["revision"] = revision + 1
    blocked = """mutation($id: ID!, $draft: JSON!, $layout: JSON!, $revision: Int!) {
      save_workflow_draft(id: $id, draft: $draft, layout: $layout, expected_revision: $revision) {
        ok revision summary diagnostics { code message }
      }
    }"""
    invalid = result_data(execute_schema(schema, blocked, variables, user=editor))["save_workflow_draft"]
    # A blocked save answers in band: nothing saved, the same revision, and the issues that block it.
    assert (invalid["ok"], invalid["revision"]) == (False, revision + 1)
    assert invalid["summary"].startswith("Not saved:") and invalid["diagnostics"]
    assert Workflow.system_queryset().get(pk=workflow.pk).draft == draft


def test_studio_outcomes_resolve_await_contracts_and_isolate_bad_nodes(schema, callers, register_step):
    """Monitor readers get real child outcomes and located per-node fallbacks."""
    from angee.workflows.awaits import AwaitRun

    class ChoiceConfig(BaseModel):
        minimum: int = Field(default=1, ge=1)
        outcome: str = "approved"

    class ConfiguredStep(Step[Value, Value, ChoiceConfig]):
        key = "configured_studio"
        internal = True

        @classmethod
        def outcomes_for(cls, config):
            return {config.outcome: "Selected outcome"}

    register_step(ConfiguredStep)
    register_step(AwaitRun)
    admin, editor, reader = callers
    child = load_workflow(
        {"nodes": {"entry": {"step": "echo"}}, "results": [{"from": "entry", "as": "accepted"}]},
        key="studio_child",
        actor=admin,
    )
    hidden = load_workflow(
        {"nodes": {"entry": {"step": "echo"}}, "results": [{"from": "entry", "as": "secret_outcome"}]},
        key="hidden",
        actor=admin,
    )
    assert not Workflow.objects.with_actor(reader).with_action("read").filter(pk=hidden.pk).exists()
    workflow = load_workflow(document("entry"), actor=admin)
    workflow.with_actor(admin).grant_record_access("viewer", reader)
    child.with_actor(admin).grant_record_access("viewer", reader)
    query = """query($id: ID!, $configuration: [WorkflowStepConfiguration!]!) {
      workflow_step_choices(id: $id) { key internal config_schema }
      workflow_step_outcomes(id: $id, configurations: $configuration) {
        node outcomes issues { node path code message }
      }
    }"""
    configurations = [
        {"node": "await-client", "step": "await_run", "config": {"expects": child.key}},
        {"node": "configured-client", "step": ConfiguredStep.key, "config": {"outcome": "accepted"}},
        {"node": "bad-config", "step": ConfiguredStep.key, "config": {"minimum": 0}},
        {"node": "bad-outcome", "step": ConfiguredStep.key, "config": {"outcome": "INVALID"}},
        {"node": "retired", "step": "retired", "config": {}},
        {"node": "hidden-child", "step": "await_run", "config": {"expects": "hidden"}},
        {"node": "missing-child", "step": "await_run", "config": {"expects": "missing"}},
    ]
    data = result_data(
        execute_schema(schema, query, {"id": workflow.sqid, "configuration": configurations}, user=reader)
    )
    choice = next(item for item in data["workflow_step_choices"] if item["key"] == ConfiguredStep.key)
    assert choice["internal"] and choice["config_schema"]["properties"]["minimum"]["minimum"] == 1
    by_id = {item["node"]: item for item in data["workflow_step_outcomes"]}
    assert "accepted" in by_id["await-client"]["outcomes"]
    assert by_id["configured-client"]["outcomes"] == {"accepted": "Selected outcome", "error": "Error"}
    for key in ("bad-config", "bad-outcome", "hidden-child"):
        assert by_id[key]["outcomes"]["error"] == "Error"
        assert by_id[key]["issues"] and by_id[key]["issues"][0]["node"] == key
    assert by_id["bad-outcome"]["issues"][0]["path"] == ["nodes", "bad-outcome", "step"]
    assert by_id["bad-outcome"]["issues"][0]["code"] == "outcome"
    saved = Workflow.objects.save_draft(
        workflow,
        draft={
            "nodes": {
                "bad_outcome": {"step": ConfiguredStep.key, "config": {"outcome": "INVALID"}},
            }
        },
        expected_revision=workflow.draft_revision,
        actor=admin,
    )
    outcome_issue = next(issue for issue in saved.issues if issue.code == "outcome")
    assert outcome_issue.path == ["nodes", "bad_outcome", "step"]
    assert outcome_issue.message == by_id["bad-outcome"]["issues"][0]["message"]
    assert by_id["hidden-child"]["outcomes"] == by_id["missing-child"]["outcomes"]
    assert "secret_outcome" not in str(by_id["hidden-child"])
    hidden_message = by_id["hidden-child"]["issues"][0]["message"].replace("hidden", "missing")
    assert hidden_message == by_id["missing-child"]["issues"][0]["message"]
    assert by_id["retired"]["outcomes"] == {} and by_id["retired"]["issues"][0]["code"] == "unknown_step"


def test_studio_success_keeps_nonblocking_config_diagnostics_and_publish_validation(schema, callers, register_step):
    class Configuration(BaseModel):
        minimum: int = Field(ge=1)

    class Configured(Step[Value, Value, Configuration]):
        key = "studio_validation"

    register_step(Configured)
    admin, editor, reader = callers
    workflow = load_workflow(document("entry"), actor=admin)
    draft = document("entry", step=Configured.key)
    draft["nodes"]["entry"]["config"] = {"minimum": 0}
    saved = result_data(
        execute_schema(
            schema,
            """mutation($id: ID!, $draft: JSON!, $revision: Int!) {
          save_workflow_draft(id: $id, draft: $draft, layout: {}, expected_revision: $revision) {
            revision diagnostics { node path code message }
          }
        }""",
            {"id": workflow.sqid, "draft": draft, "revision": workflow.draft_revision},
            user=admin,
        )
    )["save_workflow_draft"]
    assert len(saved["diagnostics"]) == 1
    assert saved["diagnostics"][0]["path"] == ["nodes", "entry", "config", "minimum"]
    published = execute_schema(
        schema,
        "mutation($id: ID!, $revision: Int!) { publish_workflow(id: $id, expected_revision: $revision) { number } }",
        {"id": workflow.sqid, "revision": saved["revision"]},
        user=admin,
    )
    assert published.errors[0].extensions["code"] == "VALIDATION"
    assert "nodes.entry.config.minimum" in published.errors[0].extensions["validationErrors"]


def test_studio_registry_projection_resolves_and_builds_each_choice_once(monkeypatch, register_step):
    """The rowless projection passes one resolved class to the common choice owner."""
    from angee.base import implementations as impl_owner
    from angee.base.implementations import resolve_all_impl_classes
    from angee.workflows.schema import WorkflowStepChoice

    class Projected(Step[Value, Value, None]):
        key = "studio_projected"

    register_step(Projected)
    resolve = impl_owner.resolve_impl_class
    build = Projected.choice
    resolved = []
    built = []

    def resolve_once(base, key):
        resolved.append(key)
        return resolve(base, key)

    def build_once(cls):
        built.append(cls)
        return build()

    monkeypatch.setattr(impl_owner, "resolve_impl_class", resolve_once)
    monkeypatch.setattr(Projected, "choice", classmethod(build_once))
    choices = [WorkflowStepChoice.from_step(step) for step in resolve_all_impl_classes(Step)]
    assert resolved.count(Projected.key) == 1
    assert built == [Projected]
    projected = next(choice for choice in choices if choice.key == Projected.key)
    assert projected.defaults == build().defaults
    assert projected.outcomes == {"done": "Done", "error": "Error"}


def test_step_choices_carry_summary_and_contracts(register_step) -> None:
    """The palette reads each step's summary and contracts; config-shaped contracts say so."""
    from angee.base.implementations import resolve_all_impl_classes
    from angee.workflows.schema import WorkflowStepChoice

    class Described(Step[Value, Value, None]):
        key = "studio_described"
        summary = "Echo one value."

    register_step(Described)
    choices = {choice.key: choice for choice in (
        WorkflowStepChoice.from_step(step) for step in resolve_all_impl_classes(Step)
    )}
    described = choices["studio_described"]
    assert described.summary == "Echo one value."
    assert described.input_schema == Described.input_schema()
    assert described.output_schema == Described.output_schema()
    assert described.schema_depends_on_config is False
    awaited = choices["await_run"]
    assert awaited.schema_depends_on_config is True
    assert awaited.output_schema is None


def test_step_choices_search_matches_key_label_category_and_summary(schema, callers, register_step) -> None:
    """A reader finds steps by one word, without case, across key, label, category and summary."""

    class Described(Step[Value, Value, None]):
        key = "studio_searchable"
        summary = "Ping a REMOTE Beacon."

    register_step(Described)
    admin, _, reader = callers
    workflow = load_workflow(document("entry"), actor=admin)
    workflow.with_actor(admin).grant_record_access("viewer", reader)
    query = "query($id: ID!, $search: String) { workflow_step_choices(id: $id, search: $search) { key } }"

    def keys(search: str | None) -> set[str]:
        data = result_data(execute_schema(schema, query, {"id": workflow.sqid, "search": search}, user=reader))
        return {item["key"] for item in data["workflow_step_choices"]}

    everything = keys(None)
    assert Described.key in everything
    assert keys("remote beacon") == {Described.key}
    assert keys("STUDIO_SEARCH") == {Described.key}
    assert keys("  ") == everything
    assert keys("no step says this") == set()


@pytest.mark.parametrize("broken", ["retired", "tightened", "malformed"])
def test_broken_published_child_is_a_located_issue_for_query_save_and_publish(schema, callers, register_step, broken):
    from angee.workflows.awaits import AwaitRun

    class Config(BaseModel):
        minimum: int = 1

    class Child(Step[Value, Value, Config]):
        key = "studio_broken_child"

    register_step(Child)
    register_step(AwaitRun)
    admin, _, _ = callers
    child = load_workflow(
        {"nodes": {"entry": {"step": Child.key}}, "results": [{"from": "entry"}]}, key="broken_child", actor=admin
    )
    parent = load_workflow(document("entry"), actor=admin)
    if broken == "retired":
        from django.conf import settings

        settings.ANGEE_WORKFLOW_STEP_CLASSES.pop(Child.key)
    elif broken == "malformed":
        with system_context(reason="test historical published document no longer parses"):
            version = type(child.published).objects.create(
                workflow=child,
                number=2,
                document={"nodes": []},
                content_hash="historical",
            )
            Workflow.system_queryset().filter(pk=child.pk).update(published=version)
    else:

        class Tightened(BaseModel):
            minimum: int = Field(ge=2)

        Child.config_model = Tightened
    draft = {"nodes": {"awaited": {"step": "await_run", "config": {"expects": child.key}}}}
    query = """query($id: ID!, $configurations: [WorkflowStepConfiguration!]!) {
      workflow_step_outcomes(id: $id, configurations: $configurations) {
        node outcomes issues { node path code message }
      }
    }"""
    data = result_data(
        execute_schema(
            schema,
            query,
            {
                "id": parent.sqid,
                "configurations": [
                    {"node": "awaited", "step": "await_run", "config": {"expects": child.key}},
                ],
            },
            user=admin,
        )
    )["workflow_step_outcomes"][0]
    assert data["issues"][0]["code"] == "expected_workflow"
    assert data["issues"][0]["path"] == ["nodes", "awaited", "config", "expects"]
    saved = Workflow.objects.save_draft(parent, draft=draft, expected_revision=parent.draft_revision, actor=admin)
    assert any(issue.code == "expected_workflow" for issue in saved.issues)
    with pytest.raises(ValidationError, match="invalid published contract"):
        Workflow.objects.publish(parent, expected_revision=saved.revision, actor=admin)


def test_await_resolution_is_batched_and_configurations_are_bounded(callers, register_step):
    from angee.workflows.awaits import AwaitRun

    register_step(AwaitRun)
    admin, _, _ = callers
    children = [load_workflow(document("entry"), key=f"batch_{index}", actor=admin) for index in range(3)]

    def entries(count):
        return [
            {"node": f"node_{index}", "step": "await_run", "config": {"expects": children[index % 3].key}}
            for index in range(count)
        ]

    with CaptureQueriesContext(connection) as one:
        Workflow.objects.authoring_outcomes(entries(1), actor=admin)
    with CaptureQueriesContext(connection) as many:
        Workflow.objects.authoring_outcomes(entries(10), actor=admin)
    assert len(many) == len(one)
    version_table = Workflow._meta.get_field("published").related_model._meta.db_table
    contract_queries = [query for query in many if f'JOIN "{version_table}"' in query["sql"]]
    assert len(contract_queries) == 1
    with pytest.raises(ValidationError, match="100"):
        Workflow.objects.authoring_outcomes(entries(101), actor=admin)


@pytest.mark.parametrize("config", [[], "invalid", 1])
def test_outcome_configuration_wire_shape_errors_are_located_native_validation(schema, callers, config):
    admin, _, _ = callers
    workflow = load_workflow(document("entry"), actor=admin)
    query = """query($id: ID!, $configurations: [WorkflowStepConfiguration!]!) {
      workflow_step_outcomes(id: $id, configurations: $configurations) { node outcomes }
    }"""
    result = execute_schema(
        schema,
        query,
        {
            "id": workflow.sqid,
            "configurations": [
                {"node": "valid", "step": "echo", "config": {}},
                {"node": "bad", "step": "echo", "config": config},
            ],
        },
        user=admin,
    )
    assert result.errors[0].extensions["code"] == "VALIDATION"
    assert "configurations.1.config" in result.errors[0].extensions["validationErrors"]


def test_outcome_configuration_bound_and_entry_errors_share_the_manager_adapter(schema, callers):
    admin, _, _ = callers
    workflow = load_workflow(document("entry"), actor=admin)
    query = """query($id: ID!, $configurations: [WorkflowStepConfiguration!]!) {
      workflow_step_outcomes(id: $id, configurations: $configurations) { node outcomes }
    }"""
    result = execute_schema(
        schema,
        query,
        {
            "id": workflow.sqid,
            "configurations": [{"node": str(index), "step": "echo", "config": []} for index in range(101)],
        },
        user=admin,
    )
    assert result.errors[0].extensions["code"] == "VALIDATION"
    assert "100" in str(result.errors[0].extensions["validationErrors"]["configurations"])


def execute_start_on_record(schema, workflow, subject, actor, *, input=None, request_key=None):
    """Execute the public record verb with the client's admission identity."""
    return execute_schema(
        schema,
        """mutation(
      $workflow: ID!, $subject: WorkflowRunSubjectInput!, $input: JSON!, $key: String!
    ) {
      start_workflow_run(workflow_id: $workflow, subject: $subject, input: $input, request_key: $key) {
        ok message id validation_errors
      }
    }""",
        {
            "workflow": workflow.sqid,
            "subject": {"model": subject._meta.label, "id": subject.sqid},
            "input": {} if input is None else input,
            "key": request_key or str(uuid4()),
        },
        user=actor,
    )


def start_on_record(schema, workflow, subject, actor, *, input=None, request_key=None):
    """Use the public record verb with the client's admission identity."""
    return result_data(
        execute_start_on_record(schema, workflow, subject, actor, input=input, request_key=request_key)
    )["start_workflow_run"]


def test_record_start_as_starter_replays_the_same_request(schema, callers):
    admin, actor, _ = callers
    subject = vault_for(actor)
    workflow = load_workflow(document("entry"), actor=admin, subject_model=subject._meta.label)
    workflow.with_actor(admin).grant_record_access("commenter", actor)
    key = str(uuid4())
    started = start_on_record(schema, workflow, subject, actor, request_key=key)
    assert started["ok"] and started["message"] == f"{workflow.name} started"
    assert start_on_record(schema, workflow, subject, actor, request_key=key) == started
    run = WorkflowRun.objects.with_actor(actor).get()
    assert (run.sqid, run.run_as_id, run.subject_object_id) == (started["id"], actor.pk, subject.pk)
    # A reused key with other content is the keyed creates' conflict, not a validation refusal.
    conflict = execute_start_on_record(schema, workflow, subject, actor, input={"value": 1}, request_key=key)
    assert conflict.errors[0].extensions == {"code": "CREATION_KEY_CONFLICT"}
    assert WorkflowRun.system_queryset().count() == 1


@pytest.mark.parametrize("refusal", ["start", "subject", "model", "input", "publication"])
def test_record_start_refuses_unavailable_or_invalid_admission(schema, callers, refusal):
    admin, actor, other = callers
    subject = vault_for(other if refusal == "subject" else actor)
    workflow = load_workflow(
        document("entry"), actor=admin, subject_model=subject._meta.label, publish=refusal != "publication"
    )
    workflow.with_actor(admin).grant_record_access("viewer" if refusal == "start" else "commenter", actor)
    result = start_on_record(
        schema,
        workflow,
        workflow if refusal == "model" else subject,
        actor,
        input={"value": "invalid"} if refusal == "input" else {},
    )
    assert not result["ok"] and result["id"] is None
    assert not WorkflowRun.system_queryset().exists()
    if refusal == "input":
        assert result["validation_errors"]["input.value"]


def test_record_workflow_filters_list_only_published_startable_matching_workflows(schema, callers, register_step):
    admin, actor, outsider = callers
    subject = vault_for(actor)

    class Inputs(BaseModel):
        source_id: str = Field(json_schema_extra={"relation": {"resource": "knowledge.Vault"}})

    class RecordInput(Step[Inputs, Value, None]):
        key = "record_action_input"

    register_step(RecordInput)
    for key, model, published, grant in (
        ("offered", subject._meta.label, True, "commenter"),
        ("unpublished", subject._meta.label, False, "commenter"),
        ("wrong_model", Workflow._meta.label, True, "commenter"),
        ("viewer_only", subject._meta.label, True, "viewer"),
    ):
        workflow = load_workflow(
            document("entry", step=RecordInput.key), key=key, actor=admin, subject_model=model, publish=published
        )
        workflow.with_actor(admin).grant_record_access(grant, actor)
    query = """query($models: [String!]!) {
      workflow(where: {subject_model: {_in: $models}, can_start: {_eq: true}, is_published: {_eq: true}}) {
        id key permissions published { input_schema }
      }
    }"""
    variables = {"models": [subject._meta.label]}
    rows = result_data(execute_schema(schema, query, variables, user=actor))["workflow"]
    assert len(rows) == 1 and rows[0]["key"] == "offered" and rows[0]["permissions"] == ["comment", "read"]
    input_schema = rows[0]["published"]["input_schema"]
    assert input_schema["required"] == ["source_id"]
    assert input_schema["properties"]["source_id"]["relation"] == {"resource": "knowledge.Vault"}
    assert result_data(execute_schema(schema, query, variables, user=outsider))["workflow"] == []
    offered = Workflow.objects.with_actor(actor).get(key="offered")
    assert not start_on_record(schema, offered, subject, actor)["ok"]
    assert start_on_record(schema, offered, subject, actor, input={"source_id": subject.sqid})["ok"]


def test_published_graph_with_unregistered_steps_projects_no_start_contract(schema, callers):
    from angee.workflows.testing.drivers import register_steps

    admin, actor, _ = callers
    subject = vault_for(actor)

    class Retired(Step[Value, Value, None]):
        key = "record_action_retired"

    with register_steps(Retired):
        workflow = load_workflow(
            document("entry", step=Retired.key),
            key="retired",
            actor=admin,
            subject_model=subject._meta.label,
            publish=True,
        )
    workflow.with_actor(admin).grant_record_access("commenter", actor)
    rows = result_data(
        execute_schema(
            schema,
            """query($models: [String!]!) {
      workflow(where: {subject_model: {_in: $models}, can_start: {_eq: true}, is_published: {_eq: true}}) {
        key published { input_schema }
      }
    }""",
            {"models": [subject._meta.label]},
            user=actor,
        )
    )["workflow"]
    assert rows == [{"key": "retired", "published": {"input_schema": None}}]


def test_record_start_accepts_a_workflow_for_the_canonical_mti_ancestor(schema, callers):
    from tests.mtidemo.models import MtiChild, MtiParent

    admin, actor, _ = callers
    with system_context(reason="test manual workflow MTI subject"):
        subject = MtiChild.objects.create(title="Shared record", detail="Concrete record")
        write_relationships([RelationshipTuple(to_object_ref(subject), "reader", to_subject_ref(actor))])
    workflow = load_workflow(document("entry"), actor=admin, subject_model=MtiParent._meta.label)
    workflow.with_actor(admin).grant_record_access("commenter", actor)
    rows = result_data(
        execute_schema(
            schema,
            """query($models: [String!]!) {
      workflow(where: {subject_model: {_in: $models}, can_start: {_eq: true}, is_published: {_eq: true}}) { id }
    }""",
            {"models": [MtiParent._meta.label, MtiChild._meta.label]},
            user=actor,
        )
    )["workflow"]
    assert rows == [{"id": workflow.sqid}]
    assert start_on_record(schema, workflow, subject, actor)["ok"]
    assert WorkflowRun.objects.with_actor(actor).get().subject_model_class is MtiParent


def test_every_step_choice_names_an_icon() -> None:
    """The palette draws each step type's declared glyph; an undeclared step gets the workflows glyph."""
    from angee.base.implementations import resolve_all_impl_classes
    from angee.workflows.maps import Map

    assert all(step.choice().icon for step in resolve_all_impl_classes(Step))
    assert Map.choice().icon == "list-ordered"


@pytest.mark.django_db(transaction=True)
def test_an_admin_starts_a_workflow_with_key_name_and_description(execution: Any) -> None:
    """The Studio's New form creates the identity; the graph stays the Studio's draft, and others cannot create."""
    admin, _sent = execution
    schema = addon_schema(workflow_schema.schemas, "console")
    create = """mutation { insert_workflow_one(object: {
      key: "weekly_fixed", name: "Weekly summary", description: "Fixed URLs."
    }) { id key name description } }"""
    assert execute_schema(schema, create, user=create_user("workflow-outsider")).errors
    created = result_data(execute_schema(schema, create, user=admin))["insert_workflow_one"]
    assert {key: created[key] for key in ("key", "name", "description")} == {
        "key": "weekly_fixed", "name": "Weekly summary", "description": "Fixed URLs.",
    }
    row = Workflow.system_queryset().get(sqid=created["id"])
    assert (row.draft, row.published_id) == ({}, None)
    rename = """mutation($id: String!) {
      update_workflow_by_pk(pk_columns: {id: $id}, _set: {name: "Renamed"}) { name }
    }"""
    assert result_data(execute_schema(schema, rename, {"id": row.sqid}, user=admin))["update_workflow_by_pk"] == {
        "name": "Renamed"}
    rekey = """mutation($id: String!) { update_workflow_by_pk(pk_columns: {id: $id}, _set: {key: "other"}) { key } }"""
    assert execute_schema(schema, rekey, {"id": row.sqid}, user=admin).errors


@pytest.mark.django_db(transaction=True)
def test_the_subject_model_is_set_on_create_and_changes_only_until_a_version(execution: Any) -> None:
    """New takes an optional subject model; it stays editable until the first version, then is refused."""
    admin, _sent = execution
    schema = addon_schema(workflow_schema.schemas, "console")
    create = """mutation { insert_workflow_one(object: {
      key: "for_records", name: "For records", subject_model: "workflows.Workflow"
    }) { id subject_model editable_fields } }"""
    created = result_data(execute_schema(schema, create, user=admin))["insert_workflow_one"]
    assert created["subject_model"] == "workflows.Workflow"
    assert "subject_model" in created["editable_fields"]
    change = """mutation($id: String!, $model: String!) {
      update_workflow_by_pk(pk_columns: {id: $id}, _set: {subject_model: $model}) { subject_model }
    }"""
    changed = execute_schema(schema, change, {"id": created["id"], "model": "workflows.WorkflowRun"}, user=admin)
    assert result_data(changed)["update_workflow_by_pk"] == {"subject_model": "workflows.WorkflowRun"}

    versioned = load_workflow(
        document("entry"), key="versioned_subject", actor=admin, subject_model="workflows.Workflow",
    )
    read = """query($id: String!) { workflow_by_pk(id: $id) { editable_fields } }"""
    assert "subject_model" not in result_data(
        execute_schema(schema, read, {"id": versioned.sqid}, user=admin))["workflow_by_pk"]["editable_fields"]
    refused = execute_schema(schema, change, {"id": versioned.sqid, "model": "workflows.WorkflowRun"}, user=admin)
    assert refused.errors
    assert Workflow.system_queryset().get(pk=versioned.pk).subject_model == "workflows.Workflow"


def test_step_outcomes_give_each_node_its_configured_schemas(schema: Any, callers: Any) -> None:
    """An editor offers the fields a binding may name from the node's configured input and output."""
    admin, _, _ = callers
    workflow = load_workflow(document("entry"), actor=admin)
    query = """query($id: ID!, $configurations: [WorkflowStepConfiguration!]!) {
      workflow_step_outcomes(id: $id, configurations: $configurations) { node input_schema output_schema }
    }"""
    configurations = [
        {"node": "shape", "step": "transform_data",
         "config": {"inputs": ["source"], "fields": {"type": "object", "properties": {"title": {"type": "string"}}}}},
        {"node": "broken", "step": "transform_data", "config": {"limit": "many"}},
    ]
    by_id = {item["node"]: item for item in result_data(execute_schema(
        schema, query, {"id": workflow.sqid, "configurations": configurations}, user=admin))["workflow_step_outcomes"]}
    assert {"data", "source"} <= set(by_id["shape"]["input_schema"]["properties"])
    assert by_id["shape"]["output_schema"]["properties"]["items"]["type"] == "array"
    assert by_id["broken"]["input_schema"] is None and by_id["broken"]["output_schema"] is None


def test_a_workflow_without_a_subject_model_starts_with_no_subject(schema, callers):
    """The Studio's Run starts the published version with no record."""
    admin, actor, _ = callers
    workflow = load_workflow(document("entry"), actor=admin)
    workflow.with_actor(admin).grant_record_access("commenter", actor)
    query = """mutation($workflow: ID!, $key: String!) {
      start_workflow_run_without_subject(workflow_id: $workflow, input: {}, request_key: $key) { ok id }
    }"""
    started = result_data(execute_schema(schema, query, {"workflow": workflow.sqid, "key": str(uuid4())}, user=actor))
    run = WorkflowRun.objects.with_actor(actor).get(sqid=started["start_workflow_run_without_subject"]["id"])
    assert run.subject is None


def test_a_workflow_with_a_subject_model_refuses_a_start_without_its_record(schema, callers):
    admin, actor, _ = callers
    subject = vault_for(actor)
    workflow = load_workflow(document("entry"), actor=admin, subject_model=subject._meta.label)
    workflow.with_actor(admin).grant_record_access("commenter", actor)
    result = execute_schema(schema, """mutation($workflow: ID!) {
      start_workflow_run_without_subject(workflow_id: $workflow, input: {}, request_key: "k") { ok message }
    }""", {"workflow": workflow.sqid}, user=actor)
    refused = result_data(result)["start_workflow_run_without_subject"]
    assert refused["ok"] is False and "wrong model" in refused["message"]


def test_a_model_label_column_projects_the_shared_model_picker() -> None:
    """Every ModelLabelField classifies to the shared `modelLabel` widget; owners never name it."""
    from angee.graphql.data.resource_fields import is_resource_field_widget, resource_field_widget

    assert resource_field_widget(Workflow._meta.get_field("subject_model"), "scalar") == "modelLabel"
    trigger_model_label = apps.get_model("workflows", "Trigger")._meta.get_field("model_label")
    assert resource_field_widget(trigger_model_label, "scalar") == "modelLabel"
    assert is_resource_field_widget("modelLabel")


def test_a_step_run_projects_its_output_size_without_its_output(schema, callers):
    """A map's item list sizes each answer from ``output_size``; the answer is read one item at a time."""
    admin, owner, _operator = callers
    workflow = load_workflow(document("entry"), actor=admin)
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    run_until(start_run(workflow, actor=owner, input={"value": 3}))
    query = '{ steprun(where: {node_key: {_eq: "entry"}}) { output_size { kind count } } }'
    assert result_data(execute_schema(schema, query, user=owner))["steprun"] == [
        {"output_size": {"kind": "fields", "count": 1}},
    ]
