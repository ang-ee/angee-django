"""An owning addon derives decision access through retained concern links."""


import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from rebac import (
    RelationshipTuple,
    actor_context,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from tests.extcontrib.models import Record

from angee.decisions import schema as decision_schema
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_platform_admin, create_user
from angee.knowledge.testing import vault_for
from angee.workflows import schema as workflow_schema

Decision = apps.get_model("decisions", "Decision")
DecisionRecord = apps.get_model("decisions", "DecisionRecord")
Task = apps.get_model("projects", "Task")


@pytest.fixture
def concerned_question(db):
    admin = create_platform_admin("concern-admin")
    writer, reader, outsider = (create_user(name) for name in ("concern-writer", "concern-reader", "concern-outsider"))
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


@pytest.fixture
def schema():
    return GraphQLSchemas([
        SchemaAddon(decision_schema.schemas), SchemaAddon(workflow_schema.schemas),
    ]).build("console")


@pytest.mark.parametrize("viewer,can_read,can_act", [(1, True, True), (2, True, False), (3, False, False)])
def test_read_and_can_act_follow_the_typed_concern(schema, concerned_question, viewer, can_read, can_act):
    *_, record, question = concerned_question
    actor = concerned_question[viewer]
    assert question.with_actor(actor).has_access("read") is can_read
    assert question.with_actor(actor).has_access("act") is can_act
    data = result_data(execute_schema(schema, """{
      decisions { id permissions records { record_model record_id } }
      answerable: decisions(where: {can_act: {_eq: true}, is_open: {_eq: true}}) { id }
    }""", user=actor))
    assert data == {
        "decisions": [{
            "id": question.sqid, "permissions": ["act"] if can_act else [],
            "records": [{"record_model": record._meta.label, "record_id": record.sqid}],
        }] if can_read else [],
        "answerable": [{"id": question.sqid}] if can_act else [],
    }
    assert list(Decision.objects.with_actor(actor).open_for(record)) == ([question] if can_read else [])
    if not can_act:
        with pytest.raises(PermissionDenied):
            question.decide(actor=actor, chosen=["confirm"])
    else:
        result_data(execute_schema(schema, """mutation($id: ID!, $revision: Int!) {
          decide(id: $id, revision: $revision, chosen: ["confirm"]) { __typename }
        }""", {"id": question.sqid, "revision": question.revision}, user=actor))
        question.refresh_from_db()
        assert question.verdict == ["confirm"] and question.answered_by_id == actor.pk


def test_an_owner_eligible_writer_is_a_decider_and_a_reader_of_the_record_is_not(concerned_question):
    admin, writer, reader, outsider, _record, question = concerned_question
    assert Decision.system_queryset().filter(pk=question.pk).deciders() == {question.pk: [admin, writer]}
    put = [person for person in (admin, writer, reader, outsider) if Decision.objects.put_to(person).exists()]
    assert put == [admin, writer]


def test_addressed_decision_rechecks_owner_eligibility_without_rewriting_the_roster(concerned_question):
    admin, former, remaining, outside, record, legacy = concerned_question
    former_grant = RelationshipTuple(to_object_ref(record), "writer", to_subject_ref(former))
    write_relationships([
        RelationshipTuple(to_object_ref(record), "writer", to_subject_ref(person))
        for person in (remaining, outside)
    ])
    question = Decision.objects.ask(DecisionRequest(
        kind=legacy.kind, records=(record,), assigned_only=True, assignees=(former, remaining),
        proposal=DecisionProposal.model_validate(legacy.proposal),
    ), actor=admin)
    write_relationships([
        RelationshipTuple(to_object_ref(question), "managed_user", to_subject_ref(person))
        for person in (former, remaining)
    ])
    rows = Decision.system_queryset().filter(pk=question.pk)
    assert rows.deciders() == {question.pk: [former, remaining]}
    assert not question.with_actor(outside).has_access("act")

    delete_relationship(former_grant)
    assert question.with_actor(former).has_access("read")
    assert not question.with_actor(former).has_access("act")
    assert rows.deciders() == {question.pk: [remaining]}
    assert not Decision.objects.put_to(former).filter(pk=question.pk).exists()
    with pytest.raises(PermissionDenied):
        question.decide(actor=former, chosen=["confirm"])
    # An active former assignee no longer reads the evidence, and cannot block
    # the remaining eligible person's answer. The original roster is retained.
    answered = question.decide(
        actor=remaining, chosen=["confirm"], evidence=[{"model": record._meta.label, "id": record.sqid}],
    )
    assert answered.answered_by_id == remaining.pk
    assert answered.answer_evidence[0]["id"] == record.sqid
    with system_context(reason="verify retained addressed assignment"):
        assert set(answered.assignees.all()) == {former, remaining}


def test_a_holder_of_act_who_may_not_read_the_question_is_no_decider(db):
    actor = create_user("act-without-read-decider")
    Need = apps.get_model("intake", "Need")
    with actor_context(actor):
        task = Task.objects.create(title="Access request")
        need = Need.objects.capture(target=task, body="Please review access")
    question = Decision.system_queryset().get(pk=need.access_decision_id)
    with system_context(reason="test.decisions.deciders_without_read"):
        question.assignees.clear()
    assert question.with_actor(actor).has_access("act") and not question.with_actor(actor).has_access("read")
    assert actor not in Decision.system_queryset().filter(pk=question.pk).deciders()[question.pk]
    assert not Decision.objects.put_to(actor).filter(pk=question.pk).exists()


def test_an_administrator_who_may_not_answer_an_owner_managed_question_is_not_put_it(db):
    requester, reviewer = create_user("managed-requester"), create_user("managed-reviewer")
    admin = create_platform_admin("managed-admin")
    subject = vault_for(requester, name="Managed order")
    write_relationships([RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(reviewer))])
    managed, free = (
        Decision.objects.ask(DecisionRequest(
            kind="managed_review", records=(subject,), assignees=(reviewer,), requester=requester,
            proposal=DecisionProposal(alternatives=[{"key": "confirm", "label": "Confirm", "outcome": "confirmed"}]),
        ), actor=requester)
        for _ in range(2)
    )
    write_relationships([RelationshipTuple(to_object_ref(managed), "managed_user", to_subject_ref(admin))])
    assert managed.with_actor(admin).has_access("read") and not managed.with_actor(admin).has_access("act")
    rows = Decision.system_queryset().filter(pk__in=(managed.pk, free.pk))
    assert rows.administrators() == {managed.pk: [], free.pk: [admin]}
    assert list(Decision.objects.for_administrator(admin).filter(pk__in=(managed.pk, free.pk)).values_list(
        "pk", flat=True,
    )) == [free.pk]


def test_decide_does_not_return_an_answer_to_an_actor_without_decision_read(schema, db):
    actor = create_user("share-without-question-read")
    Need = apps.get_model("intake", "Need")
    with actor_context(actor):
        task = Task.objects.create(title="Access request")
        need = Need.objects.capture(target=task, body="Please review access")
    question = Decision.system_queryset().get(pk=need.access_decision_id)
    with system_context(reason="test.decisions.act_without_read"):
        question.assignees.clear()
    assert question.with_actor(actor).has_access("act")
    assert not question.with_actor(actor).has_access("read")
    rows = Decision.objects.with_actor(actor).filter(pk=question.pk).scoped()
    assert not rows.exists()
    assert list(rows.waiting_on(actor).values_list("pk", flat=True)) == [question.pk]
    result = result_data(execute_schema(schema, """mutation($id: ID!, $revision: Int!) {
      decide(id: $id, revision: $revision, chosen: ["intake.deny"]) {
        ok message code validation_errors decision { id context proposal verdict }
      }
    }""", {"id": question.sqid, "revision": question.revision}, user=actor))["decide"]
    assert result["ok"], result
    assert result["decision"] is None
    assert Decision.system_queryset().get(pk=question.pk).verdict == ["intake.deny"]
    assert not rows.waiting_on(actor).exists()


@pytest.mark.parametrize("viewer", [1, 2])
def test_record_timeline_includes_the_unassigned_question(schema, concerned_question, viewer):
    *_, record, question = concerned_question
    data = result_data(execute_schema(schema, """query($records: [TimelineRecordInput!]!) {
      record_timeline(records: $records, include_runs: false) { open_decision_count records {
        record_id decisions { id permissions } }
      }
    }""", {"records": [{"model": record._meta.label, "id": record.sqid}]}, user=concerned_question[viewer]))
    assert data["record_timeline"] == {
        "open_decision_count": 1,
        "records": [{"record_id": record.sqid,
                     "decisions": [{"id": question.sqid, "permissions": ["act"] if viewer == 1 else []}]}],
    }


def test_concern_permissions_are_live_after_admission(schema, concerned_question):
    _admin, writer, _reader, _outsider, record, question = concerned_question
    delete_relationship(RelationshipTuple(to_object_ref(record), "writer", to_subject_ref(writer)))
    write_relationships([RelationshipTuple(to_object_ref(record), "reader", to_subject_ref(writer))])
    data = result_data(execute_schema(schema, """{
      decisions { id permissions } answerable: decisions(where: {can_act: {_eq: true}}) { id }
    }""", user=writer))
    assert data == {"decisions": [{"id": question.sqid, "permissions": []}], "answerable": []}
    with pytest.raises(PermissionDenied):
        question.decide(actor=writer, chosen=["confirm"])
    delete_relationship(RelationshipTuple(to_object_ref(record), "reader", to_subject_ref(writer)))
    assert result_data(execute_schema(schema, "{ decisions { id } }", user=writer)) == {"decisions": []}
    assert not Decision.objects.with_actor(writer).open_for(record).exists()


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
