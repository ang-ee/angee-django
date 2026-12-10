"""The same real grants and records in every reference-admission host."""

from types import SimpleNamespace

import pytest
from django.apps import apps
from rebac import (
    RelationshipTuple,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)

from angee.iam.testing import create_platform_admin, create_user
from angee.provenance.context import changeset
from tests.referencepermissions.models import Reference

Selection = apps.get_model("referencepermissions", "Selection")


def grant(record, relation, *actors):
    write_relationships([RelationshipTuple(to_object_ref(record), relation, to_subject_ref(actor)) for actor in actors])


def revoke(record, relation, actor):
    delete_relationship(RelationshipTuple(to_object_ref(record), relation, to_subject_ref(actor)))


@pytest.fixture
def references(db):
    with changeset(fresh=True, change_reason="reference permission fixture"):
        admin = create_platform_admin("reference-admin")
        service = create_user("reference-service", kind="service")
        human = create_user("reference-human")
        outsider = create_user("reference-outsider")
        with system_context(reason="tests.reference_permissions.fixtures"):
            source = Reference.objects.create(name="Reference")
            child = Reference.objects.create(name="Private child", parent=source)
            other = Reference.objects.create(name="Unrelated reference")
            selection = Selection.objects.create(name="Choose", automation=service, reviewer=human, candidate=source)
        grant(source, "referencer", service, outsider)
        grant(source, "reader", human)
        grant(selection, "writer", service, human)
        grant(selection, "reader", outsider)
        yield SimpleNamespace(
            admin=admin, service=service, human=human, outsider=outsider,
            source=source, child=child, other=other, selection=selection,
        )
