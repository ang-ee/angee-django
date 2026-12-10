"""One published reference policy follows admission, execution, settlement and replay."""

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from pydantic import BaseModel, ConfigDict, Field
from tests.referencepermissions.fixtures import grant, revoke
from tests.referencepermissions.fixtures import references as references
from tests.referencepermissions.models import Reference

from angee.base.testing.signals import observe
from angee.provenance.evidence import readable_evidence
from angee.workflows.definition import Definition
from angee.workflows.execution import executor
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import load_workflow, publish_draft, run_until, start_run

Run = apps.get_model("workflows", "WorkflowRun")
StepRun = apps.get_model("workflows", "StepRun")
StepRecord = apps.get_model("workflows", "StepRecord")
Selection = apps.get_model("referencepermissions", "Selection")


class ReferenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(json_schema_extra={"relation": {"resource": "referencepermissions.Reference"}})


class CiteReference(Step[ReferenceInput, None, None]):
    key = "test_cite_reference"

    def run(self, ctx):
        source = ctx.load(Reference, ctx.input.source)
        subject = ctx.subject_for_update()
        assert subject is not None
        ctx.record(source)
        ctx.record(subject)
        assert not Reference.objects.with_actor(ctx.actor).filter(pk__in=[source.pk, subject.pk]).exists()
        with pytest.raises(PermissionDenied):
            ctx.load(Reference, ctx.input.source, permission="write")
        return ctx.done() if ctx.state else ctx.wait(until=ctx.now, state={"cited": True})


@pytest.fixture
def reference_workflow(references, register_step, workflow_scheduler):
    r = references
    register_step(CiteReference)
    document = {
        "reference_permissions": {Reference._meta.label: "reference_read"},
        "nodes": {"cite": {"step": CiteReference.key}},
    }
    workflow = load_workflow(document, actor=r.admin, subject_model=Reference._meta.label)
    workflow.with_actor(r.admin).grant_record_access("commenter", r.service)
    grant(r.other, "referencer", r.service)
    return workflow, document


def start(r, workflow, **kwargs):
    return start_run(workflow, actor=r.service, subject=r.source, input={"source": r.other.public_id}, **kwargs)


def test_permission_is_pinned_across_execution_resume_republication_and_replay(references, reference_workflow):
    r = references
    workflow, document = reference_workflow
    run = start(r, workflow, request_key="reference-run")
    assert StepRecord.system_queryset().filter(run=run, step_run=None).count() == 2
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    assert step.status == StepRunStatus.WAITING
    assert StepRecord.system_queryset().filter(run=run, step_run=step).count() == 2
    publish_draft(workflow, draft={**document, "reference_permissions": {}}, actor=r.admin)
    replay = start(r, workflow, request_key="reference-run")
    assert replay.pk == run.pk and replay.version_id == run.version_id
    assert executor.wake() == 1
    run_until(run)
    assert run.status == RunStatus.SUCCEEDED
    assert StepRun.system_queryset().get(pk=step.pk).attempt == 2
    definition = run.policy_version.definition
    refs = definition.input_evidence(run.input)
    readable = readable_evidence(refs, r.service)
    assert definition.redacted_input(run.input, {ref.named_record for ref in readable}) == {"source": None}
    assert not Reference.objects.with_actor(r.service).filter(pk=r.child.pk).exists()
    with pytest.raises(PermissionDenied):
        start(r, workflow, request_key="new-version-uses-read")


@pytest.mark.parametrize("source", ["subject", "input"])
def test_revoked_references_refuse_replay_and_resumed_execution(references, reference_workflow, source):
    r = references
    workflow, _ = reference_workflow
    run = start(r, workflow, request_key="revocable")
    run_until(run)
    before = StepRecord.system_queryset().filter(run=run).count()
    revoke(r.source if source == "subject" else r.other, "referencer", r.service)
    with observe(Run) as events, pytest.raises(PermissionDenied):
        start(r, workflow, request_key="revocable")
    assert events == [] and Run.system_queryset().count() == 1
    assert executor.wake() == 1
    run_until(run)
    assert run.status == RunStatus.FAILED
    assert StepRecord.system_queryset().filter(run=run).count() == before


@pytest.mark.parametrize("source", ["subject", "input"])
def test_missing_reference_permission_leaves_no_run_or_link(references, reference_workflow, source):
    r = references
    workflow, _ = reference_workflow
    revoke(r.source if source == "subject" else r.other, "referencer", r.service)
    with observe(Run) as events, pytest.raises(PermissionDenied):
        start(r, workflow)
    assert events == []
    assert not Run.system_queryset().exists()
    assert not StepRecord.system_queryset().exists()


@pytest.mark.parametrize("declaration", [
    {"referencepermissions.Reference": "unknown"},
    {"missing.Model": "reference_read"},
    {"referencepermissions.Reference": ""},
    {"referencepermissions.Reference": "read", "referencepermissions.reference": "reference_read"},
])
def test_invalid_declared_permissions_cannot_be_published(references, reference_workflow, declaration):
    r = references
    workflow, document = reference_workflow
    invalid = {**document, "reference_permissions": declaration}
    _, issues = Definition.check(invalid)
    assert issues
    with pytest.raises(ValidationError):
        publish_draft(workflow, draft=invalid, actor=r.admin)
    assert not Run.system_queryset().exists()


def test_input_cannot_choose_its_reference_permission(references, reference_workflow):
    r = references
    workflow, _ = reference_workflow
    with pytest.raises(ValidationError):
        start_run(workflow, actor=r.service, subject=r.source, input={
            "source": r.other.public_id, "reference_permissions": {Reference._meta.label: "reference_read"},
        })
    assert not Run.system_queryset().exists()


def test_revocation_before_recording_rolls_back_the_body(references, register_step, workflow_scheduler):
    r = references

    class RevokeBeforeRecord(Step[None, None, None]):
        key = "test_revoke_before_record"

        def run(self, ctx):
            selection = ctx.subject_for_update()
            selection.name = "Must roll back"
            selection.save(update_fields=["name"])
            revoke(r.source, "referencer", ctx.actor)
            ctx.record(r.source)
            return ctx.done()

    register_step(RevokeBeforeRecord)
    workflow = load_workflow({
        "reference_permissions": {Reference._meta.label: "reference_read"},
        "nodes": {"record": {"step": RevokeBeforeRecord.key}},
    }, actor=r.admin, subject_model=Selection._meta.label)
    workflow.with_actor(r.admin).grant_record_access("commenter", r.service)
    run = start_run(workflow, actor=r.service, subject=r.selection)
    run_until(run)
    assert run.status == RunStatus.FAILED
    assert Selection.system_queryset().get(pk=r.selection.pk).name == "Choose"
    assert not StepRecord.system_queryset().filter(run=run, step_run__isnull=False).exists()
