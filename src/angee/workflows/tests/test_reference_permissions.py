"""Trusted, principal-bound reference admission is explicit and versioned."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import tablib
import yaml
from asgiref.sync import async_to_sync
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connections, transaction
from fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field
from rebac import actor_context, system_context
from rebac.backends import backend
from rebac.schema.parser import parse_zed
from tests.referencepermissions.fixtures import POLICY, grant, install, revoke
from tests.referencepermissions.fixtures import references as references
from tests.referencepermissions.models import Reference, ReferenceChild

from angee.base.checks import check_reference_permissions
from angee.base.testing.packages import make_addon
from angee.base.testing.signals import observe
from angee.decisions.signals import decision_asked
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.models import UserKind
from angee.provenance.context import changeset
from angee.provenance.evidence import EvidenceReference, readable_evidence, readable_records
from angee.resources.entries import ResourceEntry, ResourceGroup
from angee.resources.exceptions import ResourceLoadError
from angee.resources.loader import DeclarationReading
from angee.resources.managers import without_database
from angee.workflows import mcp_tools
from angee.workflows import schema as workflow_schema
from angee.workflows.decision_steps import DecisionStep, apply_proposals
from angee.workflows.execution import executor
from angee.workflows.models import check_workflow_reference_admission
from angee.workflows.resources import WorkflowDefinitionResource
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import publish_draft, run_until, start_run

Run = apps.get_model("workflows", "WorkflowRun")
Workflow = apps.get_model("workflows", "Workflow")
Version = apps.get_model("workflows", "WorkflowVersion")
StepRun = apps.get_model("workflows", "StepRun")
StepRecord = apps.get_model("workflows", "StepRecord")
Selection = apps.get_model("referencepermissions", "Selection")
Resource = apps.get_model("resources", "Resource")
Decision = apps.get_model("decisions", "Decision")
DecisionRecord = apps.get_model("decisions", "DecisionRecord")


class ReferenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(json_schema_extra={"relation": {"resource": "referencepermissions.Reference"}})


class CiteReference(Step[ReferenceInput, None, None]):
    key = "test_cite_reference"

    def run(self, ctx):
        source = ctx.load(Reference, ctx.input.source, reference=True)
        subject = ctx.subject_for_update(reference=True)
        ctx.record(source, reference=True)
        ctx.record(subject, reference=True)
        assert not Reference.objects.with_actor(ctx.actor).filter(pk__in=[source.pk, subject.pk]).exists()
        with pytest.raises(PermissionDenied):
            ctx.load(Reference, ctx.input.source, permission="write")
        return ctx.done() if ctx.state else ctx.wait(until=ctx.now, state={"cited": True})


@pytest.fixture
def reference_workflow(references, register_step):
    r = references
    register_step(CiteReference)
    document = {"nodes": {"cite": {"step": CiteReference.key}}}
    policy = {Reference._meta.label: {"permission": "reference_read", "inputs": ["source"], "subject": True}}
    workflow = install(r, draft=document, policy=policy, subject_model=Reference._meta.label)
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
    install(r, draft=document, policy={}, subject_model=Reference._meta.label)
    workflow.refresh_from_db()
    assert workflow.published_id != run.version_id
    replay = start(r, workflow, request_key="reference-run")
    assert replay.pk == run.pk and replay.version_id == run.version_id
    assert executor.wake() == 1
    run_until(run)
    assert run.status == RunStatus.SUCCEEDED, run.failure_reason
    assert StepRun.system_queryset().get(pk=step.pk).attempt == 2
    assert run.policy_version.subject_model == Reference._meta.label
    refs = run.policy_version.definition.input_evidence(run.input)
    readable = readable_evidence(refs, r.service)
    assert run.policy_version.definition.redacted_input(run.input, {ref.named_record for ref in readable}) == {
        "source": None,
    }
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


@pytest.mark.parametrize("failure", ["subject", "input", "human", "other_service", "implicit_input"])
def test_refused_start_leaves_no_run_link_or_event(references, reference_workflow, failure):
    r = references
    workflow, document = reference_workflow
    actor = r.service
    if failure in {"subject", "input"}:
        revoke(r.source if failure == "subject" else r.other, "referencer", r.service)
    elif failure in {"human", "other_service"}:
        actor = r.outsider
        if failure == "other_service":
            with system_context(reason="tests.reference_admission.other_service"):
                actor = Workflow.objects.create(key="other-checker", name="Other checker").user
        workflow.with_actor(r.admin).grant_record_access("commenter", actor)
        grant(r.source, "referencer", actor)
        grant(r.other, "referencer", actor)
    else:
        workflow = install(r, draft=document, subject_model=Reference._meta.label, policy={
            Reference._meta.label: {"permission": "reference_read", "subject": True},
        })
    with observe(Run) as events, pytest.raises(PermissionDenied):
        start_run(workflow, actor=actor, subject=r.source, input={"source": r.other.public_id})
    assert events == []
    assert not Run.system_queryset().exists()
    assert not StepRecord.system_queryset().exists()


@pytest.mark.parametrize("verb", ["load", "subject", "subject_for_update", "record"])
def test_implicit_context_access_keeps_read(references, register_step, verb):
    r = references

    class Implicit(Step[None, None, None]):
        key = "test_reference_implicit"

        def run(self, ctx):
            if verb == "load":
                ctx.load(Reference, r.source.public_id)
            elif verb == "subject":
                assert ctx.subject
            elif verb == "subject_for_update":
                ctx.subject_for_update()
            else:
                ctx.record(r.source)
            return ctx.done()

    register_step(Implicit)
    workflow = install(r, subject_model=Reference._meta.label, draft={"nodes": {"check": {"step": Implicit.key}}},
                       policy={Reference._meta.label: {"permission": "reference_read", "subject": True}})
    run = start_run(workflow, actor=r.service, subject=r.source)
    run_until(run)
    assert run.status == RunStatus.FAILED
    assert not StepRecord.system_queryset().filter(run=run, step_run__isnull=False).exists()


@pytest.mark.parametrize("permission", ["read", "write", "manage", "delete", "create", "unknown", "", "comment"])
def test_invalid_permissions_refuse_install_without_writes(references, permission):
    r = references
    before = Workflow._base_manager.get(pk=r.workflow.pk)
    with pytest.raises(ValidationError):
        install(r, policy={Reference._meta.label: {"permission": permission}})
    after = Workflow._base_manager.get(pk=r.workflow.pk)
    assert after.draft == before.draft and after.draft_revision == before.draft_revision
    assert not Version._base_manager.exists()


def test_human_install_cannot_set_a_map(references):
    r = references
    with actor_context(r.admin), pytest.raises(PermissionDenied):
        Workflow.objects.install_definition(
            key=r.workflow.key, name=r.workflow.name,
            draft={"nodes": {"idle": {"step": "test_reference_idle"}}}, reference_admission=POLICY, actor=r.admin,
        )
    assert not Version._base_manager.exists()


def test_edit_and_publish_preserve_the_map_outside_the_document(references):
    r = references
    workflow = install(r)
    pinned = workflow.published.reference_admission
    with actor_context(r.admin):
        workflow.with_actor(r.admin).name = "Edited display name"
        workflow.save()
    workflow.refresh_from_db()
    assert workflow.name == "Edited display name" and workflow.reference_admission == pinned
    document = {"nodes": {"renamed": {"step": "test_reference_idle", "label": "New label"}}}
    publish_draft(workflow, draft=document, actor=r.admin)
    workflow.refresh_from_db()
    assert workflow.reference_admission == workflow.published.reference_admission == pinned
    assert "reference_admission" not in workflow.draft
    assert "reference_admission" not in workflow.published.document
    revision = workflow.draft_revision
    with pytest.raises(ValidationError):
        publish_draft(workflow, draft={**document, "reference_admission": POLICY}, actor=r.admin)
    workflow.refresh_from_db()
    assert workflow.draft_revision == revision
    with actor_context(r.admin), pytest.raises(PermissionDenied):
        Workflow.objects.filter(pk=workflow.pk).update(reference_admission={})
    with actor_context(r.admin), pytest.raises(PermissionDenied):
        workflow.reference_admission = {}
        workflow.save(update_fields=["reference_admission"])


def test_input_cannot_choose_its_reference_permission(references, reference_workflow):
    r = references
    workflow, _ = reference_workflow
    with pytest.raises(ValidationError):
        start_run(workflow, actor=r.service, subject=r.source, input={
            "source": r.other.public_id, "reference_admission": POLICY,
        })
    assert not Run.system_queryset().exists()


def test_ordinary_stale_save_cannot_restore_a_replaced_reference_map(references):
    r = references
    stale = install(r)
    install(r, policy={})
    with actor_context(r.admin), pytest.raises(PermissionDenied, match="system-written"):
        stale.with_actor(r.admin).name = "Stale display edit"
        stale.save()
    stale.refresh_from_db()
    assert stale.reference_admission == {} and stale.name == "Reference checker"


def test_editor_cannot_create_a_version_with_its_own_map(references):
    r = references
    workflow = install(r)
    with actor_context(r.admin), pytest.raises(PermissionDenied):
        Version.objects.create(
            workflow=workflow, number=2, document=workflow.draft, content_hash="untrusted",
            reference_admission=POLICY,
        )
    assert Version._base_manager.filter(workflow=workflow).count() == 1


def test_revocation_before_recording_rolls_back_body_and_notes(references, register_step):
    r = references

    class RevokeBeforeRecord(Step[None, None, None]):
        key = "test_revoke_before_record"

        def run(self, ctx):
            selection = ctx.subject_for_update()
            selection.name = "Must roll back"
            selection.save(update_fields=["name"])
            ctx.note("Reference information must not survive refusal.")
            revoke(r.source, "referencer", ctx.actor)
            ctx.record(r.source, reference=True)
            return ctx.done()

    register_step(RevokeBeforeRecord)
    workflow = install(r, draft={"nodes": {"record": {"step": RevokeBeforeRecord.key}}},
                       subject_model=Selection._meta.label)
    run = start_run(workflow, actor=r.service, subject=r.selection)
    run_until(run)
    assert run.status == RunStatus.FAILED
    assert Selection.system_queryset().get(pk=r.selection.pk).name == "Choose"
    step = StepRun.system_queryset().get(run=run)
    assert step.attempts.system_context(reason="tests.reference_admission.notes").get().notes == []
    assert not StepRecord.system_queryset().filter(run=run, step_run__isnull=False).exists()


def test_no_map_does_not_recheck_inputs_on_each_attempt(references, register_step, monkeypatch):
    r = references

    class Ordinary(Step[None, None, None]):
        key = "test_reference_ordinary"

        def run(self, ctx):
            return ctx.done()

    register_step(Ordinary)
    workflow = install(r, policy={}, draft={"nodes": {"work": {"step": Ordinary.key}}})
    run = start_run(workflow, actor=r.service)

    def unexpected(*args, **kwargs):
        pytest.fail("An ordinary attempt must not recheck input admission.")

    monkeypatch.setattr(Version, "admit_references", unexpected)
    run_until(run)
    assert run.status == RunStatus.SUCCEEDED


def test_stored_maps_are_checked_against_the_current_allow_list(references, monkeypatch):
    workflow = install(references)
    monkeypatch.setattr(Reference, "reference_permissions", frozenset())
    errors = check_workflow_reference_admission(databases=["default"])
    assert {type(error.obj) for error in errors if error.id == "angee.E059"} == {Workflow, Version}
    assert all(error.obj.pk in {workflow.pk, workflow.published_id} for error in errors)


def test_stored_map_check_passes_over_the_previous_release_schema(references, monkeypatch):
    """At the start of ``migrate`` the map column the pending migration adds is not there yet."""
    install(references)
    monkeypatch.setattr(Reference, "reference_permissions", frozenset())
    assert check_workflow_reference_admission(databases=["default"])
    introspection = connections["default"].introspection
    described = introspection.get_table_description
    monkeypatch.setattr(introspection, "get_table_description", lambda cursor, table: [
        column for column in described(cursor, table) if column.name != "reference_admission"
    ])
    assert check_workflow_reference_admission(databases=["default"]) == []
    monkeypatch.undo()
    monkeypatch.setattr(Reference, "reference_permissions", frozenset())
    monkeypatch.setattr(introspection, "table_names", lambda *args, **kwargs: [])
    assert check_workflow_reference_admission(databases=["default"]) == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("surface", ["graphql", "mcp"])
def test_editor_transport_cannot_set_map_and_round_trip_keeps_it(references, monkeypatch, surface):
    r = references
    workflow = install(r)
    parts = {key: tuple(workflow_schema.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS}
    schemas = GraphQLSchemas([SchemaAddon({"console": parts})])
    schema = schemas.build("console")
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    server = FastMCP(name="reference-admission")
    mcp_tools.register(server)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    policy, revision = workflow.reference_admission, workflow.draft_revision

    def edit(document):
        if surface == "mcp":
            with actor_context(r.admin):
                return async_to_sync(tools["edit_draft"].run)({
                    "sqid": workflow.sqid, "draft": document, "layout": {}, "expected_revision": revision,
                }).structured_content
        return result_data(execute_schema(schema, """
            mutation($id: ID!, $draft: JSON!, $revision: Int!) {
                save_workflow_draft(id: $id, draft: $draft, layout: {}, expected_revision: $revision) {
                    ok revision
                }
            }
        """, {"id": workflow.sqid, "draft": document, "revision": revision}, user=r.admin))["save_workflow_draft"]

    assert edit({**workflow.draft, "reference_admission": POLICY})["ok"] is False
    workflow.refresh_from_db()
    assert workflow.draft_revision == revision
    assert edit(workflow.draft)["ok"] is True
    workflow.refresh_from_db()
    assert workflow.reference_admission == policy and "reference_admission" not in workflow.draft


def test_effective_policy_is_used_at_install_publication_and_database_checks(references, monkeypatch):
    r = references
    workflow = install(r)
    effective = parse_zed("definition referencepermissions/reference { permission read = anonymous }")
    monkeypatch.setattr("angee.base.rebac_schema.backend", lambda: SimpleNamespace(schema=lambda: effective))
    assert not check_reference_permissions()
    assert not check_reference_permissions(databases=["default"])
    assert len(check_workflow_reference_admission(databases=["default"])) == 2
    with pytest.raises(ValidationError):
        install(r)
    with actor_context(r.admin), pytest.raises(ValidationError):
        Workflow.objects.publish(workflow, expected_revision=workflow.draft_revision, actor=r.admin)
    assert Version._base_manager.count() == 1


@pytest.mark.parametrize("permission", ["reference_read", "comment"])
def test_resource_declaration_checks_map_without_database(references, permission):
    addon = apps.get_app_config("workflows")
    entry = ResourceEntry(addon=addon, tier=Resource.Tier.INSTALL, source_value="install/reference.workflow.yaml",
                          model=Workflow._meta.label)
    data = tablib.Dataset(headers=["_xref", "key", "draft", "reference_admission", "publish"])
    data.append(["check", "check", json.dumps({"nodes": {"idle": {"step": "test_reference_idle"}}}),
                 json.dumps({Reference._meta.label: {"permission": permission}}), False])
    group = ResourceGroup(entry, Workflow._meta.label, data, [1])
    reading = DeclarationReading((group,), {}, {addon.label: addon.name})
    with without_database():
        errors = WorkflowDefinitionResource.check_declarations((group,), reading)
    assert [error.id for error in errors] == ([] if permission == "reference_read" else ["angee.E059"])
    assert not Version._base_manager.exists()


def test_resource_load_installs_map_outside_draft_and_rejects_invalid_update(references, tmp_path):
    path = tmp_path / "reference_release"
    source = "install/100_workflows.workflow.yaml"
    (path / "resources" / "install").mkdir(parents=True)
    addon = make_addon(path=path, resources={"install": [{"path": source}]})
    fields = {"key": "resource-reference", "name": "Reference", "reference_admission": POLICY,
              "draft": {"nodes": {"idle": {"step": "test_reference_idle"}}}}
    file = path / "resources" / source
    file.write_text(yaml.safe_dump({"rows": [{"xref": "reference", "fields": fields}]}))
    Resource.objects.load_addons((addon,), tiers=[Resource.Tier.INSTALL])
    workflow = Workflow._base_manager.get(key="resource-reference")
    assert workflow.reference_admission == workflow.published.reference_admission
    assert workflow.reference_admission[Reference._meta.label_lower]["permission"] == "reference_read"
    assert "reference_admission" not in workflow.draft
    retained = workflow.published_id
    fields["reference_admission"] = {Reference._meta.label: {"permission": "comment"}}
    file.write_text(yaml.safe_dump({"rows": [{"xref": "reference", "fields": fields}]}))
    with pytest.raises((ResourceLoadError, ValidationError)):
        Resource.objects.load_addons((addon,), tiers=[Resource.Tier.INSTALL])
    workflow.refresh_from_db()
    assert workflow.published_id == retained and Version._base_manager.filter(workflow=workflow).count() == 1


def test_subject_model_is_pinned_even_if_workflow_metadata_changes(references, register_step):
    r = references

    class CiteChild(Step[None, None, None]):
        key = "test_cite_child"

        def run(self, ctx):
            row = ctx.subject_for_update(reference=True)
            assert type(row) is ReferenceChild and row.detail == "Child detail"
            ctx.record(row, reference=True)
            return ctx.done()

    register_step(CiteChild)
    workflow = install(r, subject_model=ReferenceChild._meta.label,
                       draft={"nodes": {"child": {"step": CiteChild.key}}},
                       policy={ReferenceChild._meta.label: {"permission": "reference_read", "subject": True}})
    run = start_run(workflow, actor=r.service, subject=r.concrete)
    with system_context(reason="tests.reference_admission.metadata"):
        Workflow.objects.filter(pk=workflow.pk).update(subject_model=Reference._meta.label)
    run_until(run)
    assert run.status == RunStatus.SUCCEEDED, run.failure_reason
    assert run.subject_model_class is ReferenceChild
    assert set(run.policy_version.reference_admission) == {Reference._meta.label_lower}


def test_start_without_map_cannot_inherit_an_enclosing_runs_map(references, reference_workflow):
    r = references
    outer, _ = reference_workflow
    run = start(r, outer)
    with system_context(reason="tests.reference_admission.inner"):
        inner = Workflow.objects.install_definition(
            key="ordinary-child", name="Ordinary", subject_model=Reference._meta.label,
            draft={"nodes": {"idle": {"step": "test_reference_idle"}}},
        )
        inner.system_grant_record_access("commenter", r.service)
    with actor_context(r.service), changeset(fresh=True, activity="run", origin=run):
        with pytest.raises(PermissionDenied):
            start_run(inner, actor=r.service, subject=r.source)
    assert Run.system_queryset().count() == 1


@pytest.mark.parametrize("path", ["records", "load"])
@pytest.mark.parametrize("denied_owner", ["canonical", "concrete"])
def test_reference_admission_checks_canonical_and_concrete_permissions(references, register_step, path, denied_owner):
    r = references

    class CiteConcrete(Step[None, None, None]):
        key = "test_reference_concrete_admission"

        def run(self, ctx):
            if path == "load":
                ctx.load(ReferenceChild, r.concrete.public_id, reference=True)
            else:
                readable_records(
                    [EvidenceReference(model=ReferenceChild._meta.label, id=r.concrete.public_id)],
                    (ctx.actor,), reference=True,
                )
            return ctx.done()

    register_step(CiteConcrete)
    workflow = install(r, draft={"nodes": {"cite": {"step": CiteConcrete.key}}})
    if denied_owner == "canonical":
        revoke(r.concrete.reference_ptr, "referencer", r.service)
    engine = backend()
    original = engine.schema()
    expression = "authenticated" if denied_owner == "canonical" else "parent->read"
    permission = parse_zed(
        f"definition referencepermissions/child {{ permission reference_read = {expression} }}",
    ).definitions[0].permissions[0]
    child = original.get_definition("referencepermissions/child")
    changed = replace(child, permissions=tuple(
        permission if item.name == permission.name else item for item in child.permissions
    ))
    engine.set_schema(replace(original, definitions=[
        changed if item is child else item for item in original.definitions
    ]))
    try:
        assert Reference.objects.with_actor(r.service).with_action("reference_read").filter(
            pk=r.concrete.pk,
        ).exists() == (denied_owner != "canonical")
        assert ReferenceChild.objects.with_actor(r.service).with_action("reference_read").filter(
            pk=r.concrete.pk,
        ).exists() == (denied_owner != "concrete")
        run = start_run(workflow, actor=r.service)
        run_until(run)
        assert run.status == RunStatus.FAILED
        assert not StepRecord.system_queryset().filter(run=run).exists()
    finally:
        engine.set_schema(original)


@pytest.mark.parametrize("writer", ["queryset", "save"])
def test_editor_cannot_reassign_initialized_workflow_principal(references, writer):
    r = references
    workflow = install(r)
    workflow.with_actor(r.admin).grant_record_access("editor", r.outsider)
    with pytest.raises(ValidationError, match="immutable"):
        if writer == "queryset":
            Workflow.objects.with_actor(r.outsider).filter(pk=workflow.pk).update(user_id=r.outsider.pk)
        else:
            workflow.user = r.outsider
            workflow.with_actor(r.outsider).save(update_fields=["user"])
    workflow.refresh_from_db()
    assert workflow.user_id == r.service.pk
    r.outsider.refresh_from_db()
    assert r.outsider.kind == UserKind.PERSON


def test_workflow_principal_must_initialize_with_a_service_user(references):
    r = references
    with system_context(reason="tests.reference_admission.principal"), pytest.raises(ValidationError, match="service"):
        Workflow.objects.create(key="human-principal", name="Human principal", user=r.outsider)
    assert not Workflow._base_manager.filter(key="human-principal").exists()
    r.outsider.refresh_from_db()
    assert r.outsider.kind == UserKind.PERSON


def test_existing_human_run_never_gains_reference_admission(references, register_step):
    r = references

    class CiteAsHuman(Step[None, None, None]):
        key = "test_reference_human_binding"

        def run(self, ctx):
            ctx.load(Reference, r.source.public_id, reference=True)
            return ctx.done()

    register_step(CiteAsHuman)
    workflow = install(r, draft={"nodes": {"cite": {"step": CiteAsHuman.key}}})
    workflow.with_actor(r.admin).grant_record_access("editor", r.outsider)
    run = start_run(workflow, actor=r.outsider)
    assert run.reference_policy is None
    version_id = run.version_id
    try:
        Workflow.objects.with_actor(r.outsider).filter(pk=workflow.pk).update(user_id=r.outsider.pk)
    except ValidationError:
        pass
    run = Run.system_queryset().get(pk=run.pk)
    assert run.version_id == version_id and run.reference_policy is None
    run_until(run)
    assert run.status == RunStatus.FAILED


def test_moving_service_principal_cannot_transfer_historical_admission(references):
    r = references
    with system_context(reason="resources.load"):
        other = Workflow.objects.install_definition(
            key="other-reference-checker", name="Other checker", reference_admission=POLICY,
            draft={"nodes": {"idle": {"step": "test_reference_idle"}}},
        )
        other.system_grant_record_access("commenter", r.service)
    other_user_id = other.user_id
    run = start_run(other, actor=r.service)
    assert run.reference_policy is None
    try:
        with transaction.atomic(), system_context(reason="tests.reference_admission.move"):
            Workflow.objects.filter(pk=r.workflow.pk).update(user_id=None)
            Workflow.objects.filter(pk=other.pk).update(user_id=r.service.pk)
    except ValidationError:
        pass
    run = Run.system_queryset().get(pk=run.pk)
    assert run.reference_policy is None
    with actor_context(r.service), changeset(fresh=True, activity="run", origin=run), pytest.raises(PermissionDenied):
        readable_records([EvidenceReference.of(r.source)], (r.service,), reference=True)
    r.workflow.refresh_from_db()
    other.refresh_from_db()
    assert (r.workflow.user_id, other.user_id) == (r.service.pk, other_user_id)


def test_reference_policy_requires_current_service_kind(references):
    r = references
    workflow = install(r)
    run = start_run(workflow, actor=r.service)
    with system_context(reason="tests.reference_admission.kind"):
        type(r.service).objects.filter(pk=r.service.pk).update(kind=UserKind.PERSON)
    run = Run.system_queryset().get(pk=run.pk)
    assert run.reference_policy is None
    with actor_context(r.service), changeset(fresh=True, activity="run", origin=run), pytest.raises(PermissionDenied):
        readable_records([EvidenceReference.of(r.source)], (r.service,), reference=True)


def test_ask_reference_refusal_rolls_back_body_notes_and_evidence(references, register_step):
    r = references

    class RevokeBeforeAsk(Step[None, None, None]):
        key = "test_reference_revoke_before_ask"

        def run(self, ctx):
            source = ctx.load(Reference, r.source.public_id, reference=True)
            selection = ctx.subject_for_update()
            selection.name = "Must roll back"
            selection.save(update_fields=["name"])
            ctx.record(source, reference=True)
            ctx.note("Restricted reference: " + source.name)
            revoke(source, "referencer", ctx.actor)
            return ctx.ask(selection.question())

    register_step(RevokeBeforeAsk)
    workflow = install(r, draft={"nodes": {"ask": {"step": RevokeBeforeAsk.key}}},
                       subject_model=Selection._meta.label)
    run = start_run(workflow, actor=r.service, subject=r.selection)
    retained_records = StepRecord.system_queryset().filter(run=run).count()
    run_until(run)
    assert run.status == RunStatus.FAILED
    assert Selection.system_queryset().get(pk=r.selection.pk).name == "Choose"
    step = StepRun.system_queryset().get(run=run)
    assert step.attempts.system_context(reason="tests.reference_admission.notes").get().notes == []
    assert StepRecord.system_queryset().filter(run=run).count() == retained_records
    assert not StepRecord.system_queryset().filter(run=run, step_run__isnull=False).exists()
    assert not apps.get_model("decisions", "Decision")._base_manager.exists()
    assert not apps.get_model("decisions", "DecisionRecord")._base_manager.exists()


@pytest.fixture
def reference_ask(references, register_step):
    r = references

    class AskReference(DecisionStep[None, None, None]):
        key = "test_ask_reference_concern"

        def ask(self, ctx):
            selection = ctx.subject_for_update()
            selection.name = "Question staged"
            selection.save(update_fields=["name"])
            ctx.record(selection)
            ctx.note("The question concerns " + r.source.name)
            return ctx.ask(selection.question().model_copy(update={"records": (selection, r.source)}))

    register_step(AskReference)
    document = {"nodes": {"ask": {"step": AskReference.key}}}
    return install(r, draft=document, subject_model=Selection._meta.label), document


def test_ask_records_mapped_concerns_from_pinned_version(references, reference_ask):
    r = references
    workflow, document = reference_ask
    run = start_run(workflow, actor=r.service, subject=r.selection)
    installed = install(r, draft=document, subject_model=Selection._meta.label, policy={})
    assert installed.published_id != run.version_id
    assert r.source.with_actor(r.service).has_access("reference_read")
    assert not r.source.with_actor(r.service).has_access("read")
    run_until(run)
    assert run.status == RunStatus.WAITING, run.failure_reason
    step = StepRun.system_queryset().get(run=run)
    assert step.status == StepRunStatus.WAITING
    decision = Decision.system_queryset().get(pk=step.decision_id)
    assert decision.is_open
    assert DecisionRecord.system_queryset().filter(decision=decision).count() == 2
    assert StepRecord.system_queryset().filter(
        run=run, step_run=step, content_type__model=Reference._meta.model_name, object_id=str(r.source.pk),
    ).exists()
    assert not Reference.objects.with_actor(r.service).filter(pk__in=[r.source.pk, r.child.pk]).exists()


@pytest.mark.parametrize("revoked", ["map", "grant"])
def test_ask_refuses_concerns_after_reference_revocation(references, reference_ask, revoked):
    r = references
    workflow, document = reference_ask
    admitted = start_run(workflow, actor=r.service, subject=r.selection)
    run_until(admitted)
    assert admitted.status == RunStatus.WAITING, admitted.failure_reason
    question_id = StepRun.system_queryset().get(run=admitted).decision_id
    if revoked == "map":
        workflow = install(r, draft=document, subject_model=Selection._meta.label, policy={})
    else:
        revoke(r.source, "referencer", r.service)
    refused = start_run(workflow, actor=r.service, subject=r.selection)
    run_until(refused)
    assert refused.status == RunStatus.FAILED
    step = StepRun.system_queryset().get(run=refused)
    assert step.decision_id is None
    assert step.attempts.system_context(reason="tests.reference_admission.notes").get().notes == []
    assert not StepRecord.system_queryset().filter(run=refused, step_run__isnull=False).exists()
    assert list(Decision.system_queryset().values_list("pk", flat=True)) == [question_id]
    assert DecisionRecord.system_queryset().filter(decision_id=question_id).count() == 2


def test_ask_refused_concern_rolls_back_question_notes_and_body(references, reference_ask):
    r = references
    workflow, _ = reference_ask
    asked = []

    def revoke_after_admission(sender, *, decision, **kwargs):
        asked.append(decision.pk)
        revoke(r.source, "referencer", r.service)

    decision_asked.connect(revoke_after_admission, sender=Decision, weak=False)
    try:
        run = start_run(workflow, actor=r.service, subject=r.selection)
        retained_records = StepRecord.system_queryset().filter(run=run).count()
        run_until(run)
    finally:
        decision_asked.disconnect(revoke_after_admission, sender=Decision)
    assert len(asked) == 1
    assert run.status == RunStatus.FAILED
    step = StepRun.system_queryset().get(run=run)
    assert step.decision_id is None
    assert step.attempts.system_context(reason="tests.reference_admission.notes").get().notes == []
    assert Selection.system_queryset().get(pk=r.selection.pk).name == "Choose"
    assert not Decision.system_queryset().exists()
    assert not DecisionRecord.system_queryset().exists()
    assert StepRecord.system_queryset().filter(run=run).count() == retained_records
    assert not StepRecord.system_queryset().filter(run=run, step_run__isnull=False).exists()


def test_ask_human_participant_still_requires_concern_read(references, reference_ask):
    r = references
    workflow, _ = reference_ask
    revoke(r.source, "reader", r.human)
    grant(r.source, "referencer", r.human)
    run = start_run(workflow, actor=r.service, subject=r.selection)
    run_until(run)
    assert run.status == RunStatus.FAILED
    step = StepRun.system_queryset().get(run=run)
    assert step.decision_id is None
    assert step.attempts.system_context(reason="tests.reference_admission.notes").get().notes == []
    assert not Decision.system_queryset().exists()
    assert not DecisionRecord.system_queryset().exists()
    assert not StepRecord.system_queryset().filter(run=run, step_run__isnull=False).exists()


def test_ask_retained_decision_redacts_concern_after_participant_read_revocation(references, reference_ask):
    r = references
    workflow, _ = reference_ask
    run = start_run(workflow, actor=r.service, subject=r.selection)
    run_until(run)
    assert run.status == RunStatus.WAITING, run.failure_reason
    step = StepRun.system_queryset().get(run=run)
    revoke(r.source, "reader", r.human)
    grant(r.source, "referencer", r.human)
    decision = Decision.objects.with_actor(r.human).get(pk=step.decision_id)
    assert decision.context_for(r.human).references == ()
    assert decision.concern_labels(r.human) == [str(Selection.objects.with_actor(r.human).get(pk=r.selection.pk))]
    assert not Reference.objects.with_actor(r.human).filter(pk=r.source.pk).exists()
    answered = decision.decide(actor=r.human, chosen=["select"])
    with pytest.raises(PermissionDenied):
        apply_proposals(answered, actor=r.human)
    assert Selection.system_queryset().get(pk=r.selection.pk).selected_id is None


@pytest.mark.parametrize("readable", [True, False])
def test_ask_without_mapped_concern_keeps_ordinary_read(references, reference_ask, readable):
    r = references
    _, document = reference_ask
    workflow = install(r, draft=document, subject_model=Selection._meta.label, policy={})
    if readable:
        grant(r.source, "reader", r.service)
        revoke(r.source, "referencer", r.service)
    run = start_run(workflow, actor=r.service, subject=r.selection)
    run_until(run)
    assert run.status == (RunStatus.WAITING if readable else RunStatus.FAILED), run.failure_reason
    step = StepRun.system_queryset().get(run=run)
    if readable:
        assert Decision.system_queryset().get(pk=step.decision_id).is_open
        assert StepRecord.system_queryset().filter(
            run=run, step_run=step, content_type__model=Reference._meta.model_name, object_id=str(r.source.pk),
        ).exists()
    else:
        assert step.decision_id is None
        assert step.attempts.system_context(reason="tests.reference_admission.notes").get().notes == []
        assert not Decision.system_queryset().exists()
        assert not DecisionRecord.system_queryset().exists()
        assert not StepRecord.system_queryset().filter(run=run, step_run__isnull=False).exists()
