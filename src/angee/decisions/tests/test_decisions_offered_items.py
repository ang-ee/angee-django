"""An alternative offers items, its answerer selects a subset, and each reader is shown only the items they read."""

import json

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from pydantic import ValidationError as ContractError
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships
from rebac.relationships import delete_relationships
from rebac.types import RelationshipFilter

from angee.decisions import schema as decision_schema
from angee.decisions.contracts import (
    Alternative,
    DecisionProposal,
    DecisionRecordReference,
    DecisionRequest,
    OfferedItem,
)
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.provenance.evidence import ReferenceAdmissionDenied

Decision = apps.get_model("decisions", "Decision")

PRIVATE_LABEL = "Salaries 2027"
TYPED_LABEL = "A new tag"
DOCUMENT = "query($id: String!) { decisions_by_pk(id: $id) { proposal verdict_items } }"
DECIDE = """mutation($id: ID!, $revision: Int!, $chosen: [String!]!, $items: JSON) {
  decide(id: $id, revision: $revision, chosen: $chosen, items: $items) {
    ok message decision { verdict verdict_items }
  }
}"""

OFFERING = DecisionProposal(multiple=True, alternatives=[
    {"key": "apply", "label": "Apply", "outcome": "applied", "items": [
        {"key": "a", "label": "A"}, {"key": "b", "label": "B"}, {"key": "c", "label": "C"},
    ]},
    {"key": "note", "label": "Note", "outcome": "noted"},
])


def _revoke_viewer(record, user):
    subject, reference = to_subject_ref(user), to_object_ref(record)
    delete_relationships(RelationshipFilter(
        resource_type=reference.resource_type, resource_id=reference.resource_id, relation="viewer",
        subject_type=subject.object.resource_type, subject_id=subject.object.resource_id,
    ))


def _share(user, *records):
    write_relationships([
        RelationshipTuple(to_object_ref(record), "viewer", to_subject_ref(user)) for record in records
    ])


def _schema():
    return addon_schema(decision_schema.schemas, "console")


@pytest.fixture
def offered(db):
    """A question offering three items: a record, a typed item drawn from a record, and a private record."""
    issuer, reviewer = create_user("items-issuer", audience="member"), create_user("items-reviewer", audience="member")
    subject = vault_for(issuer, name="Proposed change")
    part, source, private = (vault_for(issuer, name=name) for name in ("First part", "Thread", PRIVATE_LABEL))
    _share(reviewer, subject, part, source, private)
    proposal = DecisionProposal(alternatives=(
        Alternative(key="apply", label="Apply the selected parts", outcome="applied", items=(
            OfferedItem(key="part", record=DecisionRecordReference.of(part)),
            OfferedItem(key="new", type="new_tag", label=TYPED_LABEL, evidence=(DecisionRecordReference.of(source),)),
            OfferedItem(key="private", record=DecisionRecordReference.of(private), label=PRIVATE_LABEL),
        )),
        Alternative(key="reject", label="Reject", outcome="rejected"),
    ))
    question = Decision.objects.ask(DecisionRequest(
        kind="parts_review", records=(subject,), assignees=(reviewer,), requester=issuer, proposal=proposal,
    ), actor=issuer)
    return issuer, reviewer, part, source, private, Decision.system_queryset().get(pk=question.pk)


def test_an_offered_item_names_its_record_or_its_label_under_a_unique_key():
    with pytest.raises(ContractError, match="names its record or its label"):
        OfferedItem(key="blank", label=" ")
    with pytest.raises(ContractError, match="unique"):
        Alternative(key="apply", label="Apply", outcome="applied", items=[
            {"key": "a", "label": "A"}, {"key": "a", "label": "B"},
        ])
    assert OfferedItem(key="typed", type="new_tag", label="Typed").records() == ()


def test_an_alternative_without_items_stores_and_compares_as_before():
    """A proposal asked before items existed stores no ``items`` key, so its asker keeps asking the same question."""
    stored = {"multiple": False, "alternatives": [{"key": "keep", "label": "Keep", "actions": {}, "outcome": "done"}]}
    assert DecisionProposal.model_validate(stored).model_dump(mode="json") == stored


def test_choose_returns_each_chosen_alternative_with_only_its_selected_items_in_authored_order():
    (applied,) = OFFERING.choose(["apply"], items={"apply": ["c", "a"]})
    assert [item.key for item in applied.items] == ["a", "c"]
    applied, noted = OFFERING.choose(["apply", "note"], items={"apply": ()})
    assert applied.items == () and noted.items == ()
    assert OFFERING.alternatives[0].items == OFFERING.choose(["apply"], items={"apply": ["a", "b", "c"]})[0].items


@pytest.mark.parametrize(("chosen", "items"), [
    (["apply"], None),
    (["note"], {"apply": ["a"]}),
    (["note"], {"note": []}),
    (["apply"], {"apply": ["a", "a"]}),
    (["apply"], {"apply": ["unknown"]}),
    (["apply"], {"apply": "a"}),
])
def test_choose_refuses_any_selection_but_one_of_each_chosen_alternatives_offered_items(chosen, items):
    with pytest.raises(ValueError):
        OFFERING.choose(chosen, items=items)


def test_asking_offers_only_records_every_participant_reads(db):
    issuer, reviewer = create_user("offer-issuer", audience="member"), create_user("offer-reviewer", audience="member")
    subject, unshared = vault_for(issuer, name="Shared"), vault_for(issuer, name="Not shared")
    _share(reviewer, subject)
    for item in (
        OfferedItem(key="record", record=DecisionRecordReference.of(unshared)),
        OfferedItem(key="typed", label="Drawn from it", evidence=(DecisionRecordReference.of(unshared),)),
    ):
        with pytest.raises(ReferenceAdmissionDenied):
            Decision.objects.ask(DecisionRequest(
                kind="parts_review", records=(subject,), assignees=(reviewer,), proposal=DecisionProposal(
                    alternatives=[Alternative(key="apply", label="Apply", outcome="applied", items=(item,))],
                ),
            ), actor=issuer)
    assert not Decision.system_queryset().exists()


def test_the_answer_keeps_the_selected_keys_and_its_reader_reads_them_as_references(offered):
    _issuer, reviewer, part, _source, private, question = offered
    answered = question.decide(
        actor=reviewer, revision=question.revision, chosen=["apply"], items={"apply": ["private", "part"]},
    )
    assert answered.verdict == ["apply"] and answered.verdict_items == {"apply": ["part", "private"]}
    proposal = DecisionProposal.model_validate(answered.proposal)
    (applied,) = proposal.choose(answered.verdict, items=answered.verdict_items)
    assert [item.record for item in applied.items] == [
        DecisionRecordReference.of(part), DecisionRecordReference.of(private),
    ]


def test_an_empty_selection_is_an_answer(offered):
    _issuer, reviewer, *_rest, question = offered
    assert question.decide(actor=reviewer, chosen=["apply"], items={"apply": []}).verdict_items == {"apply": []}


def test_an_alternative_without_items_keeps_no_selection(offered):
    _issuer, reviewer, *_rest, question = offered
    answered = question.decide(actor=reviewer, chosen=["reject"])
    assert answered.verdict == ["reject"] and answered.verdict_items is None


@pytest.mark.parametrize(("revoked", "refused", "kept"), [
    ("private", ["part", "private"], ["part", "new"]),
    ("source", ["new"], ["part", "private"]),
])
def test_an_item_the_answerer_no_longer_reads_cannot_be_selected(offered, revoked, refused, kept):
    """Its own record or an evidence record unread: refused and nothing written, while the rest stays selectable."""
    _issuer, reviewer, part, source, private, question = offered
    _revoke_viewer({"private": private, "source": source}[revoked], reviewer)
    with pytest.raises(ReferenceAdmissionDenied):
        question.decide(actor=reviewer, chosen=["apply"], items={"apply": refused})
    question.refresh_from_db()
    assert question.is_open and question.verdict_items is None
    assert question.decide(actor=reviewer, chosen=["apply"], items={"apply": kept}).verdict_items == {"apply": kept}


@pytest.mark.parametrize(("chosen", "items"), [
    ("apply", None),
    ("apply", {"apply": "part"}),
    ("apply", {"apply": ["unknown"]}),
    ("reject", {"reject": []}),
])
def test_a_malformed_selection_is_refused_under_chosen(offered, chosen, items):
    _issuer, reviewer, *_rest, question = offered
    with pytest.raises(ValidationError) as refused:
        question.decide(actor=reviewer, chosen=[chosen], items=items)
    assert refused.value.message_dict.keys() == {"chosen"}
    question.refresh_from_db()
    assert question.is_open


@pytest.mark.parametrize("withdrawn", [False, True])
def test_open_and_withdrawn_questions_keep_no_selection(offered, withdrawn):
    issuer, *_rest, question = offered
    if withdrawn:
        with system_context(reason="tests.decisions.withdraw"):
            question = question.withdraw(actor=issuer)
    with pytest.raises(IntegrityError), transaction.atomic():
        Decision.system_queryset().filter(pk=question.pk).owner_update(verdict_items={"apply": []})


def shown(question, user):
    return result_data(execute_schema(_schema(), DOCUMENT, {"id": question.sqid}, user=user))["decisions_by_pk"]


def test_a_reader_is_shown_an_item_they_may_not_read_as_its_key_alone(offered):
    issuer, reviewer, _part, source, private, question = offered
    assert shown(question, reviewer)["proposal"] == question.proposal, "every item is readable: shown as stored"

    _revoke_viewer(private, reviewer)
    _revoke_viewer(source, reviewer)
    proposal = shown(question, reviewer)["proposal"]
    stored = question.proposal["alternatives"]
    assert proposal["alternatives"] == [
        {**stored[0], "items": [stored[0]["items"][0], {"key": "new"}, {"key": "private"}]}, stored[1],
    ]
    text = json.dumps(proposal)
    assert PRIVATE_LABEL not in text and TYPED_LABEL not in text and "new_tag" not in text
    assert private.sqid not in text and source.sqid not in text
    assert shown(question, issuer)["proposal"] == question.proposal, "the issuer still reads every record"


def test_an_item_naming_a_dropped_model_is_shown_to_no_one_as_more_than_its_key(offered):
    issuer, reviewer, *_rest, question = offered
    stored = DecisionProposal.model_validate(question.proposal)
    gone = OfferedItem(key="gone", record=DecisionRecordReference(model="gone.Record", id="gon_1", label="Dropped"))
    applied = stored.alternatives[0]
    with system_context(reason="test.items.dropped"):
        Decision.system_queryset().filter(pk=question.pk).owner_update(proposal=stored.model_copy(update={
            "alternatives": (applied.model_copy(update={"items": (*applied.items, gone)}), *stored.alternatives[1:]),
        }).model_dump(mode="json"))
    question = Decision.system_queryset().get(pk=question.pk)
    for reader in (issuer, reviewer):
        assert question.proposal_for(reader)["alternatives"][0]["items"][-1] == {"key": "gone"}


def test_the_decide_mutation_records_the_selection_and_refuses_an_unreadable_item(offered):
    _issuer, reviewer, _part, _source, private, question = offered
    _revoke_viewer(private, reviewer)
    variables = {"id": question.sqid, "revision": question.revision, "chosen": ["apply"]}
    refused = execute_schema(_schema(), DECIDE, {**variables, "items": {"apply": ["private"]}}, user=reviewer)
    assert refused.errors and not (refused.data or {}).get("decide")
    question.refresh_from_db()
    assert question.is_open and question.verdict_items is None
    answered = result_data(execute_schema(_schema(), DECIDE, {**variables, "items": {"apply": ["new"]}}, user=reviewer))
    assert answered["decide"] == {"ok": True, "message": "Decision recorded.", "decision": {
        "verdict": ["apply"], "verdict_items": {"apply": ["new"]},
    }}
    assert shown(question, reviewer)["verdict_items"] == {"apply": ["new"]}


def test_a_list_reads_every_rows_proposal_in_one_batch(offered):
    """The same statements for 1, 3 and 11 rows: one ``readable_evidence`` batch for the whole list."""
    issuer, reviewer, _part, source, *_rest, question = offered
    subject = question.records.with_actor(issuer).get().record
    for _ in range(10):
        Decision.objects.ask(DecisionRequest(
            kind="parts_review", records=(subject,), assignees=(reviewer,), requester=issuer,
            proposal=DecisionProposal.model_validate(question.proposal),
        ), actor=issuer)
    _revoke_viewer(source, reviewer)
    document = "query($limit: Int!) { decisions(limit: $limit) { id proposal } }"

    def statements(limit: int) -> int:
        with CaptureQueriesContext(connection) as captured:
            data = result_data(execute_schema(_schema(), document, {"limit": limit}, user=reviewer))
        assert len(data["decisions"]) == limit
        assert all(row["proposal"]["alternatives"][0]["items"][1] == {"key": "new"} for row in data["decisions"])
        return len(captured)

    assert statements(1) == statements(3) == statements(11), "a listed row adds no statement"
