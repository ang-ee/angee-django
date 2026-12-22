"""How a kind reads, and an alternative's records to create with the values its answerer edits."""

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.test import override_settings
from pydantic import ValidationError as ContractError
from rebac import RelationshipTuple, actor_context, to_object_ref, to_subject_ref, write_relationships

from angee.decisions.checks import check_kinds
from angee.decisions.contracts import Alternative, DecisionProposal, DecisionRequest
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows.decision_steps import DecisionConfig, apply_proposals

Decision = apps.get_model("decisions", "Decision")

CREATES = {"vault": {"model": "knowledge.vault", "fields": {
    "name": {"choose": {"initial": "Proposed vault"}},
    "description": {"set": "From a question"},
}}}


@pytest.fixture
def people(db):
    requester, reviewer = (create_user(name, audience="member") for name in ("requester", "reviewer"))
    subject = vault_for(requester, name="Document notes")
    write_relationships([RelationshipTuple(to_object_ref(subject), "editor", to_subject_ref(reviewer))])
    return requester, reviewer, subject


def ask(people, alternatives, kind="note_review"):
    requester, reviewer, subject = people
    return Decision.objects.ask(DecisionRequest(
        kind=kind, records=(subject,), assignees=(reviewer,), requester=requester,
        proposal=DecisionProposal(alternatives=alternatives),
    ), actor=requester)


def creating(**changes):
    return {"key": "create", "label": "Create", "outcome": "created", "creates": CREATES, **changes}


REJECT = {"key": "reject", "label": "Reject", "outcome": "rejected"}


@override_settings(ANGEE_DECISIONS_KINDS={"note_review": {"label": "Review the note", "description": "Is it done?"}})
def test_a_declared_kind_reads_as_its_label_and_description(people):
    declared = ask(people, [REJECT])
    undeclared = ask(people, [REJECT], kind="other_kind-check")
    assert (declared.kind_label, declared.kind_description) == ("Review the note", "Is it done?")
    assert str(declared) == "Review the note"
    assert (undeclared.kind_label, undeclared.kind_description) == ("Other kind check", "")


@pytest.mark.parametrize(("kinds", "refused"), [
    ({"note_review": {"label": "Review", "description": "Why"}}, False),
    ({"note_review": {"label": "Review"}}, False),
    ({"note_review": {"description": "No label"}}, True),
    ({"note_review": {"label": "  "}}, True),
    ({"note_review": {"label": "Review", "colour": "red"}}, True),
    ({"note_review": "Review"}, True),
    (["note_review"], True),
])
def test_the_kinds_setting_is_checked_at_start_up(kinds, refused):
    with override_settings(ANGEE_DECISIONS_KINDS=kinds):
        assert [error.id for error in check_kinds()] == (["decisions.E005"] if refused else [])


def test_an_answer_edits_the_record_it_would_create_and_decisions_creates_nothing(people):
    requester, reviewer, _subject = people
    vaults = apps.get_model("knowledge", "Vault")._base_manager.count()
    question = ask(people, [creating(), REJECT])
    answered = question.decide(actor=reviewer, chosen=["create"], values={"vault": {"name": "Edited vault"}})
    assert answered.verdict_values == {"vault": {"name": "Edited vault"}}
    assert apps.get_model("knowledge", "Vault")._base_manager.count() == vaults
    (chosen,) = DecisionProposal.model_validate(answered.proposal).choose(answered.verdict,
                                                                           values=answered.verdict_values)
    actions = chosen.creates["vault"]
    with actor_context(requester):
        written = actions.resolve(actions.new_record(), context={"actor": requester},
                                  values=answered.verdict_values["vault"])
    assert written == {"name": "Edited vault", "description": "From a question"}


def test_an_answer_that_leaves_out_an_initial_value_takes_it(people):
    _requester, reviewer, _subject = people
    answered = ask(people, [creating(), REJECT]).decide(actor=reviewer, chosen=["create"])
    assert answered.verdict_values == {"vault": {"name": "Proposed vault"}}


def test_a_chosen_record_to_create_needs_its_chosen_values(people):
    _requester, reviewer, _subject = people
    bare = ask(people, [creating(creates={"vault": {"model": "knowledge.vault", "fields": {"name": {"choose": {}}}}}),
                        REJECT])
    with pytest.raises(ValidationError, match="Supply a value"):
        bare.decide(actor=reviewer, chosen=["create"])
    question = ask(people, [creating(), REJECT])
    with pytest.raises(ValidationError, match="Supply values only"):
        question.decide(actor=reviewer, chosen=["reject"], values={"vault": {"name": "Edited vault"}})
    with pytest.raises(ValidationError, match="name"):
        question.decide(actor=reviewer, chosen=["create"], values={"vault": {"name": "x" * 500}})
    question.refresh_from_db()
    assert question.is_open


def test_the_initial_value_starts_the_answer_and_is_decoded_when_asked(people):
    actions = Alternative.model_validate(creating()).creates["vault"]
    assert actions.resolve(actions.new_record(), context={}) == {
        "name": "Proposed vault", "description": "From a question",
    }
    with pytest.raises(ContractError, match="name"):
        ask(people, [creating(creates={"vault": {"model": "knowledge.vault", "fields": {
            "name": {"choose": {"initial": "x" * 500}}}}})])


@pytest.mark.parametrize(("creates", "message"), [
    ({"vault": {"fields": {"name": {"choose": {}}}}}, "Field required"),
    ({"vault": {"model": "knowledge.nope", "fields": {}}}, "Unknown action model"),
    ({"vault": {"model": "knowledge.vault", "record": {"call": "archive"}}}, "should be None"),
    ({"vault": {"model": "knowledge.vault", "fields": {"is_trashed": {"set": True}}}}, "does not expose writes"),
    ({"vault": {"model": "knowledge.vault", "fields": {"owner": {"choose": {}}}}}, "owner"),
])
def test_a_record_to_create_is_refused_when_its_create_cannot_write_it(people, creates, message):
    with pytest.raises(ContractError, match=message):
        ask(people, [creating(creates=creates)])


def test_a_record_to_create_is_keyed_apart_from_the_concerned_records(people):
    _requester, _reviewer, subject = people
    with pytest.raises(ContractError, match="keyed apart"):
        ask(people, [creating(creates={subject.sqid: CREATES["vault"]})])


def test_an_alternative_that_creates_nothing_stores_no_creates_key(people):
    question = ask(people, [REJECT])
    assert "creates" not in question.proposal["alternatives"][0]


def test_workflows_generic_application_refuses_records_to_create(people):
    requester, reviewer, _subject = people
    question = ask(people, [creating(), REJECT])
    answered = question.decide(actor=reviewer, chosen=["create"], values={"vault": {"name": "Edited vault"}})
    with pytest.raises(ValidationError, match="asker creates"):
        apply_proposals(answered, actor=requester)


def test_a_configured_question_refuses_records_to_create_when_its_definition_loads():
    with pytest.raises(ContractError, match="creates none"):
        DecisionConfig.model_validate({"kind": "note_review", "proposal": {"alternatives": [creating()]}})
