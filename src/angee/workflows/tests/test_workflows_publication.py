"""Workflow publication and admission contracts."""

import pytest
from django.apps import apps
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import models
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from rebac import SubjectRef, actor_context

from angee.workflows.definition import DefinitionInvalid
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import load_workflow
from angee.workflows.testing.steps import Echo, Value, document

Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")
WorkflowVersion = apps.get_model("workflows", "WorkflowVersion")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


class RevisedInput(BaseModel):
    """A later publication adds a mandatory request field."""

    value: int
    label: str


class RevisedEcho(Step[RevisedInput, Value, None]):
    """A later graph contract on the same workflow identity."""

    key = "revised_echo"

    def run(self, ctx):
        """Complete only after the new input contract has been admitted."""
        return ctx.done({"value": ctx.input.value})


class AdmittedConfig(BaseModel):
    """A config field that admits its value for the actor in its validation context."""

    model_config = ConfigDict(extra="forbid")
    target: str | None = None

    @field_validator("target")
    @classmethod
    def admitted(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Refuse ``refused`` only when validated for an actor."""
        if value == "refused" and (info.context or {}).get("actor") is not None:
            raise ValueError("This actor cannot use the target.")
        return value


class AdmittedEcho(Step[Value, Value, AdmittedConfig]):
    """Echo whose config admits its target for the saving actor."""

    key = "admitted_echo"

    def run(self, ctx):
        """Complete with the input value."""
        return ctx.done({"value": ctx.input.value})


class ResultPayload(BaseModel):
    """An output envelope with an omittable leaf."""

    value: int
    optional: int = 0


class ResultSource(BaseModel):
    """Nested source paths exercise publication's presence guarantees."""

    required: ResultPayload
    optional: ResultPayload = Field(default_factory=lambda: ResultPayload(value=0))


class ResultEcho(Step[ResultSource, ResultSource, None]):
    """A typed source for whole-result publication checks."""

    key = "result_echo"


class VaultEcho(Echo):
    """The original graph requires a knowledge record as its subject."""

    key = "vault_echo"
    subject = "knowledge.vault"


class WorkflowEcho(Echo):
    """A graph requiring a workflow record needs a different identity."""

    key = "workflow_echo"
    subject = "workflows.workflow"


def test_non_user_editor_cannot_create_a_system_installed_publication(execution):
    actor, _sent = execution
    workflow = load_workflow(document("entry"), key="group-publication", actor=actor, publish=False)
    with actor_context(actor):
        group = Group.objects.create(name="Workflow publishing editors")
        publisher = SubjectRef.of("auth/group", str(group.pk), "member")
        workflow.with_actor(actor).grant_record_access("editor", publisher)
    assert workflow.with_actor(publisher).has_access("write")
    with pytest.raises(ValidationError, match="user-backed actor"):
        Workflow.objects.publish(workflow, expected_revision=workflow.draft_revision, actor=publisher)
    assert not WorkflowVersion.system_queryset().filter(workflow=workflow).exists()
    workflow.refresh_from_db()
    assert workflow.published_id is None


def test_request_key_replays_original_admission_after_publication(execution, register_step):
    """A stronger current input contract never invalidates a keyed earlier start."""
    actor, _ = execution
    register_step(RevisedEcho)
    workflow = load_workflow(document("entry"), key="request_publication", actor=actor)
    original = WorkflowRun.objects.start(workflow, actor=actor, input={"value": 1}, request_key="test:original")
    saved = Workflow.objects.save_draft(
        workflow,
        draft=document("entry", step="revised_echo"),
        expected_revision=workflow.draft_revision,
        actor=actor,
    )
    assert not saved.issues
    version = Workflow.objects.publish(
        workflow,
        expected_revision=Workflow.system_queryset().values_list("draft_revision", flat=True).get(pk=workflow.pk),
        actor=actor,
    ).version
    assert version.pk != original.version_id
    replay = WorkflowRun.objects.start(workflow, actor=actor, input={"value": 1}, request_key="test:original")
    assert replay.pk == original.pk
    assert replay.version_id == original.version_id
    assert replay.input == {"value": 1}
    assert WorkflowRun.system_queryset().filter(request_key="test:original").count() == 1
    with pytest.raises(ValidationError):
        WorkflowRun.objects.start(workflow, actor=actor, input={"value": 1})


def test_saving_and_publishing_admit_config_values_for_the_actor(execution, register_step):
    """A user's draft validates each config with the actor in context; runs and installs do not."""
    actor, _ = execution
    register_step(AdmittedEcho)
    draft = {**document("entry", step="admitted_echo")}
    draft["nodes"]["entry"]["config"] = {"target": "refused"}
    workflow = load_workflow(document("entry", step="admitted_echo"), key="admitted_config", actor=actor, publish=False)
    saved = Workflow.objects.save_draft(workflow, draft=draft, expected_revision=workflow.draft_revision, actor=actor)
    assert [(issue.code, issue.path, issue.message) for issue in saved.issues] == [
        ("config_reference", ["nodes", "entry", "config", "target"], "Value error, This actor cannot use the target."),
    ]
    with pytest.raises(DefinitionInvalid) as refused:
        Workflow.objects.publish(workflow, expected_revision=saved.revision, actor=actor)
    assert [issue.code for issue in refused.value.issues] == ["config_reference"]
    draft["nodes"]["entry"]["config"] = {"target": "admitted"}
    saved = Workflow.objects.save_draft(workflow, draft=draft, expected_revision=saved.revision, actor=actor)
    assert not saved.issues
    assert Workflow.objects.publish(workflow, expected_revision=saved.revision, actor=actor).version


def test_published_step_config_reads_the_published_node_only(execution, register_step):
    """Absent, unpublished and stepless workflows answer None; a published node its parsed config."""
    actor, _ = execution
    register_step(AdmittedEcho)
    draft = document("entry", step="admitted_echo")
    draft["nodes"]["entry"]["config"] = {"target": "admitted"}
    assert Workflow.objects.published_step_config("step_config", "admitted_echo") is None
    workflow = load_workflow(draft, key="step_config", actor=actor, publish=False)
    assert Workflow.objects.published_step_config("step_config", "admitted_echo") is None
    Workflow.objects.publish(
        workflow, expected_revision=Workflow.system_queryset().values_list("draft_revision", flat=True).get(
            pk=workflow.pk,
        ), actor=actor,
    )
    assert Workflow.objects.published_step_config("step_config", "admitted_echo") == AdmittedConfig(target="admitted")
    assert Workflow.objects.published_step_config("step_config", "echo") is None


@pytest.mark.parametrize("outcome", ["done", "left", "right", "error"])
def test_publication_rejects_empty_target_lists(execution, outcome):
    """Every next entry declares an edge; ending a branch requires omission."""
    actor, _ = execution
    workflow = Workflow.objects.install_definition(
        key="empty_targets",
        name="Empty targets",
        draft={"nodes": {"entry": {"step": "route", "next": {outcome: []}}}},
        publish=False,
        actor=actor,
    )
    with pytest.raises(DefinitionInvalid) as caught:
        Workflow.objects.publish(
            workflow,
            expected_revision=Workflow.system_queryset().values_list("draft_revision", flat=True).get(pk=workflow.pk),
            actor=actor,
        )
    assert any(
        issue.code == "target"
        and issue.path == ["nodes", "entry", "next", outcome]
        and "at least one target" in issue.message
        for issue in caught.value.issues
    )
    assert not WorkflowVersion.system_queryset().exists()


def test_result_projection_rejects_nonproducer_whole_object_at_publish(execution):
    """A result cannot bind its whole output to an independently skipped branch."""
    actor, _ = execution
    with pytest.raises(DefinitionInvalid) as caught:
        load_workflow(
            {
                "nodes": {
                    "choose": {
                        "step": "route", "config": {"outcome": "left"},
                        "next": {"left": "left", "right": "right"},
                    },
                    "left": {"step": "echo"},
                    "right": {"step": "echo"},
                },
                "results": [{"from": "left", "output": {"from": "right"}}],
            },
            key="missing_result", actor=actor,
        )
    assert caught.value.issues
    assert not WorkflowVersion.system_queryset().exists()


@pytest.mark.parametrize("source", ["entry", "input"])
@pytest.mark.parametrize(
    "when,path,reason",
    [(["error"], [], "error outcome"),
     (None, ["optional", "value"], "required at every level"),
     (None, ["required", "optional"], "required at every level")],
)
def test_whole_result_rejections_block_publication(execution, register_step, source, when, path, reason):
    """Invalid whole bindings cannot produce a version through the production publisher."""
    actor, _ = execution
    register_step(ResultEcho)
    draft = document("entry", step="result_echo")
    draft["results"] = [{
        "from": "entry", "output": {"from": source, "path": path},
        **({"when": when} if when is not None else {}),
    }]
    with pytest.raises(DefinitionInvalid) as caught:
        load_workflow(draft, key="invalid_whole_result", actor=actor)
    assert any(issue.path == ["results", 0, "output"] and reason in issue.message for issue in caught.value.issues)
    assert not WorkflowVersion.system_queryset().exists()


@pytest.mark.parametrize("operation", ["install", "draft"])
def test_subject_identity_is_immutable_once_a_version_exists(execution, register_step, operation):
    """Only the identity verb can change subjects, and it rejects changes after publication."""
    actor, _ = execution
    register_step(VaultEcho)
    register_step(WorkflowEcho)
    workflow = Workflow.objects.install_definition(
        key="subject_contract",
        name="Subject contract",
        subject_model="knowledge.Vault",
        draft=document("entry", step="vault_echo"),
        actor=actor,
    )
    original = WorkflowVersion.system_queryset().get(pk=workflow.published_id)
    assert original.definition.issues(subject_model="knowledge.vault") == []
    if operation == "install":
        with pytest.raises(ValidationError, match="subject model cannot change"):
            Workflow.objects.install_definition(
                key=workflow.key,
                name=workflow.name,
                subject_model="workflows.Workflow",
                draft=document("entry", step="workflow_echo"),
                actor=actor,
            )
    else:
        workflow.subject_model = "workflows.workflow"
        saved = Workflow.objects.save_draft(
            workflow,
            draft=document("entry", step="workflow_echo"),
            expected_revision=workflow.draft_revision,
            actor=actor,
        )
        assert saved.revision > 0
        with pytest.raises(DefinitionInvalid) as caught:
            Workflow.objects.publish(
                workflow,
                expected_revision=Workflow.system_queryset()
                .values_list("draft_revision", flat=True)
                .get(pk=workflow.pk),
                actor=actor,
            )
        assert any(issue.code == "subject" for issue in caught.value.issues)
    retained = Workflow.system_queryset().get(pk=workflow.pk)
    assert retained.subject_model == "knowledge.Vault" and retained.published_id == original.pk
    with pytest.raises(ValidationError, match="subject"):
        WorkflowRun.objects.start(retained, actor=actor, subject=retained, version=original)


def test_published_version_rejects_instance_deletion_and_protects_author(execution):
    actor, _ = execution
    workflow = load_workflow(document("entry"), key="protected-publication", actor=actor)
    version = WorkflowVersion.system_queryset().get(pk=workflow.published_id)
    assert WorkflowVersion._meta.get_field("published_by").remote_field.on_delete is models.PROTECT
    with pytest.raises(ValidationError, match="cannot be deleted"):
        version.delete()
    assert WorkflowVersion.system_queryset().filter(pk=version.pk).exists()
