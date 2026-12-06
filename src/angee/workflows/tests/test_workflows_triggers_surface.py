"""Trigger authoring, activation and ledger reads use the framework resource owners."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from graphql import GraphQLEnumType, GraphQLEnumValue
from rebac import (
    RelationshipTuple,
    WildcardSubject,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)

from angee.base.testing.packages import make_addon, write_addon_package
from angee.graphql.data.resource_fields import _field_enum_values
from angee.graphql.impl import ConsoleImplChoicesQuery
from angee.graphql.impl import impl_choices as graphql_impl_choices
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows import schema as workflow_schema
from angee.workflows import triggers
from angee.workflows.testing.drivers import load_workflow
from angee.workflows.testing.steps import document
from angee.workflows.testing.triggers import capture
from angee.workflows.testing.triggers import trigger_resource_schema as trigger_resource_schema
from angee.workflows.triggers import TriggerGrantTarget, TriggerSource
from angee.workflows_messaging.sources import MessageIngested

Integration = apps.get_model("integrate", "Integration")
Resource = apps.get_model("resources", "Resource")
Trigger = apps.get_model("workflows", "Trigger")
TriggerEvent = apps.get_model("workflows", "TriggerEvent")
Vault = apps.get_model("knowledge", "Vault")
Vendor = apps.get_model("integrate", "Vendor")

pytestmark = pytest.mark.usefixtures("workflow_step_classes")


class FixedVaultSource(TriggerSource):
    """Exercise a fixed model authored with Django's lowercase label spelling."""

    key = "record_changed"
    label = "Vault event"
    model_label = "knowledge.vault"


class WatchOnlyVaultSource(FixedVaultSource):
    """Observation-only sources must not be offered for admission selection."""

    key = "watch_only_vault"
    watch_only = True


@pytest.mark.parametrize("enum_transport", [True, False])
def test_trigger_picker_policy_filters_graphql_choices_and_resource_options(settings, monkeypatch, enum_transport):
    settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES = {
        **settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES,
        "watch_only_vault": f"{__name__}.WatchOnlyVaultSource",
    }
    field = Trigger._meta.get_field("source")
    monkeypatch.setattr(field, "choices", [("record_changed", "Record changed"), ("watch_only_vault", "Watch")])
    value = GraphQLEnumType("TriggerSourceProbe", {
        "RECORD_CHANGED": GraphQLEnumValue("record_changed"),
        "WATCH_ONLY_VAULT": GraphQLEnumValue("watch_only_vault"),
    }) if enum_transport else None

    choices = graphql_impl_choices("workflows.Trigger", "source")
    options = _field_enum_values(field, value)

    assert "record_changed" in {choice.key for choice in choices}
    assert "watch_only_vault" not in {choice.key for choice in choices}
    assert [option.value for option in options] == ["RECORD_CHANGED" if enum_transport else "record_changed"]


@pytest.fixture
def trigger_surface(execution, trigger_resource_schema):
    """Use a real resource model, workflow grants and a model-owned source opt-in."""
    admin, _sent = execution
    workflow = load_workflow(document("entry"), key="trigger-surface", actor=admin)
    editor, viewer, starter = (create_user(name) for name in ("trigger-editor", "trigger-viewer", "trigger-starter"))
    for role, actor in (("editor", editor), ("viewer", viewer), ("starter", starter)):
        workflow.with_actor(admin).grant_record_access(role, actor)
    return addon_schema(workflow_schema.schemas, "console"), workflow, editor, viewer, starter


def test_native_trigger_crud_and_actions_keep_activation_server_owned(trigger_surface):
    """A workflow editor can author and enable; readers cannot modify activation."""
    schema, workflow, editor, viewer, starter = trigger_surface
    create = """mutation($workflow: ID!) {
      insert_trigger_one(object: {
        workflow: $workflow, source: "record_changed", model_label: "knowledge.vault", condition: {}
      }) { id enabled disabled_reason source_model can_edit }
    }"""
    variables = {"workflow": workflow.sqid}
    for reader in (viewer, starter):
        assert execute_schema(schema, create, variables, user=reader).errors
    inserted = result_data(execute_schema(schema, create, variables, user=editor))["insert_trigger_one"]
    assert inserted["enabled"] is False
    assert inserted["disabled_reason"] == "" and inserted["source_model"] == "knowledge.Vault"
    assert inserted["can_edit"] is True
    trigger = Trigger.system_queryset().get(sqid=inserted["id"])
    read = "query { trigger { id can_edit } }"
    for reader in (viewer, starter):
        assert result_data(execute_schema(schema, read, user=reader))["trigger"] == [
            {"id": trigger.sqid, "can_edit": False},
        ]
    enable = "mutation($id: ID!) { enable_workflow_trigger(id: $id) { ok } }"
    for reader in (viewer, starter):
        assert not result_data(execute_schema(schema, enable, {"id": trigger.sqid}, user=reader))[
            "enable_workflow_trigger"
        ]["ok"]
    assert result_data(execute_schema(schema, enable, {"id": trigger.sqid}, user=editor))[
        "enable_workflow_trigger"
    ]["ok"]
    trigger = Trigger.system_queryset().get(pk=trigger.pk)
    assert trigger.enabled and trigger.workflow.user_id != editor.pk
    for name in ("trigger_insert_input", "trigger_set_input"):
        fields = schema._schema.get_type(name).fields
        assert {"enabled", "disabled_reason", "execution_actor", "user"}.isdisjoint(fields)
    assert "workflow" not in schema._schema.get_type("trigger_set_input").fields
    edit = """mutation($id: String!) {
      update_trigger_by_pk(pk_columns: {id: $id}, _set: {condition: {name: {_eq: "Ready"}}}) { id }
    }"""
    rejected = execute_schema(schema, edit, {"id": trigger.sqid}, user=editor)
    assert rejected.errors and any("Disable the trigger before editing" in error.message for error in rejected.errors)
    trigger.refresh_from_db()
    assert trigger.enabled and trigger.condition == {}
    disable = "mutation($id: ID!) { disable_workflow_trigger(id: $id) { ok } }"
    assert result_data(execute_schema(schema, disable, {"id": trigger.sqid}, user=editor))[
        "disable_workflow_trigger"
    ]["ok"]
    trigger = Trigger.system_queryset().get(pk=trigger.pk)
    assert not trigger.enabled
    result_data(execute_schema(schema, edit, {"id": trigger.sqid}, user=editor))
    assert Trigger.system_queryset().get(pk=trigger.pk).condition == {"name": {"_eq": "Ready"}}
    result_data(execute_schema(schema, """mutation($id: String!) {
      delete_trigger_by_pk(id: $id) { id }
    }""", {"id": trigger.sqid}, user=editor))
    assert not Trigger.system_queryset().filter(pk=trigger.pk).exists()


def test_enable_preview_discloses_grants_and_run_readers_only_to_enablers(trigger_surface):
    schema, workflow, editor, viewer, starter = trigger_surface
    admin = workflow.created_by
    group = apps.get_model("iam", "Group")
    with system_context(reason="test.workflow reader group"):
        reviewers = group.objects.create(name="Reviewers")
    workflow.with_actor(admin).grant_record_access("viewer", reviewers)
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    query = """query($id: String!) {
      trigger_by_pk(id: $id) { enable_preview { grants run_readers } }
    }"""
    variables = {"id": trigger.sqid}
    preview = result_data(execute_schema(schema, query, variables, user=editor))[
        "trigger_by_pk"
    ]["enable_preview"]
    assert preview["grants"] == ["Member on vault viewer (knowledge role)"]
    assert f"User: {editor.username}" in preview["run_readers"]
    assert f"User: {viewer.username}" in preview["run_readers"]
    assert "Group: Reviewers" in preview["run_readers"]
    assert f"User: {starter.username}" not in preview["run_readers"]
    for actor in (viewer, starter):
        assert result_data(execute_schema(schema, query, variables, user=actor))[
            "trigger_by_pk"
        ]["enable_preview"] is None


def test_enable_preview_hides_reader_list_from_editor_without_delegation(trigger_surface, monkeypatch):
    schema, workflow, editor, _viewer, _starter = trigger_surface
    owner = workflow.created_by
    target = vault_for(owner, name="Private delegation target")

    def grants(cls, trigger):
        return (TriggerGrantTarget(to_object_ref(target), "reader", "write"),)

    monkeypatch.setattr(Vault, "record_changed_grant_targets", classmethod(grants))
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    query = "query($id: String!) { trigger_by_pk(id: $id) { can_edit enable_preview { run_readers } } }"
    result = result_data(execute_schema(schema, query, {"id": trigger.sqid}, user=editor))["trigger_by_pk"]
    assert result == {"can_edit": True, "enable_preview": None}


def test_enable_preview_lists_only_named_wildcard_readers(trigger_surface, monkeypatch):
    _schema, workflow, editor, viewer, _starter = trigger_surface
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    expected = Trigger.objects.enable_preview(trigger, actor=editor)
    store = triggers.backend()
    lookup = store.lookup_subjects

    def subjects(**kwargs):
        return (WildcardSubject(kwargs["subject_type"], frozenset()), *lookup(**kwargs))

    monkeypatch.setattr(store, "lookup_subjects", subjects)
    preview = Trigger.objects.enable_preview(trigger, actor=editor)
    assert preview == expected
    assert f"User: {viewer.username}" in preview.run_readers


def test_trigger_grants_are_visible_and_revocable_through_the_authoring_surface(trigger_surface):
    schema, workflow, editor, viewer, _starter = trigger_surface
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    Trigger.objects.enable(trigger, actor=editor)
    query = """query($id: String!) {
      trigger_by_pk(id: $id) {
        id can_edit enabled disabled_reason
        grants { resource_type resource_id relation relation_label target_kind target_label }
      }
    }"""
    for actor, can_edit in ((editor, True), (viewer, False)):
        data = result_data(execute_schema(schema, query, {"id": trigger.sqid}, user=actor))["trigger_by_pk"]
        assert data["can_edit"] is can_edit
        assert data["grants"] == [{
            "resource_type": "knowledge/role", "resource_id": "vault_viewer",
            "relation": "member", "relation_label": "Member", "target_kind": "knowledge role", "target_label": None,
        }]
    revoke = """mutation($id: ID!) {
      revoke_workflow_trigger_grant(
        id: $id, resource_type: "knowledge/role", resource_id: "vault_viewer", relation: "member"
      ) { ok message }
    }"""
    variables = {"id": trigger.sqid}
    denied = result_data(execute_schema(schema, revoke, variables, user=viewer))["revoke_workflow_trigger_grant"]
    assert not denied["ok"]
    result = result_data(execute_schema(schema, revoke, variables, user=editor))["revoke_workflow_trigger_grant"]
    assert result["ok"] and "workflow principal" in result["message"]
    current = result_data(execute_schema(schema, query, variables, user=viewer))["trigger_by_pk"]
    assert not current["enabled"] and "workflow principal" in current["disabled_reason"]
    assert "knowledge/role:vault_viewer" not in current["disabled_reason"]
    assert current["grants"] == []


def test_grant_target_label_requires_target_read_access(trigger_surface, monkeypatch):
    schema, workflow, editor, viewer, _starter = trigger_surface
    target = vault_for(editor, name="Readable grant target")

    def grants(cls, trigger):
        return (TriggerGrantTarget(to_object_ref(target), "viewer", "write"),)

    monkeypatch.setattr(Vault, "record_changed_grant_targets", classmethod(grants))
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    preview_query = "query($id: String!) { trigger_by_pk(id: $id) { enable_preview { grants } } }"
    variables = {"id": trigger.sqid}
    assert result_data(execute_schema(schema, preview_query, variables, user=editor))["trigger_by_pk"] == {
        "enable_preview": {"grants": ["Viewer on Readable grant target"]},
    }
    Trigger.objects.enable(trigger, actor=editor)
    query = "query($id: String!) { trigger_by_pk(id: $id) { grants { relation_label target_kind target_label } } }"
    assert result_data(execute_schema(schema, query, variables, user=editor))["trigger_by_pk"]["grants"] == [
        {"relation_label": "Viewer", "target_kind": "vault", "target_label": "Readable grant target"},
    ]
    assert result_data(execute_schema(schema, query, variables, user=viewer))["trigger_by_pk"]["grants"] == [
        {"relation_label": "Viewer", "target_kind": "vault", "target_label": None},
    ]


def test_integration_grant_uses_record_label_in_preview_and_listing(trigger_surface, monkeypatch):
    """An integration's public record label replaces its vendor-qualified debug ID."""

    schema, workflow, editor, viewer, _starter = trigger_surface
    with system_context(reason="test.workflow integration grant target"):
        vendor = Vendor.objects.create(slug="shared-mail", display_name="Shared mail")
        integration = Integration.objects.create(vendor=vendor, owner=editor, display_name="Shared mailbox")

    def grants(cls, trigger):
        return (TriggerGrantTarget(to_object_ref(integration), "reader", "write"),)

    monkeypatch.setattr(Vault, "record_changed_grant_targets", classmethod(grants))
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    query = """query($id: String!) {
      trigger_by_pk(id: $id) {
        enable_preview { grants }
        grants { relation relation_label target_label }
      }
    }"""
    variables = {"id": trigger.sqid}
    before = result_data(execute_schema(schema, query, variables, user=editor))["trigger_by_pk"]
    assert before["enable_preview"]["grants"] == ["Reader on Shared mailbox"]
    Trigger.objects.enable(trigger, actor=editor)
    for actor, label in ((editor, "Shared mailbox"), (viewer, None)):
        listed = result_data(execute_schema(schema, query, variables, user=actor))["trigger_by_pk"]["grants"]
        assert listed == [{"relation": "reader", "relation_label": "Reader", "target_label": label}]


@pytest.mark.django_db
def test_relation_label_humanizes_an_undeclared_display_name() -> None:
    """A relation without a native label still has a readable grant caption."""

    target = TriggerGrantTarget(to_object_ref(Vault(pk=1)), "reviewer_role")
    assert target.relation_label() == "Reviewer role"


@pytest.mark.parametrize("source_path,model_label,label", [
    ("angee.workflows.triggers.RecordChanged", "knowledge.vault", "Record changed"),
    (f"{FixedVaultSource.__module__}.FixedVaultSource", "", "Vault event"),
])
def test_resolved_model_and_title_share_source_owner_without_row_queries(
    trigger_surface, settings, source_path, model_label, label,
):
    """Stored lowercase and fixed source models use the metadata's canonical identity."""
    schema, workflow, editor, viewer, _starter = trigger_surface
    settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES = {
        **settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES,
        "record_changed": source_path,
    }
    assert FixedVaultSource.choice().defaults["source_model"] == "knowledge.Vault"
    query = "{ trigger { display_name source_model condition } }"
    expected = {
        "display_name": f"{label}: vault", "source_model": "knowledge.Vault",
        "condition": {"name": {"_eq": "Ready"}},
    }
    counts = []
    for count in (1, 5):
        for _ in range(count - Trigger.system_queryset().count()):
            Trigger.objects.with_actor(editor).create(
                workflow=workflow, source="record_changed", model_label=model_label, condition=expected["condition"],
            )
        with CaptureQueriesContext(connection) as captured:
            assert result_data(execute_schema(schema, query, user=viewer)) == {"trigger": [expected] * count}
        counts.append(len(captured))
    assert counts[0] == counts[1]


def test_message_source_defaults_and_record_model_use_the_same_canonical_identity(settings):
    """New message-source forms receive the same model as a retained trigger."""
    settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES = {
        **settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES,
        "message_ingested": "angee.workflows_messaging.sources.MessageIngested",
    }
    trigger = Trigger(source="message_ingested")
    assert trigger.source_model == MessageIngested.choice().defaults["source_model"] == "messaging.Message"
    assert str(trigger) == "Message ingested: message"


def test_source_choices_follow_workflow_authority_without_widening_other_registries(trigger_surface, settings):
    """A non-admin author can configure a source; ordinary readers cannot inspect its defaults.

    The model's own policy admits without the choices admission hook: a host with none set still answers.
    """
    _schema, _workflow, editor, viewer, starter = trigger_surface
    settings.ANGEE_IMPL_CHOICES_ADMISSION = ""
    schema = addon_schema({"console": {"query": [ConsoleImplChoicesQuery]}}, "console")
    query = """query($model: String!, $field: String!) {
      impl_choices(model: $model, field: $field) { key defaults }
    }"""
    variables = {"model": "workflows.Trigger", "field": "source"}
    choices = result_data(execute_schema(schema, query, variables, user=editor))["impl_choices"]
    assert {"key": "record_changed", "defaults": {"source_model": ""}} in choices
    for reader in (viewer, starter, None):
        assert execute_schema(schema, query, variables, user=reader).errors
    assert execute_schema(schema, query, {
        "model": "integrate_vcs.VcsBridge", "field": "backendClass",
    }, user=editor).errors


def test_trigger_ledger_origin_and_filters_require_operator_visibility(trigger_surface):
    """Admission evidence is readable to editors, not ordinary workflow readers."""
    schema, workflow, editor, viewer, starter = trigger_surface
    record = vault_for(editor, name="Ready")
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    Trigger.objects.enable(trigger, actor=editor)
    TriggerEvent.objects.record_change(Vault, record)
    Trigger.objects.drain()
    event = TriggerEvent.system_queryset().get(trigger=trigger)
    assert event.admitted_at is not None, event.rejection
    run = event.started_run
    assert run.origin == "trigger" and run.trigger_event_id == event.pk and run.run_as_id == workflow.user_id
    query = """query(
      $workflow: String!, $trigger: String!, $model: String!, $record: String!, $event: String!, $run: String!
    ) {
      trigger(where: {workflow: {_eq: $workflow}}) { id enabled source }
      triggerevent(where: {trigger: {_eq: $trigger}, record_model: {_eq: $model}, record_id: {_eq: $record}}) {
        id record_model record_id changed_at evaluated_at admitted_at rejection started_run { id origin }
      }
      workflowrun(where: {trigger_event: {_eq: $event}}) { id origin trigger_event { id } }
      by_started_run: triggerevent(where: {started_run: {_eq: $run}}) { id }
    }"""
    variables = {
        "workflow": workflow.sqid, "trigger": trigger.sqid, "model": "knowledge.Vault",
        "record": record.sqid, "event": event.sqid, "run": run.sqid,
    }
    visible = result_data(execute_schema(schema, query, variables, user=editor))
    assert visible["trigger"][0]["id"] == trigger.sqid
    ledger = visible["triggerevent"]
    assert len(ledger) == 1 and ledger[0]["record_id"] == record.sqid
    assert ledger[0]["admitted_at"] and ledger[0]["evaluated_at"] and ledger[0]["rejection"] == ""
    assert ledger[0]["started_run"] == {"id": run.sqid, "origin": "TRIGGER"}
    assert visible["by_started_run"] == [{"id": event.sqid}]
    assert visible["workflowrun"] == [{"id": run.sqid, "origin": "TRIGGER", "trigger_event": {"id": event.sqid}}]
    for reader in (viewer, starter):
        restricted = result_data(execute_schema(schema, query, variables, user=reader))
        assert len(restricted["trigger"]) == 1
        assert restricted["triggerevent"] == []
        assert restricted["by_started_run"] == []
        # G1 guards filters that cross the unreadable admission ledger, even
        # when the root workflow run itself is readable.
        assert restricted["workflowrun"] == []
    unfiltered = result_data(execute_schema(
        schema, "{ workflowrun { id origin trigger_event { id } } }", user=viewer,
    ))
    assert unfiltered["workflowrun"] == [{"id": run.sqid, "origin": "TRIGGER", "trigger_event": None}]
    operator = create_user("trigger-run-operator")
    run.with_actor(editor).grant_record_access("operator", operator)
    operated = result_data(execute_schema(schema, "{ triggerevent { id started_run { id origin } } }", user=operator))
    assert operated["triggerevent"] == [{
        "id": event.sqid, "started_run": {"id": run.sqid, "origin": "TRIGGER"},
    }]
    resources = {resource.model_label: resource for resource in schema.angee_resources}
    assert "condition" in {field.name for field in resources["workflows.Trigger"].fields}
    mutations = schema._schema.mutation_type.fields
    assert not any("triggerevent" in name for name in mutations)


def test_trigger_ledger_redacts_unreadable_source_identity_and_filter_oracles(trigger_surface):
    """An editor sees admission state but cannot discover a hidden source by identity filters."""
    schema, workflow, editor, _viewer, source_owner = trigger_surface
    assert not editor.is_superuser and not source_owner.is_superuser
    record = vault_for(source_owner, name="Private source")
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    Trigger.objects.enable(trigger, actor=editor)
    TriggerEvent.objects.record_change(Vault, record)
    event = TriggerEvent.system_queryset().get(trigger=trigger)
    query = """query($model: String!, $record: String!) {
      triggerevent { id record_model record_id evaluated_at admitted_at }
      by_model: triggerevent(where: {record_model: {_eq: $model}}) { id }
      by_record: triggerevent(where: {record_id: {_eq: $record}}) { id }
      model_count: triggerevent_aggregate(where: {record_model: {_eq: $model}}) { aggregate { count } }
      record_count: triggerevent_aggregate(where: {record_id: {_eq: $record}}) { aggregate { count } }
    }"""
    variables = {"model": record._meta.label, "record": record.sqid}
    hidden = result_data(execute_schema(schema, query, variables, user=editor))
    assert hidden == {
        "triggerevent": [{"id": event.sqid, "record_model": None, "record_id": None,
                          "evaluated_at": None, "admitted_at": None}],
        "by_model": [], "by_record": [],
        "model_count": {"aggregate": {"count": 0}}, "record_count": {"aggregate": {"count": 0}},
    }
    grant = RelationshipTuple(resource=to_object_ref(record), relation="viewer", subject=to_subject_ref(editor))
    write_relationships([grant])
    visible = result_data(execute_schema(schema, query, variables, user=editor))
    assert visible["triggerevent"][0]["record_model"] == record._meta.label
    assert visible["triggerevent"][0]["record_id"] == record.sqid
    assert visible["by_model"] == visible["by_record"] == [{"id": event.sqid}]
    assert visible["model_count"] == visible["record_count"] == {"aggregate": {"count": 1}}
    Trigger.objects.drain()
    event.refresh_from_db()
    assert event.admitted_at is not None, event.rejection
    nested = "{ workflowrun { subject_model subject_id trigger_event { id record_model record_id } } }"
    assert result_data(execute_schema(schema, nested, user=editor)) == {"workflowrun": [{"trigger_event": {
        "id": event.sqid, "record_model": record._meta.label, "record_id": record.sqid,
    }, "subject_model": record._meta.label, "subject_id": record.sqid}]}
    delete_relationship(grant)
    assert result_data(execute_schema(schema, nested, user=editor)) == {"workflowrun": [{"subject_model": None,
        "subject_id": None, "trigger_event": {
        "id": event.sqid, "record_model": None, "record_id": None,
    }}]}


def test_trigger_ledger_reference_guard_batches_source_reads(trigger_surface):
    """Reading five ledger references requires the same queries as reading one."""
    schema, workflow, editor, _viewer, source_owner = trigger_surface
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    Trigger.objects.enable(trigger, actor=editor)
    query = "{ triggerevent { record_model record_id } }"
    counts = []
    for count in (1, 5):
        for index in range(TriggerEvent.system_queryset().count(), count):
            TriggerEvent.objects.record_change(Vault, vault_for(source_owner, name=f"Private source {index}"))
        result_data(execute_schema(schema, query, user=editor))
        with CaptureQueriesContext(connection) as queries:
            assert result_data(execute_schema(schema, query, user=editor)) == {
                "triggerevent": [{"record_model": None, "record_id": None}] * count,
            }
        counts.append(len(queries))
    assert counts[0] == counts[1]


def test_resource_installs_trigger_disabled(trigger_surface, tmp_path, execution):
    """A declaration cannot choose an actor or silently activate its policy."""
    _schema, workflow, editor, _viewer, _starter = trigger_surface
    source = "100_workflows.trigger.yaml"
    workflow_source = "000_workflows.workflow.yaml"
    owner = make_addon(path=tmp_path, resources={"demo": [{"path": workflow_source}, {"path": source}]})
    (tmp_path / "resources").mkdir()
    (tmp_path / "resources" / workflow_source).write_text(yaml.safe_dump({"rows": [{"xref": "graph", "fields": {
        "key": "installed-trigger-workflow", "name": workflow.name, "draft": document("entry"),
    }}]}))
    fields = {
        "workflow": f"{owner.name}.graph", "source": "record_changed", "model_label": "knowledge.vault",
        "condition": {}, "enabled": True,
    }
    (tmp_path / "resources" / source).write_text(yaml.safe_dump({"rows": [{"xref": "trigger", "fields": fields}]}))
    result = Resource.objects.load_addons((owner,), tiers=[Resource.Tier.DEMO], allow_non_dev=True)
    assert result.created == 2
    trigger = Trigger.system_queryset().get()
    assert not trigger.enabled and trigger.disabled_reason == ""
    Trigger.objects.enable(trigger, actor=execution[0])
    unchanged = Resource.objects.load_addons((owner,), tiers=[Resource.Tier.DEMO], allow_non_dev=True)
    assert unchanged.skipped == 2
    assert Trigger.system_queryset().get(pk=trigger.pk).enabled
    fields["condition"] = {"name": {"_eq": "Ready"}}
    (tmp_path / "resources" / source).write_text(yaml.safe_dump({"rows": [{"xref": "trigger", "fields": fields}]}))
    replaced = Resource.objects.load_addons((owner,), tiers=[Resource.Tier.DEMO], allow_non_dev=True)
    assert replaced.updated == 1
    trigger = Trigger.system_queryset().get(pk=trigger.pk)
    assert not trigger.enabled


def test_a_trigger_compares_its_rule_with_the_model_label_as_it_is_stored(trigger_surface) -> None:
    """A caller may ask before cleaning: Django's lowercase label spelling is the same rule."""
    _schema, workflow, editor, _viewer, _starter = trigger_surface
    trigger = Trigger.objects.with_actor(editor).create(
        workflow=workflow, source="record_changed", model_label="knowledge.vault",
    )
    stored = Trigger.system_queryset().get(pk=trigger.pk)
    assert stored.model_label == "knowledge.Vault"

    trigger.model_label = "knowledge.vault"
    assert not trigger.changes_rule_of(stored)
    trigger.condition = {"name": {"_eq": "Ready"}}
    assert trigger.changes_rule_of(stored)


class InstalledTriggers:
    """An addon shipping a subjectless workflow, then a record source and a schedule in one trigger entry."""

    WORKFLOW = "install/000_workflows.workflow.yaml"
    TRIGGERS = "install/100_workflows.trigger.yaml"

    def __init__(self, path: Path) -> None:
        (path / "resources" / "install").mkdir(parents=True)
        self.path = path
        self.owner = make_addon(path=path, resources={"install": self.entries(())})
        (path / "resources" / self.WORKFLOW).write_text(yaml.safe_dump({"rows": [{"xref": "graph", "fields": {
            "key": "installed-triggers", "name": "Installed triggers", "draft": document("entry"),
        }}]}))

    def entries(self, create_only: tuple[str, ...]) -> list[dict[str, Any]]:
        triggers: dict[str, Any] = {"path": self.TRIGGERS, "depends_on": self.WORKFLOW}
        if create_only:
            triggers["create_only"] = list(create_only)
        return [{"path": self.WORKFLOW}, triggers]

    def load(self, *, create_only: tuple[str, ...] = (), condition: dict[str, Any] | None = None) -> Any:
        """Declare both trigger rows, the record source with ``condition``, and load the install tier."""

        write_addon_package(self.owner, resources={"install": self.entries(create_only)})
        workflow = f"{self.owner.name}.graph"
        (self.path / "resources" / self.TRIGGERS).write_text(yaml.safe_dump({"rows": [
            {"xref": "record", "fields": {
                "workflow": workflow, "source": "record_changed", "model_label": "knowledge.vault",
                "condition": condition or {},
            }},
            {"xref": "schedule", "fields": {
                "workflow": workflow, "source": "schedule", "recurrence": "FREQ=HOURLY",
                "recurrence_start": "2026-01-01 00:30:00",
            }},
        ]}))
        return Resource.objects.load_addons((self.owner,), tiers=[Resource.Tier.INSTALL])

    def triggers(self) -> tuple[Any, Any]:
        """The record source and the schedule."""

        return Trigger.system_queryset().get(source="record_changed"), Trigger.system_queryset().get(source="schedule")


def activation(trigger: Any, actor: Any) -> dict[str, Any]:
    """What an operator's enablement holds: the flag and reason, its grant, its schedule cursor, its pending work."""

    stored = Trigger.system_queryset().get(pk=trigger.pk)
    pending = TriggerEvent.system_queryset().filter(trigger=stored).pending()
    return {
        "enabled": stored.enabled, "disabled_reason": stored.disabled_reason, "enabled_at": stored.enabled_at,
        "next_occurrence_at": stored.next_occurrence_at,
        "grants": [
            (row.resource_type, row.resource_id, row.relation) for row in stored.granted_relationships(actor=actor)
        ],
        "pending": list(pending.values_list("pk", flat=True)),
    }


def test_a_reapplied_trigger_row_without_a_rule_change_keeps_its_activation(
    execution, trigger_resource_schema, tmp_path: Path,
) -> None:
    """An entry newly gaining create_only on a column each row states re-applies both: each stays enabled."""

    admin, _sent = execution
    release = InstalledTriggers(tmp_path)
    assert release.load().created == 3
    record, schedule = release.triggers()
    for trigger in (record, schedule):
        Trigger.objects.enable(trigger, actor=admin)
    cursor = Trigger.system_queryset().get(pk=schedule.pk).next_occurrence_at
    assert cursor is not None
    missed = cursor - timedelta(hours=2)
    Trigger.system_queryset().filter(pk=schedule.pk).update(next_occurrence_at=missed, enabled_at=missed)
    assert Trigger.objects.record_occurrences() == 2
    capture(vault_for(admin, name="Ready"))
    before = {trigger.pk: activation(trigger, admin) for trigger in (record, schedule)}
    assert [(state["enabled"], bool(state["pending"])) for state in before.values()] == [(True, True), (True, True)]
    assert before[record.pk]["grants"] and before[schedule.pk]["next_occurrence_at"]

    assert release.load(create_only=("condition", "recurrence")).updated == 2

    assert {trigger.pk: activation(trigger, admin) for trigger in (record, schedule)} == before


def test_a_reapplied_rule_change_disables_with_its_reason_and_a_later_unchanged_row_keeps_it(
    execution, trigger_resource_schema, tmp_path: Path,
) -> None:
    admin, _sent = execution
    release = InstalledTriggers(tmp_path)
    release.load()
    record, _schedule = release.triggers()
    Trigger.objects.enable(record, actor=admin)
    ready = {"name": {"_eq": "Ready"}}

    assert release.load(condition=ready).updated == 1
    changed = activation(record, admin)
    assert not changed["enabled"]
    assert changed["disabled_reason"] == "Trigger configuration changed; enable it again."
    assert not changed["grants"]

    assert release.load(create_only=("condition",), condition=ready).updated == 1
    assert activation(record, admin) == changed
