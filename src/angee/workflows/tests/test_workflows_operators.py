"""Workflow-wide operators compose the existing run and sharing policy owners."""

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import transaction
from rebac import system_context, to_subject_ref

from angee.base.identity import public_subject_ref
from angee.graphql import records
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from angee.workflows import schema as workflow_schema
from angee.workflows.steps import Retryable, StepMode
from angee.workflows.testing.drivers import load_workflow, replay_cancel, run_until, start_run
from angee.workflows.testing.steps import Echo, document
from angee.workflows.tests.test_workflows_cancel import cancellations

StepRun = apps.get_model("workflows", "StepRun")
Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


@pytest.fixture
def operator_run(execution):
    """A non-admin author delegates operation separately from starting and editing."""
    admin, _sent = execution
    author, starter, operator, other = (
        create_user(f"workflow-{role}", audience="member")
        for role in ("author", "commenter", "editor", "other-starter")
    )
    workflow = load_workflow(document("entry", step="reject"), key="operator-target", actor=admin)
    workflow.with_actor(admin).grant_record_access("manager", author)
    for actor in (starter, other):
        workflow.with_actor(author).grant_record_access("commenter", actor)
    workflow.with_actor(author).grant_record_access("editor", operator)
    run = start_run(workflow, actor=starter)
    return workflow, run, author, starter, operator, other


@pytest.fixture
def operator_schema():
    """Compose the resource metadata and IAM's existing record-access API."""
    parts = {
        key: [*workflow_schema.schemas["console"].get(key, ()), *records.schemas["console"].get(key, ())]
        for key in SCHEMA_PART_KEYS
    }
    return GraphQLSchemas([SchemaAddon({"console": parts})]).build("console")


def test_run_cancel_permission_separates_starter_writer_and_other_commenter(operator_run):
    """Point checks and actor-scoped rows agree on the run's cancellation policy."""
    workflow, run, _author, starter, operator, other = operator_run
    for actor, allowed in ((starter, True), (operator, True), (other, False)):
        assert workflow.with_actor(actor).has_access("read")
        assert workflow.with_actor(actor).has_access("comment")
        assert run.with_actor(actor).has_access("cancel") is allowed
        assert WorkflowRun.objects.with_actor(actor).with_action("cancel").filter(pk=run.pk).exists() is allowed


def test_workflow_editor_operates_its_workflow_without_sharing(operator_run, execution):
    workflow, run, _author, _starter, operator, other = operator_run
    unrelated = load_workflow(document("entry"), key="unrelated-operator-workflow", actor=execution[0])
    unrelated_run = start_run(unrelated, actor=execution[0])
    assert not operator.is_superuser
    assert workflow.with_actor(operator).has_access("read")
    assert workflow.with_actor(operator).has_access("comment")
    assert workflow.with_actor(operator).has_access("write")
    assert not workflow.with_actor(operator).has_access("share")
    assert set(Workflow.objects.with_actor(operator).values_list("pk", flat=True)) == {workflow.pk}
    assert set(WorkflowRun.objects.with_actor(operator).values_list("pk", flat=True)) == {run.pk}
    assert not unrelated_run.can_cancel(operator)
    assert workflow.with_actor(other).has_access("read")
    assert workflow.with_actor(other).has_access("comment")
    assert not workflow.with_actor(other).has_access("write")
    assert not run.can_cancel(other)
    assert run.can_cancel(operator)
    with pytest.raises(PermissionDenied):
        workflow.with_actor(operator).grant_record_access("editor", other)
    with pytest.raises(PermissionDenied):
        WorkflowRun.objects.cancel(run, actor=other)
    assert WorkflowRun.objects.cancel(run, actor=operator).canceled
    run.refresh_from_db()
    assert run.status == "canceled"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operator_wait", [False, True], ids=["retry", "resume"])
def test_starter_cannot_retry_or_resume_with_cancel(operator_run, execution, register_step, operator_wait):
    """Cancel access never becomes write when the console batches its run facts."""
    workflow, run, _author, starter, operator, _other = operator_run
    if operator_wait:
        class OperatorHold(Echo):
            key = "operator_hold"
            mode = StepMode.IO
            effect_idempotent = False

            def run(self, ctx):
                ctx.begin_effect()
                raise Retryable("The effect needs an operator's acknowledgement.")

        register_step(OperatorHold)
        admin, _sent = execution
        workflow = load_workflow(document("entry", step=OperatorHold.key), key="resume-target", actor=admin)
        workflow.with_actor(admin).grant_record_access("commenter", starter)
        workflow.with_actor(admin).grant_record_access("editor", operator)
        run = start_run(workflow, actor=starter)
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    assert step.status == ("waiting" if operator_wait else "failed")
    if operator_wait:
        assert step.waiting_kind == "error"
    assert not workflow.with_actor(starter).has_access("write")
    assert not run.with_actor(starter).has_access("read__error")
    WorkflowRun.prepare_cancel([run], starter)
    assert run.can_cancel(starter)
    assert not run.can_reprocess(starter)
    step.run = run
    assert not step.can_retry(starter)
    consent = {"accept_duplicate": True, "expected_attempt": step.attempt} if operator_wait else {}
    with pytest.raises(PermissionDenied, match="write"):
        StepRun.objects.retry_step(step, actor=starter, **consent)
    with pytest.raises(PermissionDenied, match="write"):
        WorkflowRun.objects.reprocess(run, actor=starter)
    assert step.can_retry(operator)
    assert StepRun.objects.retry_step(step, actor=operator, **consent).status == "ready"


def test_workflow_operator_retries_and_reprocesses_another_users_run(operator_run):
    _workflow, run, _author, starter, operator, other = operator_run
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    assert run.status == "failed" and step.can_retry(operator)
    assert not step.can_retry(other)
    with pytest.raises(PermissionDenied):
        StepRun.objects.retry_step(step, actor=other)
    retried = StepRun.objects.retry_step(step, actor=operator)
    assert retried.status == "ready"
    run_until(run)
    assert run.can_reprocess(operator) and not run.can_reprocess(other)
    with pytest.raises(PermissionDenied):
        WorkflowRun.objects.reprocess(run, actor=other)
    replacement = WorkflowRun.objects.reprocess(run, actor=operator)
    assert replacement.run_as_id == operator.pk != starter.pk
    assert replacement.reprocess_of_id == run.pk


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("revoke_before_delivery", [False, True])
def test_workflow_operator_deferred_cancel_rechecks_the_workflow_grant(
    operator_run, execution, revoke_before_delivery,
):
    workflow, run, author, _starter, operator, other = operator_run
    _admin, sent = execution
    with pytest.raises(PermissionDenied):
        run.cancel_on_commit(other)
    with transaction.atomic():
        run.cancel_on_commit(operator)
        assert cancellations(sent) == []
    assert len(cancellations(sent)) == 1
    if revoke_before_delivery:
        workflow.with_actor(author).revoke_record_access("editor", operator)
        with pytest.raises(PermissionDenied):
            replay_cancel(*cancellations(sent)[0])
    else:
        replay_cancel(*cancellations(sent)[0])
    run.refresh_from_db()
    assert run.status == ("running" if revoke_before_delivery else "canceled")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("role", ["starter", "operator", "other"])
def test_context_cancellation_uses_run_cancel_authority(operator_run, execution, register_step, role):
    _workflow, target, _author, starter, operator, other = operator_run
    admin, sent = execution
    actor = {"starter": starter, "operator": operator, "other": other}[role]
    authorized = role != "other"
    with system_context(reason="fixtures.load"):
        target.version.workflow.system_grant_record_access('viewer', other)

    class CancelTarget(Echo):
        key = "operator_cancel_target"

        def run(self, ctx):
            ctx.cancel_run(ctx.load(WorkflowRun, target.sqid))
            return ctx.done(ctx.input)

    register_step(CancelTarget)
    caller_workflow = load_workflow(document("entry", step=CancelTarget.key), key="operator-caller", actor=admin)
    caller_workflow.with_actor(admin).grant_record_access("commenter", actor)
    caller = start_run(caller_workflow, actor=actor)
    run_until(caller)
    assert caller.status == ("succeeded" if authorized else "failed")
    assert len(cancellations(sent)) == int(authorized)
    if authorized:
        replay_cancel(*cancellations(sent)[0])
    target.refresh_from_db()
    assert target.status == ("canceled" if authorized else "running")


def test_operator_grants_surface_beside_starters_through_shared_access_owner(operator_run, operator_schema):
    workflow, _run, author, _starter, operator, other = operator_run
    resource = next(item for item in operator_schema.angee_resources if item.model_label == "workflows.Workflow")
    relations = {item.relation: item for item in resource.grantable}
    assert relations["editor"].permission == relations["commenter"].permission == "share"
    assert {(item.type, item.relation) for item in relations["editor"].subjects} == {
        ("auth/user", None), ("auth/group", "member"),
    }
    query = """query($id: ID!) {
      record_access_options(target_type: "workflows/workflow", target_ids: [$id]) { relation permission }
      record_access(target_type: "workflows/workflow", target_ids: [$id]) { relation subject }
    }"""
    data = result_data(execute_schema(operator_schema, query, {"id": workflow.sqid}, user=author))
    assert {"relation": "editor", "permission": "share"} in data["record_access_options"]
    assert any(item["relation"] == "editor" for item in data["record_access"])
    mutation = """mutation($id: ID!, $subject: String!) {
      grant_record_access(target_type: "workflows/workflow", target_ids: [$id],
        relation: "editor", subject: $subject) { ok }
    }"""
    subject = str(public_subject_ref(to_subject_ref(other)))
    variables = {"id": workflow.sqid, "subject": subject}
    denied = result_data(execute_schema(operator_schema, mutation, variables, user=operator))
    assert not denied["grant_record_access"]["ok"]
    granted = result_data(execute_schema(operator_schema, mutation, variables, user=author))
    assert granted["grant_record_access"]["ok"]
