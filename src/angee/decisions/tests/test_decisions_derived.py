"""Deleting a concern keeps the independent decision and retained identity."""


import pytest
from django.apps import apps
from rebac import (
    RelationshipTuple,
    actor_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from tests.extcontrib.models import Record

from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.iam.testing import create_platform_admin, create_user

Decision = apps.get_model("decisions", "Decision")
DecisionRecord = apps.get_model("decisions", "DecisionRecord")
Task = apps.get_model("projects", "Task")


@pytest.fixture
def concerned_question(db):
    admin = create_platform_admin("concern-admin")
    writer, reader, outsider = (
        create_user(name, audience="member") for name in ("concern-writer", "concern-reader", "concern-outsider")
    )
    with actor_context(admin):
        record = Record.objects.create(name="Concern")
        unrelated = Record.objects.create(name="Unrelated")
    write_relationships([
        RelationshipTuple(to_object_ref(record), "writer", to_subject_ref(writer)),
        RelationshipTuple(to_object_ref(record), "reader", to_subject_ref(reader)),
        RelationshipTuple(to_object_ref(unrelated), "writer", to_subject_ref(outsider)),
    ])
    question = Decision.objects.ask(DecisionRequest(
        kind="confirm_record", records=(record,),
        proposal=DecisionProposal(alternatives=[{"key": "confirm", "label": "Confirm", "outcome": "confirmed"}]),
    ), actor=admin)
    return admin, writer, reader, outsider, record, question


@pytest.mark.parametrize("queryset_delete", [False, True])
def test_source_deletion_keeps_the_decision_and_its_retained_record(concerned_question, queryset_delete):
    admin, writer, _reader, _outsider, record, question = concerned_question
    link = DecisionRecord.objects.with_actor(admin).get(extcontrib_record=record)
    assert record.decision_records.with_actor(admin).get() == link
    record_pk = record.pk
    with actor_context(admin):
        if queryset_delete:
            Record.objects.filter(pk=record_pk).delete()
        else:
            record.with_actor(admin).delete()
    assert not Record.system_queryset().filter(pk=record_pk).exists()
    retained = DecisionRecord.system_queryset().get(pk=link.pk)
    assert (retained.decision_id, retained.content_type_id, retained.object_id) == (
        question.pk, link.content_type_id, record_pk,
    )
    assert retained.record is None
    assert Decision.system_queryset().get(pk=question.pk).is_open
    assert not Decision.objects.with_actor(writer).filter(pk=question.pk).exists()
