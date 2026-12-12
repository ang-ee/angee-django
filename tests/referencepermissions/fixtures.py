"""The same real grants and records in every reference-admission host."""

from types import SimpleNamespace

import pytest
from django.apps import apps
from rebac import (
    RelationshipTuple,
    actor_context,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)

from angee.iam.testing import create_platform_admin, create_user
from angee.provenance.context import changeset
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import register_steps, start_run
from angee.workflows.testing.scheduling import FakeScheduler
from tests.referencepermissions.models import Reference, ReferenceChild

Selection = apps.get_model("referencepermissions", "Selection")
Workflow = apps.get_model("workflows", "Workflow")

POLICY = {"referencepermissions.Reference": {"permission": "reference_read"}}


class ReferenceStep(Step[None, None, None]):
    key = "test_reference_idle"

    def run(self, ctx):
        return ctx.done()


def install(r, *, draft=None, subject_model="", policy=None):
    with system_context(reason="resources.load"):
        return Workflow.objects.install_definition(
            key=r.workflow.key, name="Reference checker", subject_model=subject_model,
            draft=draft or {"nodes": {"idle": {"step": ReferenceStep.key}}},
            reference_admission=POLICY if policy is None else policy,
        )


@pytest.fixture
def reference_run(references):
    r = references
    workflow = install(r)
    run = start_run(workflow, actor=r.service)
    with actor_context(r.service), changeset(fresh=True, activity="run", origin=run):
        yield run


def grant(record, relation, *actors):
    write_relationships([RelationshipTuple(to_object_ref(record), relation, to_subject_ref(actor)) for actor in actors])


def revoke(record, relation, actor):
    delete_relationship(RelationshipTuple(to_object_ref(record), relation, to_subject_ref(actor)))


@pytest.fixture
def references(db, settings, monkeypatch):
    settings.ANGEE_WORKFLOW_SCHEDULER = "angee.workflows.testing.scheduling.FakeScheduler"
    monkeypatch.setattr(FakeScheduler, "deliveries", [])
    with changeset(fresh=True, change_reason="reference permission fixture"), register_steps(ReferenceStep):
        admin = create_platform_admin("reference-admin")
        human = create_user("reference-human")
        outsider = create_user("reference-outsider")
        with system_context(reason="tests.reference_permissions.fixtures"):
            workflow = Workflow.objects.create(key="reference-checker", name="Reference checker", owner=admin)
            service = workflow.user
            source = Reference.objects.create(name="Reference")
            concrete = ReferenceChild.objects.create(name="Concrete reference")
            child = Reference.objects.create(name="Private child", parent=source)
            other = Reference.objects.create(name="Unrelated reference")
            selection = Selection.objects.create(name="Choose", automation=service, reviewer=human, candidate=source)
        grant(source, "referencer", service, outsider)
        grant(concrete.reference_ptr, "referencer", service)
        grant(source, "reader", human)
        grant(selection, "writer", service, human)
        grant(selection, "reader", outsider)
        yield SimpleNamespace(
            admin=admin, service=service, human=human, outsider=outsider,
            source=source, child=child, concrete=concrete, other=other, selection=selection, workflow=workflow,
        )
