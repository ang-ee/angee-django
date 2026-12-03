"""Wire a real record-change workflow to an actor-owned record."""

import pytest
from django.apps import apps
from rebac import actor_context, to_object_ref

from angee.base.testing.packages import make_addon
from angee.graphql.schema import GraphQLSchemas
from angee.knowledge import schema as knowledge_schema
from angee.knowledge.testing import vault_for
from angee.workflows import triggers
from angee.workflows.testing.drivers import load_workflow
from angee.workflows.testing.steps import document


@pytest.fixture
def trigger_resource_schema(monkeypatch):
    """Bare tests install just their real, composed resource owner, restoring it afterward."""
    owner = GraphQLSchemas([make_addon(schemas=knowledge_schema.schemas)])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: owner))
    yield owner


@pytest.fixture
def trigger_setup(execution, trigger_resource_schema):
    """Use one public workflow and a real actor-owned record for admission."""
    Trigger = apps.get_model('workflows', 'Trigger')
    actor, _ = execution
    workflow = load_workflow(document("entry"), key="record-trigger", actor=actor, subject_model="knowledge.vault")
    record = vault_for(actor, name="Ready")
    with actor_context(actor):
        trigger = Trigger.objects.create(
            workflow=workflow, source="record_changed", model_label="knowledge.vault",
            condition={"name": {"_eq": "Ready"}},
        )
    return actor, workflow, record, trigger


def capture(record):
    """Bulk and signal writers share the same durable owner."""
    triggers.RecordChanged.dispatch(type(record), record)


def restrict_source_grant_to_record(monkeypatch, record):
    """Let the record owner, but not an unrelated workflow editor, delegate it."""
    def targets(cls, trigger):
        return (triggers.TriggerGrantTarget(
            triggers.ObjectRef("knowledge/role", "vault_viewer"), "member", "write", to_object_ref(record),
        ),)

    Vault = apps.get_model("knowledge", "Vault")
    monkeypatch.setattr(Vault, "record_changed_grant_targets", classmethod(targets))
