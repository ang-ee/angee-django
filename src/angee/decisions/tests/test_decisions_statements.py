"""An applied answer is the answering person's statement, and it cites the decision."""

from typing import Any

import pytest
from django.apps import apps
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships
from tests.extcontrib.models import Claimed, Stated

from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.iam.testing import create_platform_admin, create_user
from angee.provenance.evidence import EvidenceReference
from angee.provenance.statements import SourceKind
from angee.workflows.decision_steps import apply_proposals

Decision = apps.get_model("decisions", "Decision")


@pytest.fixture
def people(db: None) -> tuple[Any, Any, Any]:
    """Who asks, and two reviewers who are no administrators."""
    del db
    return (
        create_platform_admin("statement-asker"),
        create_user("first-reviewer", audience="member"),
        create_user("second-reviewer", audience="member"),
    )


def _grant(record: Any, relation: str, *users: Any) -> None:
    write_relationships([RelationshipTuple(to_object_ref(record), relation, to_subject_ref(user)) for user in users])


def _answer(asker: Any, reviewer: Any, record: Any, fields: dict[str, Any]) -> Any:
    """Ask ``reviewer`` one question about ``record`` whose only alternative sets ``fields``, and answer it."""
    decision = Decision.objects.ask(DecisionRequest(
        kind="confirm", records=(record,), requester=None, assignees=(reviewer,),
        proposal=DecisionProposal(alternatives=[{
            "key": "apply", "label": "Apply", "outcome": "applied",
            "actions": {record.sqid: {"fields": {name: {"set": value} for name, value in fields.items()}}},
        }]),
    ), actor=asker)
    return decision.decide(actor=reviewer, chosen=["apply"])


def _person_rows(record: Any) -> list[Any]:
    with system_context(reason="test answer statement read"):
        rows = type(record).statements.model._base_manager.filter(subject=record, source_kind=SourceKind.PERSON)
        return list(rows.order_by("pk"))


def _cited(statement: Any) -> list[EvidenceReference]:
    return [EvidenceReference.model_validate(value) for value in statement.evidence]


def test_an_answer_that_changes_nothing_is_still_its_givers_statement_citing_the_decision(
    people: tuple[Any, Any, Any],
) -> None:
    asker, reviewer, _ = people
    with system_context(reason="test answer statement fixture"):
        record = Claimed.objects.create(name="Acme", vat="PL1234567890")
    _grant(record, "writer", reviewer)

    kept = _answer(asker, reviewer, record, {"vat": "PL1234567890"})
    assert apply_proposals(kept, actor=reviewer) == "applied"
    [stated] = _person_rows(record)
    assert (stated.aspect, stated.vat, stated.rank, stated.applied) == ("tax", "PL1234567890", "normal", True)
    assert stated.asserted_by == str(to_subject_ref(reviewer))
    assert _cited(stated) == [EvidenceReference.of(kept)]

    changed = _answer(asker, reviewer, record, {"vat": "PL0987654321"})
    apply_proposals(changed, actor=reviewer)
    [stated] = _person_rows(record)
    assert (stated.vat, _cited(stated)) == ("PL0987654321", [EvidenceReference.of(changed)])
    record.refresh_from_db()
    assert (record.name, record.vat) == ("Acme", "PL0987654321")


def test_an_edit_by_hand_cites_nothing_so_a_reader_tells_it_from_an_answer(people: tuple[Any, Any, Any]) -> None:
    asker, reviewer, _ = people
    with system_context(reason="test answer statement fixture"):
        record = Claimed.objects.create(name="Acme", vat="PL1234567890")
    _grant(record, "writer", reviewer)
    with actor_context(reviewer):
        row = Claimed.objects.get(pk=record.pk)
        row.name = "Acme Limited"
        row.save(update_fields=["name"])
    apply_proposals(_answer(asker, reviewer, record, {"vat": "PL1234567890"}), actor=reviewer)
    cited = {stated.aspect: bool(stated.evidence) for stated in _person_rows(record)}
    assert cited == {"identity": False, "tax": True}


def test_two_people_who_answer_the_same_unchanged_value_each_hold_a_row(people: tuple[Any, Any, Any]) -> None:
    asker, first, second = people
    with system_context(reason="test answer statement fixture"):
        record = Claimed.objects.create(name="Acme", vat="PL1234567890")
    _grant(record, "writer", first, second)
    answers = [_answer(asker, person, record, {"vat": "PL1234567890"}) for person in (first, second)]
    for person, answered in zip((first, second), answers, strict=True):
        apply_proposals(answered, actor=person)
    rows = _person_rows(record)
    assert [(row.asserted_by, _cited(row)) for row in rows] == [
        (str(to_subject_ref(person)), [EvidenceReference.of(answered)])
        for person, answered in zip((first, second), answers, strict=True)
    ]
    assert sum(row.applied for row in rows) == 1
    record.refresh_from_db()
    assert record.vat == "PL1234567890"


def test_an_answer_setting_one_field_of_a_group_states_the_group_and_moves_nothing_else(
    people: tuple[Any, Any, Any],
) -> None:
    asker, reviewer, _ = people
    with system_context(reason="test answer statement fixture"):
        record = Stated.objects.create(status="draft")
        source = Stated.statements.model._base_manager.create(
            subject=record, aspect="state", asserted_by="src:ledger", source_kind=SourceKind.SYSTEM_OF_RECORD,
            stated_status="open", note="remote",
        )
        Stated.statements.resolve(subject=record, aspect="state")
    _grant(record, "writer", reviewer)

    apply_proposals(_answer(asker, reviewer, record, {"note": "remote"}), actor=reviewer)
    [stated] = _person_rows(record)
    assert (stated.stated_status, stated.note, stated.applied) == ("open", "remote", True)
    source.refresh_from_db()
    assert not source.applied
    record.refresh_from_db()
    assert (record.status, record.note) == ("open", "remote")


def test_a_reader_who_cannot_read_the_decision_sees_the_statement_without_its_citation(
    people: tuple[Any, Any, Any],
) -> None:
    asker, reviewer, other = people
    with system_context(reason="test answer statement fixture"):
        record = Claimed.objects.create(name="Acme", vat="PL1234567890")
    _grant(record, "writer", reviewer)
    _grant(record, "reader", other)
    answered = _answer(asker, reviewer, record, {"vat": "PL1234567890"})
    apply_proposals(answered, actor=reviewer)

    assert not Decision.objects.with_actor(other).filter(pk=answered.pk).exists()
    [seen] = Claimed.statements.model.objects.for_reader(other).filter(subject=record)
    assert (seen.vat, seen.readable_evidence(other)) == ("PL1234567890", [])
    [own] = Claimed.statements.model.objects.for_reader(reviewer).filter(subject=record)
    assert own.readable_evidence(reviewer) == [EvidenceReference.of(answered)]
