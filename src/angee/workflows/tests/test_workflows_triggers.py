"""Level-triggered admission through native source, filter and permission owners."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
import strawberry_django
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connection, models, transaction
from django.db.models.functions import Now, Upper
from django.db.models.signals import post_save
from psycopg.errors import LockNotAvailable
from rebac import (
    RelationshipTuple,
    actor_context,
    current_actor,
    current_evaluator,
    evaluator_scope,
    system_context,
    to_object_ref,
    to_subject_ref,
)
from rebac.actors import is_sudo
from rebac.models import PermissionAuditEvent, active_relationship_model
from rebac.relationships import delete_relationship
from tests.mtidemo.models import MtiParent, TypedCaptureChild, UntypedCaptureParent

from angee.base.fields.implementation import impl_choices_enum
from angee.base.querysets import row_lock_paths
from angee.base.testing.locks import submit, wait_for_lock
from angee.base.testing.packages import make_addon
from angee.base.testing.queries import statement_startswith
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.deletion import delete_by_public_id
from angee.graphql.node import AngeeNode
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows import schema as workflow_schema
from angee.workflows import triggers
from angee.workflows.runner import runner
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import load_workflow, run_until
from angee.workflows.testing.steps import Value, document
from angee.workflows.testing.triggers import capture, restrict_source_grant_to_record
from angee.workflows.testing.watches import Watch, record_wakes, start_watcher

Page = apps.get_model("knowledge", "Page")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRecord = apps.get_model("workflows", "StepRecord")
StepWatch = apps.get_model("workflows", "StepWatch")
Trigger = apps.get_model("workflows", "Trigger")
TriggerEvent = apps.get_model("workflows", "TriggerEvent")
Vault = apps.get_model("knowledge", "Vault")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


@pytest.mark.parametrize("failure", [ValueError, ValidationError])
def test_trigger_capture_logs_unexpected_ledger_errors(trigger_setup, monkeypatch, caplog, failure):
    actor, _workflow, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)

    def fail_write(*args, **kwargs):
        raise failure("Trigger ledger interrupted")

    monkeypatch.setattr(triggers.TriggerEventQuerySet, "update_or_create", fail_write)
    capture(record)
    assert not TriggerEvent.system_queryset().filter(trigger=trigger).exists()
    assert "Workflow trigger capture failed" in caplog.text and "Trigger ledger interrupted" in caplog.text


def test_record_changed_system_check_requires_grant_targets(monkeypatch):
    """The mixin alone opts in, and Django checks its required declaration."""
    missing = type("MissingGrantTargets", (triggers.RecordChangedOptIn,), {
        "_meta": SimpleNamespace(label="example.MissingGrantTargets"),
    })
    monkeypatch.setattr(triggers.apps, "get_models", lambda: [missing])
    errors = triggers.check_record_changed_models()
    assert len(errors) == 1 and errors[0].id == "workflows.E001"
    assert "record_changed_grant_targets" in errors[0].msg


def test_record_changed_requires_the_mixin_for_watch_eligibility():
    with pytest.raises(ValidationError, match="no registered workflow observation"):
        triggers.TriggerSource.check_model(MtiParent)


def test_disabled_triggers_write_nothing_and_native_save_skips_raw(trigger_setup):
    actor, _, record, trigger = trigger_setup
    capture(record)
    assert not TriggerEvent.system_queryset().exists()
    Trigger.objects.enable(trigger, actor=actor)
    post_save.send(sender=Vault, instance=record, raw=True, created=False)
    assert not TriggerEvent.system_queryset().exists()
    with actor_context(actor):
        record.save()
    assert TriggerEvent.system_queryset().count() == 1


def test_each_admission_reads_inside_an_evaluator_scope_of_its_own(trigger_setup, monkeypatch):
    """Whether its caller holds a scope, holds none or is elevated: nothing decided for one event serves another."""
    actor, _workflow, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    seen = []
    check = triggers.RecordChanged.check_access

    def checked(*args):
        seen.append(current_evaluator())
        return check(*args)

    monkeypatch.setattr(triggers.RecordChanged, "check_access", staticmethod(checked))

    def event(about):
        capture(about)
        return TriggerEvent.system_queryset().get(trigger=trigger, record_object_id=about.pk)

    second, third = (vault_for(create_user(name, audience="member"), name="Ready") for name in ("second", "third"))
    for source in (second, third):
        with system_context(reason="fixtures.load"):
            source.system_grant_record_access("viewer", trigger.workflow.user)
    assert current_evaluator() is None
    assert Trigger.objects.admit(event(record))
    with evaluator_scope() as held:
        assert Trigger.objects.admit(event(second))
        with system_context(reason="tests.workflows.admission_scope"):
            assert Trigger.objects.admit(event(third))
    assert len(seen) == 3 and None not in seen
    assert len({id(scope) for scope in (*seen, held)}) == 4


@pytest.mark.django_db(transaction=True)
def test_tick_retries_admission_after_a_busy_subject(trigger_setup, monkeypatch, caplog):
    """A domain subject lock after the skip-locked source read must also yield to the next tick."""
    actor, _, record, trigger = trigger_setup
    with system_context(reason="tests.workflows.subject"):
        subject = apps.get_model("workflows_testing", "RunSubjectRecord").objects.create()
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    event = TriggerEvent.system_queryset().get(trigger=trigger)

    def check(self, record, *, actor):
        subject.lock_subject()

    monkeypatch.setattr(Trigger, "trigger_sources", ("record_changed",), raising=False)
    monkeypatch.setattr(Trigger, "check_admission", check)
    caplog.set_level("INFO", logger="angee.workflows")
    if connection.vendor == "postgresql":
        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            subject.lock_subject()
            future, pid = submit(pool, runner.tick)
            wait_for_lock(pid, future)
            result = future.result(timeout=2)
    else:

        def busy():
            raise OperationalError from LockNotAvailable()

        with monkeypatch.context() as patch:
            patch.setattr(subject, "lock_subject", busy)
            result = runner.tick()
    assert result["drained"] == 0 and "redispatched" in result
    assert f"trigger admission for event {event.pk} skipped" in caplog.text
    event.refresh_from_db()
    assert event.evaluated_at is None
    assert runner.tick()["drained"] == 1
    assert WorkflowRun.system_queryset().get().trigger_event_id == event.pk


def test_enable_cannot_persist_an_actorless_system_trigger(trigger_setup):
    _, _, _, trigger = trigger_setup
    with system_context(reason="test.workflow actorless trigger"), pytest.raises(PermissionDenied, match="acting user"):
        Trigger.objects.enable(trigger, actor=None)
    trigger.refresh_from_db()
    assert not trigger.enabled


def test_enable_projects_native_subject_refs_to_the_user_foreign_key(trigger_setup):
    actor, _, _, trigger = trigger_setup
    enabled = Trigger.objects.enable(trigger, actor=to_subject_ref(actor))
    assert enabled.enabled and enabled.workflow.user_id != actor.pk


def test_workflow_principal_grants_are_listable_and_repaired_on_reenable(trigger_setup):
    """The explicit source grant belongs to the workflow user, not the enabler."""
    actor, workflow, record, trigger = trigger_setup
    enabled = Trigger.objects.enable(trigger, actor=actor)
    workflow.refresh_from_db()
    assert workflow.user.kind == "service"
    assert workflow.user.username == f"workflow-{workflow.sqid}"
    assert workflow.user_id != actor.pk
    grants = enabled.granted_relationships(actor=actor)
    assert len(grants) == 1
    grant = grants[0]
    assert (grant.resource_type, grant.resource_id, grant.relation) == (
        "knowledge/vault", str(record.pk), "viewer",
    )
    assert grant.subject_id == str(workflow.user_id)
    assert enabled.granted_targets == [{
        "resource_type": "knowledge/vault", "resource_id": str(record.pk), "relation": "viewer",
        "grant_permission": "write", "grant_resource_type": "workflows/workflow",
        "grant_resource_id": str(workflow.pk),
    }]

    delete_relationship(RelationshipTuple(
        resource=triggers.DelegationTarget.from_stored(enabled.granted_targets[0]).resource,
        relation="viewer", subject=to_subject_ref(workflow.user),
    ))
    assert not enabled.granted_relationships(actor=actor)
    enabled = Trigger.objects.enable(enabled, actor=actor)
    assert len(enabled.granted_relationships(actor=actor)) == 1
    Trigger.objects.disable(enabled, actor=actor)
    assert not active_relationship_model().objects.filter(
        resource_type="knowledge/vault", resource_id=str(record.pk), relation="viewer",
        subject_id=str(workflow.user_id),
    ).exists()


def test_shared_target_survives_until_last_trigger_disables(trigger_setup):
    """Two triggers on one workflow contribute one native tuple without stealing it."""
    actor, workflow, record, first = trigger_setup
    with actor_context(actor):
        second = Trigger.objects.create(
            workflow=workflow, source="record_changed", model_label="knowledge.vault",
        )
    first = Trigger.objects.enable(first, actor=actor)
    second = Trigger.objects.enable(second, actor=actor)
    assert len(second.granted_relationships(actor=actor)) == 1
    first = Trigger.objects.revoke_grant(
        first, actor=actor, resource_type="knowledge/vault", resource_id=str(record.pk), relation="viewer",
    )
    assert not first.enabled and "workflow principal" in first.disabled_reason
    assert len(second.granted_relationships(actor=actor)) == 1
    Trigger.objects.disable(second, actor=actor)
    assert not second.granted_relationships(actor=actor)


def test_revoked_required_grant_disables_admission_with_a_reason(trigger_setup):
    actor, workflow, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    trigger = Trigger.objects.revoke_grant(
        trigger, actor=actor, resource_type="knowledge/vault", resource_id=str(record.pk), relation="viewer",
    )
    assert not trigger.enabled and "workflow principal" in trigger.disabled_reason
    assert not trigger.granted_relationships(actor=actor)
    capture(record)
    assert Trigger.objects.drain() == 0
    assert not WorkflowRun.system_queryset().exists()
    assert workflow.user_id is not None


def test_deleting_trigger_releases_its_grant(trigger_setup):
    """Queryset deletion runs the same tuple cleanup as explicit disable."""
    actor, workflow, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    with system_context(reason="test.trigger.delete_grants"):
        Trigger.objects.filter(pk=trigger.pk).delete()
    assert not active_relationship_model().objects.filter(
        resource_type="knowledge/vault", resource_id=str(record.pk), relation="viewer",
        subject_id=str(workflow.user_id),
    ).exists()


def test_current_state_rejection_rearms_and_admission_survives_prune(trigger_setup):
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    with actor_context(actor):
        record.name = "Later"
        record.save()
    assert Trigger.objects.drain() == 0
    event = TriggerEvent.system_queryset().get()
    assert event.evaluated_at and not event.admitted_at and "no longer matches" in event.rejection
    with actor_context(actor):
        record.name = "Ready"
        record.save()
    capture(record)
    assert Trigger.objects.drain() == 1
    event.refresh_from_db()
    assert event.admitted_at and not event.rejection
    run = event.started_run
    assert run.request_key == f"trigger:{trigger.sqid}:{record.sqid}"
    assert run.trigger_event_id == event.pk
    assert [row.record_public_id for row in StepRecord.system_queryset().filter(run=run)] == [record.sqid]
    run_until(run)
    WorkflowRun.system_queryset().filter(pk=run.pk).update(finished_at=Now() - timedelta(days=91))
    assert WorkflowRun.objects.prune() == 1
    event.refresh_from_db()
    assert event.admitted_at and not WorkflowRun.system_queryset().filter(trigger_event=event).exists()
    with actor_context(actor):
        assert delete_by_public_id(Trigger, trigger.sqid).has_blockers
    capture(record)
    assert Trigger.objects.drain() == 0
    assert not WorkflowRun.system_queryset().exists()


def test_admitted_event_blocks_trigger_purge_preview(trigger_setup):
    """The retained ledger and its started run appear as native deletion blockers."""
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    assert Trigger.objects.drain() == 1
    event = TriggerEvent.system_queryset().get(trigger=trigger)
    with actor_context(actor):
        preview = delete_by_public_id(Trigger, trigger.sqid)
    assert preview.has_blockers
    assert any(blocked.label == str(TriggerEvent._meta.verbose_name_plural) for blocked in preview.blocked)
    assert Trigger.system_queryset().filter(pk=trigger.pk).exists()
    assert event.started_run.trigger_event_id == event.pk


def test_enabler_losing_record_read_does_not_change_principal_admission(trigger_setup):
    admin, workflow, _, trigger = trigger_setup
    editor = create_user("trigger-actor", audience="member")
    workflow.with_actor(admin).grant_record_access("editor", editor)
    record = vault_for(editor, name="Ready")
    Trigger.objects.enable(trigger, actor=editor)
    capture(record)
    Vault.system_queryset().filter(pk=record.pk).update(owner=create_user("replacement-owner", audience="member"))
    with system_context(reason="test.workflow principal admission"):
        assert Trigger.objects.drain() == 1
    event = TriggerEvent.system_queryset().get(record_object_id=record.pk)
    assert event.admitted_at and not event.rejection
    assert WorkflowRun.system_queryset().get().run_as_id == workflow.user_id


def test_condition_cannot_observe_records_hidden_from_the_principal(trigger_setup, monkeypatch):
    """An elevated drain filters records through the principal's source grant."""
    admin, workflow, visible, trigger = trigger_setup
    hidden = vault_for(create_user("hidden-vault-owner", audience="member"), name="Ready")

    def targets(cls, candidate):
        return (triggers.DelegationTarget(to_object_ref(visible), "viewer", "write"),)

    monkeypatch.setattr(Vault, "record_changed_grant_targets", classmethod(targets))
    Trigger.objects.enable(trigger, actor=admin)
    capture(hidden)
    capture(visible)
    with system_context(reason="test principal scoped condition"):
        assert Trigger.objects.drain() == 1
    denied = TriggerEvent.system_queryset().get(record_object_id=hidden.pk)
    admitted = TriggerEvent.system_queryset().get(record_object_id=visible.pk)
    assert denied.evaluated_at and denied.admitted_at is None and "inaccessible" in denied.rejection
    assert admitted.admitted_at and admitted.rejection == ""
    assert WorkflowRun.system_queryset().get().run_as_id == workflow.user_id


def test_editor_publication_cannot_use_principal_grants(trigger_setup, monkeypatch):
    admin, workflow, record, trigger = trigger_setup
    editor = create_user("trigger-publisher", audience="member")
    workflow.with_actor(admin).grant_record_access("editor", editor)
    restrict_source_grant_to_record(monkeypatch, record)
    Trigger.objects.enable(trigger, actor=admin)
    load_workflow(document("entry", "finish"), key=workflow.key, actor=editor,
                  subject_model="knowledge.Vault")
    capture(record)

    assert Trigger.objects.drain() == 0
    trigger.refresh_from_db()
    event = TriggerEvent.system_queryset().get(trigger=trigger)
    assert not trigger.enabled
    assert "Version 2" in trigger.disabled_reason
    assert "trigger-publisher" in trigger.disabled_reason
    assert "viewer" in trigger.disabled_reason
    assert "vault_viewer" not in trigger.disabled_reason
    assert event.rejection == trigger.disabled_reason
    assert not WorkflowRun.system_queryset().exists()


def test_admin_publication_keeps_principal_admission(trigger_setup):
    admin, workflow, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=admin)
    capture(record)
    assert Trigger.objects.drain() == 1
    assert WorkflowRun.system_queryset().get().version.published_by_id == admin.pk


def test_system_installed_publication_keeps_principal_admission(trigger_setup):
    admin, workflow, record, trigger = trigger_setup
    with system_context(reason="test.workflow system installation"):
        installed = load_workflow(document("entry", "finish"), key=workflow.key,
                                  subject_model="knowledge.Vault")
    assert installed.published.published_by_id is None
    Trigger.objects.enable(trigger, actor=admin)
    capture(record)
    assert Trigger.objects.drain() == 1
    assert WorkflowRun.system_queryset().get().version_id == installed.published_id


def test_publisher_losing_delegation_stops_later_admission(trigger_setup):
    admin, workflow, record, trigger = trigger_setup
    editor = create_user("revoked-publisher", audience="member")
    workflow.with_actor(admin).grant_record_access("editor", editor)
    load_workflow(document("entry", "finish"), key=workflow.key, actor=editor,
                  subject_model="knowledge.Vault")
    Trigger.objects.enable(trigger, actor=admin)
    workflow.with_actor(admin).revoke_record_access("editor", editor)
    capture(record)

    assert Trigger.objects.drain() == 0
    trigger.refresh_from_db()
    assert not trigger.enabled and "revoked-publisher" in trigger.disabled_reason
    assert not WorkflowRun.system_queryset().exists()


def test_missing_stored_grant_provenance_requires_reenable(trigger_setup):
    admin, workflow, record, trigger = trigger_setup
    trigger = Trigger.objects.enable(trigger, actor=admin)
    stored = [{key: value for key, value in target.items() if not key.startswith("grant_")}
              for target in trigger.granted_targets]
    Trigger.system_queryset().filter(pk=trigger.pk).update(granted_targets=stored)
    capture(record)

    assert Trigger.objects.drain() == 0
    trigger.refresh_from_db()
    assert not trigger.enabled
    assert "grant provenance is missing" in trigger.disabled_reason
    assert "enable the trigger again" in trigger.disabled_reason


def test_child_start_refuses_version_published_without_principal_delegation(trigger_setup, monkeypatch, register_step):
    admin, workflow, record, trigger = trigger_setup
    editor = create_user("child-publisher", audience="member")
    child = load_workflow(document("entry"), key="untrusted-child", actor=admin)
    child.with_actor(admin).grant_record_access("editor", editor)
    load_workflow(document("entry", "finish"), key=child.key, actor=editor)

    class StartChild(Step[Value, Value, None]):
        key = "start_untrusted_child"

        def run(self, ctx):
            ctx.start_run(child)
            return ctx.done(ctx.input)

    register_step(StartChild)
    load_workflow(document("entry", step=StartChild.key), key=workflow.key, actor=admin,
                  subject_model="knowledge.Vault")
    restrict_source_grant_to_record(monkeypatch, record)
    Trigger.objects.enable(trigger, actor=admin)
    workflow.refresh_from_db()
    child.with_actor(admin).grant_record_access("commenter", workflow.user)
    capture(record)
    assert Trigger.objects.drain() == 1
    parent = WorkflowRun.system_queryset().get(trigger_event__trigger=trigger)
    run_until(parent)
    assert parent.status == "failed"
    attempt = StepAttempt.system_queryset().get(step_run__run=parent)
    assert "child-publisher" in attempt.error and "viewer" in attempt.error
    assert not WorkflowRun.system_queryset().filter(parent_step__run=parent).exists()


def test_deleted_record_is_rejected_instead_of_remaining_pending(trigger_setup):
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    with actor_context(actor):
        record.delete()
    assert Trigger.objects.drain() == 0
    event = TriggerEvent.system_queryset().get()
    assert event.evaluated_at and event.rejection and event.admitted_at is None


def test_drain_bound_counts_candidates_including_rejections(trigger_setup, monkeypatch):
    actor, _, _, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    monkeypatch.setattr(triggers, "TRIGGER_DRAIN_LIMIT", 3)
    for index in range(5):
        capture(vault_for(actor, name=f"Pending {index}"))
    assert Trigger.objects.drain() == 0
    assert TriggerEvent.system_queryset().filter(evaluated_at__isnull=False).count() == 3
    assert Trigger.objects.drain() == 0
    assert TriggerEvent.system_queryset().filter(evaluated_at__isnull=False).count() == 5


@pytest.mark.parametrize("condition", [
    {"not_a_field": {"_eq": "value"}}, {"name": {"_unknown": "value"}},
])
def test_conditions_use_actual_resource_fields_and_operators(trigger_setup, condition):
    actor, _, _, trigger = trigger_setup
    trigger.condition = condition
    with actor_context(actor), pytest.raises(ValidationError):
        trigger.save()


def test_condition_depth_is_bounded_and_stale_configuration_disables(trigger_setup):
    actor, _, record, trigger = trigger_setup
    trigger.condition = {}
    for _ in range(13):
        trigger.condition = {"_not": trigger.condition}
    with actor_context(actor), pytest.raises(ValidationError, match="nesting depth"):
        trigger.save()
    trigger.refresh_from_db()
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    Trigger.system_queryset().filter(pk=trigger.pk).update(condition={"removed_field": {"_eq": "x"}})
    assert Trigger.objects.drain() == 0
    trigger.refresh_from_db()
    assert not trigger.enabled and "removed_field" in trigger.disabled_reason


def test_invalid_public_id_condition_matches_no_records(trigger_setup):
    actor, _, record, trigger = trigger_setup
    trigger.condition = {"id": {"_eq": "bad-public-id"}}
    with actor_context(actor):
        trigger.save()
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    assert Trigger.objects.drain() == 0
    trigger.refresh_from_db()
    event = TriggerEvent.system_queryset().get()
    assert trigger.enabled and not trigger.disabled_reason
    assert "no longer matches the condition" in event.rejection
    assert event.evaluated_at and not event.admitted_at


@pytest.mark.parametrize("source_path", [
    "tests.missing_trigger_source.RecordChanged", "tests.workflow_steps.MissingTriggerSource",
])
def test_unimportable_source_disables_and_keeps_the_row_readable(trigger_setup, settings, source_path):
    """Runtime source disappearance is configuration failure, preserving repair diagnostics."""
    actor, _, record, trigger = trigger_setup
    schema = addon_schema(workflow_schema.schemas, "console")
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES = {
        **settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES, "record_changed": source_path,
    }
    assert Trigger.objects.drain() == 0
    trigger.refresh_from_db()
    event = TriggerEvent.system_queryset().get()
    assert not trigger.enabled and "cannot be loaded" in trigger.disabled_reason
    assert event.rejection == trigger.disabled_reason and event.evaluated_at and not event.admitted_at
    data = result_data(execute_schema(schema, """query($id: String!) {
      trigger(where: {id: {_eq: $id}}) { id source source_model display_name enabled disabled_reason }
    }""", {"id": trigger.sqid}, user=actor))["trigger"]
    assert len(data) == 1 and data[0]["source_model"] == "knowledge.Vault"
    assert data[0]["display_name"] == "record_changed: vault"
    assert data[0]["enabled"] is False
    assert data[0]["disabled_reason"] == trigger.disabled_reason


def test_capture_failure_preserves_the_enclosing_write(trigger_setup, monkeypatch, caplog):
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)

    def fail(*args, **kwargs):
        raise IntegrityError("capture failed")

    monkeypatch.setattr(triggers.TriggerEventQuerySet, "update_or_create", fail)
    with transaction.atomic(), actor_context(actor):
        record.name = "Retained"
        record.save()
        capture(record)
        assert Vault.objects.filter(pk=record.pk, name="Retained").exists()
    assert "Workflow trigger capture failed" in caplog.text


def test_watch_capture_failure_preserves_the_native_save(trigger_setup, monkeypatch, caplog):
    """The shared capture savepoint rolls back its ledger, retaining the source write."""
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)

    def fail(*args, **kwargs):
        raise IntegrityError("watch capture failed")

    monkeypatch.setattr(StepWatch.objects, "record_changes", fail)
    with transaction.atomic(), actor_context(actor):
        record.name = "Retained despite capture failure"
        record.save()
        assert Vault.objects.filter(pk=record.pk, name=record.name).exists()
    assert not TriggerEvent.system_queryset().exists()
    assert "Workflow source capture failed" in caplog.text


def test_watch_audit_failure_preserves_the_source_and_trigger_event(trigger_setup, caplog):
    """Watch capture owns its audit write and leaves sibling admission intact."""
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)

    def fail_audit(execute, sql, params, many, context):
        if (statement_startswith(sql, f'INSERT INTO "{PermissionAuditEvent._meta.db_table}"')
                and "workflows.watch_capture" in (params or ())):
            return execute("SELECT missing_watch_audit_column", None, many, context)
        return execute(sql, params, many, context)

    with transaction.atomic(), actor_context(actor), connection.execute_wrapper(fail_audit):
        record.name = "Retained after watch audit failure"
        record.save(update_fields=("name",))
        assert Vault.objects.filter(pk=record.pk, name=record.name).exists()
    assert TriggerEvent.system_queryset().filter(trigger=trigger, record_object_id=record.pk).exists()
    assert "Workflow watch capture failed" in caplog.text and "missing_watch_audit_column" in caplog.text


@pytest.mark.parametrize("model_label", ["workflows.workflow", "decisions.decision", "auth.user"])
def test_recursive_and_non_opted_models_are_refused(trigger_setup, model_label):
    actor, _, _, trigger = trigger_setup
    trigger.model_label = model_label
    with actor_context(actor), pytest.raises(ValidationError):
        trigger.save()


def test_resource_condition_rejects_field_gated_reads(execution):
    """The compiler uses the resource catalogue, which excludes read__error fields."""
    owner = GraphQLSchemas([make_addon(schemas=workflow_schema.schemas)])
    with pytest.raises(ValidationError, match="unknown field 'error'"):
        owner.resource_filter(StepAttempt, {"error": {"_eq": "hidden"}})


def test_resource_condition_reuses_expression_extensions_and_public_id_decoders(trigger_setup):
    """Stored filters follow the same final input extension and SQL alias as requests."""
    actor, _, record, _ = trigger_setup

    @strawberry_django.type(Vault)
    class FilterVault(AngeeNode):
        name: str

    resource = hasura_model_resource(
        FilterVault, model=Vault, name="filter_vault", filterable=("id", "name", "upper_name"),
        filter_expressions={"upper_name": Upper("name", output_field=models.CharField())},
        sortable=("id",), aggregatable=(),
        insert=False, update=False, delete=False,
    )
    owner = GraphQLSchemas([make_addon(schemas={"console": {
        "query": [resource.query], "types": resource.types,
    }})])
    condition = owner.resource_filter(Vault, {"_and": [
        {"id": {"_eq": str(record.sqid)}}, {"upper_name": {"_eq": "READY"}},
    ]})
    assert list(condition(Vault.objects.with_actor(actor)).values_list("pk", flat=True)) == [record.pk]


@pytest.mark.parametrize("field", ["condition", "source", "model_label"])
@pytest.mark.parametrize("partial", [False, True])
def test_enabled_configuration_edits_require_disable(
    execution, trigger_resource_schema, monkeypatch, settings, field, partial,
):
    """A co-editor cannot change a live rule or scope using its standing grants."""
    actor, _ = execution
    workflow = load_workflow(document("entry"), key="source-stability", actor=actor)
    editor = create_user("trigger-co-editor", audience="member")
    workflow.with_actor(actor).grant_record_access("editor", editor)
    register_other_changed(settings, monkeypatch)
    vault_for(actor, name="Configuration source")
    with actor_context(actor):
        trigger = Trigger.objects.create(workflow=workflow, source="record_changed", model_label="knowledge.vault")
    trigger = Trigger.objects.enable(trigger, actor=actor)
    trigger.with_actor(editor)
    replacement = {"condition": {"name": {"_eq": "Ready"}}, "source": "other_changed",
                   "model_label": "knowledge.page"}[field]
    setattr(trigger, field, replacement)
    with actor_context(editor), pytest.raises(ValidationError, match="Disable the trigger before editing"):
        trigger.save(**({"update_fields": (field,)} if partial else {}))
    trigger.refresh_from_db()
    assert trigger.enabled and trigger.workflow.user_id != actor.pk
    assert getattr(trigger, field) != replacement
    trigger = Trigger.objects.disable(trigger, actor=editor)
    trigger.with_actor(editor)
    setattr(trigger, field, replacement)
    with actor_context(editor):
        trigger.save(**({"update_fields": (field,)} if partial else {}))
    trigger.refresh_from_db()
    expected = Page._meta.label if field == "model_label" else replacement
    assert not trigger.enabled and getattr(trigger, field) == expected


class OtherChanged(triggers.RecordChanged):
    """A refinement of the native save source registered under its own key."""

    key = "other_changed"


def register_other_changed(settings, monkeypatch):
    """Add the refinement to the source registry and its field choices for one test."""
    settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES = {
        **settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES,
        "other_changed": f"{OtherChanged.__module__}.OtherChanged",
    }
    source_field = Trigger._meta.get_field("source")
    monkeypatch.setattr(source_field, "choices_enum", impl_choices_enum(triggers.TriggerSource))


@pytest.mark.django_db(transaction=True)
def test_refined_source_shares_the_one_capture_of_its_bases_event(
    execution, trigger_setup, register_step, settings, monkeypatch,
):
    """One native save feeds both source keys and captures its watch once."""
    actor, workflow, record, trigger = trigger_setup
    _, sent = execution
    register_other_changed(settings, monkeypatch)
    vault_for(actor, name="Configuration source")
    with actor_context(actor):
        refined = Trigger.objects.create(workflow=workflow, source="other_changed", model_label="knowledge.vault")
    for row in (trigger, refined):
        Trigger.objects.enable(row, actor=actor)
    register_step(Watch)
    with actor_context(actor):
        record.name = "Waiting"  # The watcher parks until the record is ready again.
        record.save(update_fields=("name",))
    locked = []
    lock = models.QuerySet.select_for_update

    def count_lock(rows, nowait=False, skip_locked=False, of=(), no_key=False):
        if rows.model is Vault:
            locked.append((nowait, skip_locked, of, no_key))
        return lock(rows, nowait, skip_locked, of, no_key)

    monkeypatch.setattr(models.QuerySet, "select_for_update", count_lock)
    run, _step = start_watcher(Watch, record, actor)
    run_until(run)
    assert StepWatch.system_queryset().count() == 1
    expected_lock = (False, False, row_lock_paths(Vault), True)
    # Reading the predicate and installing its watch each lock the target's tables.
    assert locked == [expected_lock, expected_lock]
    locked.clear()
    sent.clear()
    with actor_context(actor):
        record.name = "Ready"
        record.save(update_fields=("name",))
    monkeypatch.setattr(models.QuerySet, "select_for_update", lock)
    # The native dispatcher locks the source once for admission and watch capture.
    assert locked == [expected_lock]
    assert len(record_wakes(sent)) == 1
    assert set(TriggerEvent.system_queryset().values_list("trigger_id", flat=True)) == {trigger.pk, refined.pk}
    assert Trigger.objects.drain() == 2
    assert not TriggerEvent.system_queryset().filter(admitted_at=None).exists()


def test_registry_connects_a_refined_source_through_its_base_only(settings, monkeypatch):
    """A refinement never subscribes again to the native event its registered base owns."""
    register_other_changed(settings, monkeypatch)
    connected = []
    monkeypatch.setattr(triggers.RecordChanged, "connect", classmethod(connected.append))
    assert OtherChanged in triggers.RecordChanged.registered()
    triggers.TriggerSource.connect_registered()
    assert connected == [triggers.RecordChanged]


@pytest.mark.parametrize("bulk", [False, True])
def test_bulk_authoring_cannot_bypass_trigger_configuration_owner(trigger_setup, bulk):
    """Authored bulk writes cannot retain activation while bypassing model validation."""
    admin, workflow, _, trigger = trigger_setup
    editor = create_user("trigger-bulk-editor", audience="member")
    workflow.with_actor(admin).grant_record_access("editor", editor)
    trigger = Trigger.objects.enable(trigger, actor=admin)
    original = trigger.condition
    trigger.condition = {}
    queryset = Trigger.objects.with_actor(editor).filter(pk=trigger.pk)
    with pytest.raises(ValidationError, match="save"):
        if bulk:
            queryset.bulk_update([trigger], ["condition"])
        else:
            queryset.update(condition={})
    trigger.refresh_from_db()
    assert trigger.condition == original and trigger.enabled and trigger.workflow.user_id != admin.pk


def test_bulk_creation_cannot_borrow_another_users_trigger_authority(trigger_setup):
    """A workflow editor must use the enable owner to grant its principal."""
    admin, workflow, _, trigger = trigger_setup
    editor = create_user("trigger-bulk-creator", audience="member")
    workflow.with_actor(admin).grant_record_access("editor", editor)
    forged = Trigger(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
        enabled=True,
    )
    with pytest.raises(ValidationError, match="save"):
        Trigger.objects.with_actor(editor).bulk_create([forged])
    assert list(Trigger.system_queryset().values_list("pk", flat=True)) == [trigger.pk]
    installed = Trigger(workflow=workflow, source="record_changed", model_label="knowledge.vault")
    assert Trigger.system_queryset().bulk_create([installed]) == [installed]
    assert not installed.enabled


@pytest.mark.parametrize("boundary", ["enable", "check_access", "check_admission", "trigger_input"])
def test_trigger_actor_boundaries_drop_ambient_system_privileges(trigger_setup, monkeypatch, boundary):
    """Enable checks the author; admission hooks act as the workflow principal."""
    admin, workflow, record, trigger = trigger_setup
    actor = create_user("trigger-hook-actor", audience="member")
    workflow.with_actor(admin).grant_record_access("editor", actor)
    record = vault_for(actor, name="Ready")
    hidden = vault_for(admin, name="Hidden")
    seen = []

    def observe(*args, **kwargs):
        seen.append((is_sudo(), current_actor(), Vault.objects.filter(pk=hidden.pk).exists()))
        return {}

    if boundary == "enable":
        monkeypatch.setattr(triggers.RecordChanged, "check_access", observe)
    with system_context(reason="test trigger enable actor boundary"):
        trigger = Trigger.objects.enable(trigger, actor=actor)
    if boundary != "enable":
        owner = triggers.RecordChanged if boundary == "check_access" else Trigger
        if owner is Trigger:
            monkeypatch.setattr(Trigger, "trigger_sources", ("record_changed",), raising=False)
        monkeypatch.setattr(owner, boundary, observe)
        capture(record)
        with system_context(reason="test trigger admission actor boundary"):
            assert Trigger.objects.drain() == 1
    assert seen == ([(False, to_subject_ref(actor), False)] if boundary == "enable"
                    else [(False, to_subject_ref(workflow.user), True)])


def test_enabler_deactivation_does_not_disable_principal_admission(trigger_setup):
    """The enabling user's lifecycle does not change the standing principal."""
    admin, workflow, record, trigger = trigger_setup
    actor = create_user("trigger-deactivated-actor", audience="member")
    workflow.with_actor(admin).grant_record_access("editor", actor)
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    type(actor).system_queryset().filter(pk=actor.pk).update(is_active=False)
    assert Trigger.objects.drain() == 1
    trigger.refresh_from_db()
    assert trigger.enabled
    assert WorkflowRun.system_queryset().get().run_as_id == workflow.user_id


def test_domain_hooks_own_input_and_rejections_without_disabling(trigger_setup, monkeypatch):
    """Domain policy runs as the principal and rolls back when admission rejects."""
    admin, workflow, record, trigger = trigger_setup
    actor = create_user("trigger-domain-actor", audience="member")
    workflow.with_actor(admin).grant_record_access("editor", actor)
    record = vault_for(actor, name="Ready")
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    seen = []

    def reject(self, record, *, actor):
        seen.append(actor.pk)
        raise ValidationError("Domain admission declined.")

    monkeypatch.setattr(Trigger, "trigger_sources", ("record_changed",), raising=False)
    monkeypatch.setattr(Trigger, "check_admission", reject)
    assert Trigger.objects.drain() == 0
    record.refresh_from_db()
    assert record.name == "Ready" and seen == [workflow.user_id]
    assert Trigger.system_queryset().get(pk=trigger.pk).enabled
    assert "Domain admission declined" in TriggerEvent.system_queryset().get().rejection
    monkeypatch.setattr(Trigger, "check_admission", lambda self, record, *, actor: None)
    monkeypatch.setattr(Trigger, "trigger_input", lambda self, record: {"value": record.pk})
    capture(record)
    assert Trigger.objects.drain() == 1
    assert WorkflowRun.system_queryset().get().input == {"value": record.pk}


def test_transient_trigger_error_remains_pending_for_later_drain(trigger_setup, monkeypatch):
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    original = Trigger.trigger_input
    calls = 0

    def transient(self, record):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("temporary connection failure")
        return original(self, record)

    monkeypatch.setattr(Trigger, "trigger_sources", ("record_changed",), raising=False)
    monkeypatch.setattr(Trigger, "trigger_input", transient)
    assert Trigger.objects.drain() == 0
    event = TriggerEvent.system_queryset().get()
    assert event.evaluated_at is None and event.rejection == ""
    assert Trigger.objects.drain() == 1


def test_unexpected_trigger_configuration_error_isolates_candidate(trigger_setup, monkeypatch, caplog):
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    second = vault_for(actor, name="Other")
    capture(record)
    capture(second)
    original = Trigger.validate_configuration

    def broken(self):
        if self.pk == trigger.pk and not getattr(self, "_retried", False):
            raise RuntimeError("unexpected configuration bug")
        return original(self)

    monkeypatch.setattr(Trigger, "validate_configuration", broken)
    # A second trigger owns an independent candidate in the same drain.
    with actor_context(actor):
        other = Trigger.objects.create(
            workflow=trigger.workflow, source="record_changed", model_label="knowledge.vault",
            condition={},
        )
    Trigger.objects.enable(other, actor=actor)
    capture(second)
    assert Trigger.objects.drain() >= 1
    assert "unexpected configuration bug" in caplog.text
    assert TriggerEvent.system_queryset().filter(trigger=trigger, evaluated_at__isnull=True).exists()


def test_domain_rejection_is_sanitized(trigger_setup, monkeypatch):
    actor, _, record, trigger = trigger_setup
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)

    def reject(self, record, *, actor):
        raise ValidationError("Rejected\x00 secret")

    monkeypatch.setattr(Trigger, "trigger_sources", ("record_changed",), raising=False)
    monkeypatch.setattr(Trigger, "check_admission", reject)
    assert Trigger.objects.drain() == 0
    event = TriggerEvent.system_queryset().get()
    assert "Rejected" in event.rejection and "\x00" not in event.rejection


def test_trigger_hook_contributions_are_source_scoped_and_conflicts_fail():
    seen = []

    class RecordHook:
        trigger_sources = ("record_changed",)

        def trigger_input(self, record):
            return {"record": record}

        def check_admission(self, record, *, actor):
            seen.append("record")

    class MessageHook:
        trigger_sources = ("message_ingested",)

        def trigger_input(self, record):
            return {"message": record}

        def check_admission(self, record, *, actor):
            seen.append("message")

    class Combined(RecordHook, MessageHook):
        source = "record_changed"
        _trigger_hooks = Trigger._trigger_hooks
        admission_input = Trigger.admission_input
        admit_record = Trigger.admit_record

    trigger = Combined()
    hooks = trigger._trigger_hooks("trigger_input")
    assert hooks == [RecordHook.trigger_input]
    assert trigger._trigger_hooks("check_admission") == [RecordHook.check_admission]
    assert trigger.admission_input("row") == {"record": "row"}
    trigger.admit_record("row", actor=None)
    assert seen == ["record"]
    trigger.source = "other"
    assert trigger.admission_input("row") == {}
    trigger.admit_record("row", actor=None)
    assert seen == ["record"]

    class AnotherRecordHook:
        trigger_sources = ("record_changed",)

        def trigger_input(self, record):
            return {"other": record}

    class Conflict(RecordHook, AnotherRecordHook):
        source = "record_changed"

    with pytest.raises(ImproperlyConfigured, match="Multiple trigger_input"):
        Trigger._trigger_hooks(Conflict(), "trigger_input")


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires native PostgreSQL table lock modes.")
def test_source_capture_locks_untyped_concrete_ancestors(monkeypatch):
    """Selecting only the child's PK must not silently drop its parent's OF lock."""
    with system_context(reason="native source ancestor lock fixture"):
        record = TypedCaptureChild.objects.create(title="Parent", detail="Observed child")
    seen = []
    manager = TriggerEvent.objects
    native = manager.record_changes

    def observe(model, records, *, source="record_changed"):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT relation::regclass::text FROM pg_locks "
                "WHERE pid = pg_backend_pid() AND mode = 'RowShareLock' "
                "AND relation IN (%s::regclass, %s::regclass)",
                [UntypedCaptureParent._meta.db_table, TypedCaptureChild._meta.db_table],
            )
            seen.append({row[0] for row in cursor.fetchall()})
        return native(model, records, source=source)

    monkeypatch.setattr(manager, "record_changes", observe)
    triggers.RecordChanged.dispatch(TypedCaptureChild, record)
    assert seen and all(
        tables == {UntypedCaptureParent._meta.db_table, TypedCaptureChild._meta.db_table}
        for tables in seen
    )
