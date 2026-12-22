"""A question records a permissioned, optimistic verdict without applying actions."""

import re
from pathlib import Path

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from pydantic import ValidationError as ContractError
from rebac import (
    RelationshipTuple,
    actor_context,
    current_actor,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.actors import is_sudo

import angee.decisions
from angee.base.models.locks import StaleRevisionError
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.decisions.signals import decision_answered, decision_asked
from angee.iam.testing import create_platform_admin, create_user
from angee.knowledge.testing import vault_for

Decision = apps.get_model("decisions", "Decision")


@pytest.fixture
def people(db):
    requester, reviewer, other, outsider = (
        create_user(name, audience="member") for name in ("requester", "reviewer", "other", "outsider")
    )
    subject = vault_for(requester, name="Document notes")
    write_relationships(
        [RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(person)) for person in (reviewer, other)]
    )
    return requester, reviewer, other, outsider, subject


def request_for(people, **changes):
    requester, reviewer, _other, _outsider, subject = people
    return DecisionRequest(
        **{
            "kind": "note_review",
            "records": (subject,),
            "assignees": (reviewer,),
            "requester": requester,
            "proposal": DecisionProposal(
                alternatives=[
                    {"key": "complete", "label": "Complete", "outcome": "completed"},
                    {"key": "decline", "label": "Decline", "outcome": "rejected"},
                ]
            ),
            **changes,
        }
    )


@pytest.fixture
def asked():
    """Each ``decision_asked`` receipt: the question, and the authority the receiver holds."""

    received = []

    def collect(sender, decision, **kwargs):
        received.append((decision.pk, current_actor(), is_sudo()))

    decision_asked.connect(collect, weak=False)
    try:
        yield received
    finally:
        decision_asked.disconnect(collect)


def test_ask_announces_the_admitted_question_once_without_authority_from_decisions(people, asked):
    requester, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    assert asked == [(question.pk, None, False)]


def test_self_assigned_question_is_admitted_and_announced(people, asked):
    requester, *_ = people
    question = Decision.objects.ask(request_for(people, assignees=(requester,)), actor=requester)
    assert asked == [(question.pk, None, False)]
    assert question.with_actor(requester).has_access("write")


def test_an_asked_receiver_error_rolls_the_admission_back(people):
    requester, *_ = people

    def refuse(sender, decision, **kwargs):
        raise RuntimeError("receiver bug")

    decision_asked.connect(refuse, weak=False)
    try:
        with pytest.raises(RuntimeError, match="receiver bug"):
            Decision.objects.ask(request_for(people), actor=requester)
    finally:
        decision_asked.disconnect(refuse)
    assert not Decision.system_queryset().exists()


def test_a_supersede_announces_its_replacement_once_inside_the_supersede_context(people, asked):
    requester, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    asked.clear()
    with system_context(reason="test.supersede_announces"):
        replacement = Decision.objects.supersede(question, request_for(people), actor=requester, reason="Rephrased")
    assert [(pk, sudo) for pk, _actor, sudo in asked] == [(replacement.pk, True)]


def test_deciders_are_the_active_people_who_may_read_and_answer_each_question(people):
    requester, reviewer, other, outsider, subject = people
    admin = create_platform_admin("deciders-admin")
    service = get_user_model().objects.create_user(username="deciders-service", kind="service")
    write_relationships([RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(service))])
    assigned = Decision.objects.ask(request_for(people, assignees=(reviewer, service)), actor=requester)
    unassigned = Decision.objects.ask(request_for(people, assignees=()), actor=requester)
    assert assigned.with_actor(service).has_access("write")
    rows = Decision.system_queryset().filter(pk__in=(assigned.pk, unassigned.pk))
    assert rows.deciders() == {assigned.pk: [reviewer, admin], unassigned.pk: [admin]}
    with system_context(reason="test.deciders.inactive"):
        get_user_model().objects.filter(pk=reviewer.pk).update(is_active=False)
    assert rows.deciders()[assigned.pk] == [admin]


def test_deciders_and_put_to_are_one_rule_read_from_each_side(people):
    requester, reviewer, other, outsider, subject = people
    admin = create_platform_admin("put-to-admin")
    service = get_user_model().objects.create_user(username="put-to-service", kind="service")
    write_relationships([RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(service))])
    question = Decision.objects.ask(request_for(people, assignees=(reviewer, service)), actor=requester)
    everyone = (requester, reviewer, other, outsider, admin, service)

    def sides():
        put = [person for person in everyone if Decision.objects.put_to(person).filter(pk=question.pk).exists()]
        return Decision.system_queryset().filter(pk=question.pk).deciders()[question.pk], put

    assert sides() == ([reviewer, admin], [reviewer, admin])
    with system_context(reason="test.put_to.inactive"):
        get_user_model().objects.filter(pk=reviewer.pk).update(is_active=False)
    assert sides() == ([admin], [admin])
    assert not Decision.system_queryset().put_to(None).exists()


def test_administrators_and_for_administrator_are_one_rule_read_from_each_side(people):
    requester, reviewer, other, outsider, subject = people
    admin = create_platform_admin("administrators-admin")
    retired = create_platform_admin("administrators-retired")
    question = Decision.objects.ask(request_for(people, assignees=(reviewer,)), actor=requester)
    with system_context(reason="test.administrators.inactive"):
        get_user_model().objects.filter(pk=retired.pk).update(is_active=False)
    everyone = (requester, reviewer, other, outsider, admin, retired)
    put = [person for person in everyone if Decision.objects.for_administrator(person).filter(pk=question.pk).exists()]
    assert Decision.system_queryset().filter(pk=question.pk).administrators() == {question.pk: [admin]}
    assert put == [admin], "the assignee is no administrator, and an administrator is put a question assigned to others"


def test_addressed_questions_are_restricted_to_the_active_named_people(people):
    requester, reviewer, _other, _outsider, subject = people
    admin = create_platform_admin("addressed-admin")
    service = get_user_model().objects.create_user(username="addressed-service", kind="service")
    write_relationships([RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(service))])
    addressed = request_for(people, assigned_only=True, assignees=(reviewer, service))
    question = Decision.objects.ask(addressed, actor=requester)
    empty = Decision.objects.ask(request_for(people, assigned_only=True, assignees=()), actor=requester)
    rows = Decision.system_queryset().filter(pk__in=(question.pk, empty.pk))
    assert rows.deciders() == {question.pk: [reviewer], empty.pk: []}
    assert list(Decision.objects.put_to(reviewer).filter(pk__in=rows.values("pk"))) == [question]
    assert list(Decision.objects.waiting_on(reviewer).filter(pk__in=rows.values("pk"))) == [question]
    assert rows.administrators() == {question.pk: [], empty.pk: []}
    assert not Decision.objects.for_administrator(admin).filter(pk__in=rows.values("pk")).exists()
    assert empty.is_open and empty.with_actor(admin).has_access("read")
    for actor in (requester, service, admin):
        with pytest.raises(PermissionDenied):
            question.decide(actor=actor, chosen=["complete"])
    assert question.asks_the_same(addressed)
    assert not question.asks_the_same(addressed.model_copy(update={"assigned_only": False}))
    assert not question.asks_the_same(addressed.model_copy(update={"requester": reviewer}))
    with system_context(reason="test.addressed_replacement"):
        replacement = question.replacement_request(due_at=None, remind_after=None)
    assert replacement.assigned_only
    assert question.decide(actor=reviewer, chosen=["complete"]).verdict == ["complete"]


def test_the_console_path_is_the_record_route_the_decisions_fragment_declares(people):
    requester, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    manifest = (Path(angee.decisions.__file__).with_name("web") / "src" / "index.ts").read_text()
    (collection,) = re.findall(r'resourcePageRoutes\(\s*"decisions\.inbox",\s*"([^"]+)"', manifest)
    assert question.get_absolute_url() == f"{collection}/{question.public_id}" == f"/decisions/{question.sqid}"


def test_one_question_lifecycle_and_audit(people):
    requester, reviewer, _other, _outsider, subject = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    assert question.requester_id == requester.pk and question.is_open and question.verdict is None
    assert question.records.with_actor(reviewer).get().object_id == subject.pk
    answered = question.decide(actor=reviewer, chosen=["complete"], revision=question.revision)
    assert answered.verdict == ["complete"] and not answered.is_open
    assert answered.answered_by_id == reviewer.pk and answered.answered_at
    assert answered.revision == question.revision + 1
    assert Decision.system_queryset().count() == 1


def test_waiting_on_requires_act_open_and_own_or_no_assignment(people):
    requester, reviewer, other, outsider, _subject = people
    admin = create_platform_admin("waiting-admin")
    assigned = Decision.objects.ask(request_for(people, assignees=(requester, reviewer)), actor=requester)
    unassigned = Decision.objects.ask(request_for(people, assignees=()), actor=requester)
    closed = Decision.objects.ask(request_for(people), actor=requester)
    closed.decide(actor=reviewer, chosen=["complete"])
    assert assigned.with_actor(requester).has_access("read")
    assert assigned.with_actor(requester).has_access("write")
    assert assigned.with_actor(admin).has_access("write")
    for actor, expected in (
        (requester, {assigned.pk}), (reviewer, {assigned.pk}), (other, set()),
        (outsider, set()), (admin, {unassigned.pk}),
    ):
        rows = Decision.objects.with_actor(actor).waiting_on(actor)
        assert set(rows.values_list("pk", flat=True)) == expected
        assert not rows.filter(pk=closed.pk).exists()
    assert not Decision.objects.with_actor(reviewer).waiting_on(None).exists()


@pytest.mark.parametrize("assignments", [{}, {"assignees": ()}])
def test_unassigned_question_accepts_only_an_active_admin_answer(people, assignments):
    requester, reviewer, other, outsider, subject = people
    admin = create_platform_admin("unassigned-admin")
    request = DecisionRequest(
        kind="note_review", records=(subject,), requester=requester,
        proposal=request_for(people).proposal, **assignments,
    )
    assert request.assignees == ()
    question = Decision.objects.ask(request, actor=requester)
    assert not question.assignees.with_actor(admin).exists()
    for person in (requester, reviewer, other, outsider):
        with pytest.raises(PermissionDenied):
            question.decide(actor=person, chosen=["complete"])
    question.refresh_from_db()
    assert question.is_open and question.revision == 1
    answered = question.decide(actor=admin, chosen=["complete"])
    assert answered.verdict == ["complete"] and answered.answered_by_id == admin.pk


def test_unassigned_actorless_question_still_requires_an_admission_reader(people):
    *_, subject = people
    request = DecisionRequest(kind="note_review", records=(subject,), proposal=request_for(people).proposal)
    with system_context(reason="test.actorless_question"), pytest.raises(ValidationError, match="requires a reader"):
        Decision.objects.ask(request, actor=None)
    assert not Decision.system_queryset().exists()


def test_evidence_reader_admits_without_becoming_a_decision_participant(people, asked):
    _, reader, *_ = people
    admin = create_platform_admin("evidence-admin")
    request = request_for(people, requester=None, assignees=())

    with system_context(reason="test.actorless_question.reader"):
        question = Decision.objects.ask(request, actor=None, evidence_readers=(reader,))
        assert question.requester_id is None and not question.assignees.exists()

    assert question.actor() is None
    assert asked == [(question.pk, None, True)]
    assert Decision.objects.waiting_on(admin).filter(pk=question.pk).exists()
    assert not Decision.objects.with_actor(reader).filter(pk=question.pk).exists()


@pytest.mark.parametrize("participant", ["actor", "requester", "assignee"])
def test_evidence_readers_cannot_be_added_to_a_question_with_participants(people, participant):
    requester, reviewer, reader, *_ = people
    actor = requester if participant == "actor" else None
    request = request_for(
        people,
        requester=requester if participant == "requester" else None,
        assignees=(reviewer,) if participant == "assignee" else (),
    )

    with system_context(reason="test.actorless_question.participants"), pytest.raises(
        PermissionDenied, match="without a requester or assignees",
    ):
        Decision.objects.ask(request, actor=actor, evidence_readers=(reader,))

    assert not Decision.system_queryset().exists()


def test_evidence_reader_does_not_authorize_an_actorless_ask_outside_system_work(people):
    _, reader, *_ = people
    request = request_for(people, requester=None, assignees=())

    with pytest.raises(PermissionDenied, match="named system context"):
        Decision.objects.ask(request, actor=None, evidence_readers=(reader,))

    assert not Decision.system_queryset().exists()


def test_inactive_evidence_reader_cannot_admit_a_question(people, asked):
    _, reader, *_ = people
    request = request_for(people, requester=None, assignees=())

    with system_context(reason="test.actorless_question.inactive_reader"):
        get_user_model().objects.filter(pk=reader.pk).update(is_active=False)
        with pytest.raises(PermissionDenied, match="An active user is required"):
            Decision.objects.ask(request, actor=None, evidence_readers=(reader,))

    assert asked == [] and not Decision.system_queryset().exists()


def test_every_evidence_reader_requires_current_standing_read(people, asked):
    requester, reader, _, _, subject = people
    request = request_for(people, requester=None, assignees=())

    with system_context(reason="test.actorless_question.revoked_reader"):
        delete_relationship(RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(reader)))
        with pytest.raises(PermissionDenied, match="Every participant requires"):
            Decision.objects.ask(request, actor=None, evidence_readers=(requester, reader))

    assert asked == [] and not Decision.system_queryset().exists()


def test_ask_returns_no_assignee_pin(people):
    requester, *_ = people
    with system_context(reason="test.actorless_question.return_scope"):
        actorless = Decision.objects.ask(request_for(people), actor=None)
    assert actorless.actor() is None
    asked = Decision.objects.ask(request_for(people), actor=requester)
    assert asked.actor() == to_subject_ref(requester)


@pytest.mark.parametrize("chosen", [[], ["unknown"], ["complete", "complete"], ["complete", "decline"], "complete"])
def test_invalid_choices_never_close_or_increment(people, chosen):
    requester, reviewer, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    with pytest.raises(ValidationError):
        question.decide(actor=reviewer, chosen=chosen, revision=question.revision)
    question.refresh_from_db()
    assert question.verdict is None and question.revision == 1


def test_multiple_verdict_has_authored_order_and_one_audit(people):
    requester, reviewer, *_ = people
    proposal = request_for(people).proposal.model_copy(update={"multiple": True})
    question = Decision.objects.ask(request_for(people, proposal=proposal), actor=requester)
    answered = question.decide(actor=reviewer, chosen=["decline", "complete"])
    assert answered.verdict == ["complete", "decline"]
    with pytest.raises(ValidationError):
        question.decide(actor=reviewer, chosen=["decline"])
    with pytest.raises(StaleRevisionError):
        question.decide(actor=reviewer, chosen=["decline"], revision=question.revision)


def test_composed_verdict_policy_refuses_without_retaining_an_answer(people, monkeypatch):
    requester, reviewer, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)

    def refuse(self, chosen, *, actor):
        assert chosen[0].key == "complete" and actor.pk == reviewer.pk
        raise ValidationError("Correct the record before answering.")

    monkeypatch.setattr(Decision, "validate_verdict", refuse)
    with pytest.raises(ValidationError, match="Correct the record"):
        question.decide(actor=reviewer, chosen=["complete"])
    question.refresh_from_db()
    assert question.is_open and question.revision == 1 and question.answered_by is None


def test_alternative_field_values_are_allowed_but_cannot_be_chosen_together():
    proposal = DecisionProposal.model_validate({"multiple": True, "alternatives": [
        {"key": key, "label": label, "outcome": "done", "actions": {"record": {"fields": {"name": {"set": label}}}}}
        for key, label in (("first", "First reading"), ("second", "Second reading"))
    ]})
    assert proposal.choose(["second"])[0].actions["record"].fields["name"].set == "Second reading"
    with pytest.raises(ValueError, match="Choose only one value"):
        proposal.choose(["first", "second"])


def test_readers_requesters_and_removed_assignees_cannot_answer(people):
    requester, reviewer, other, outsider, subject = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    assert question.with_actor(requester).has_access("read")
    for person in (requester, other, outsider):
        with pytest.raises(PermissionDenied):
            question.decide(actor=person, chosen=["complete"])
    with system_context(reason="test.remove_assignee"):
        Decision.system_queryset().get(pk=question.pk).assignees.remove(reviewer)
    with pytest.raises(PermissionDenied):
        question.decide(actor=reviewer, chosen=["complete"])
    subject.with_actor(requester).name = "A direct edit"
    subject.save(update_fields=["name"])
    question.refresh_from_db()
    assert question.is_open


def test_two_assignees_still_answer_one_question(people):
    requester, reviewer, other, *_ = people
    question = Decision.objects.ask(request_for(people, assignees=(reviewer, other)), actor=requester)
    question.decide(actor=reviewer, chosen=["complete"])
    with pytest.raises(StaleRevisionError):
        question.decide(actor=other, chosen=["decline"], revision=question.revision)
    assert Decision.system_queryset().get(pk=question.pk).answered_by_id == reviewer.pk


def test_assignee_authority_allows_a_requester_to_answer(people):
    requester, *_ = people
    question = Decision.objects.ask(request_for(people, assignees=(requester,)), actor=requester)
    question.decide(actor=requester, chosen=["complete"])
    assert Decision.system_queryset().get(pk=question.pk).answered_by_id == requester.pk


def test_inactive_assignee_is_not_admitted(people):
    requester, reviewer, *_ = people
    with system_context(reason="test.inactive_assignee"):
        type(reviewer).objects.filter(pk=reviewer.pk).update(is_active=False)
    with pytest.raises(PermissionDenied):
        Decision.objects.ask(request_for(people), actor=requester)
    assert not Decision.system_queryset().exists()


def test_unreadable_concern_rolls_back_admission(people):
    requester, reviewer, other, outsider, _subject = people
    private = vault_for(outsider)
    with pytest.raises(PermissionDenied):
        Decision.objects.ask(request_for(people, records=(private,)), actor=requester)
    assert not Decision.system_queryset().exists()


def test_empty_and_duplicate_alternatives_are_rejected():
    for alternatives in ([], [{"key": "yes", "label": "Yes", "outcome": "done"}] * 2):
        with pytest.raises(ContractError):
            DecisionProposal(alternatives=alternatives)


def test_answer_owner_runs_inside_the_verdict_transaction(people):
    requester, reviewer, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    received = []

    def collect(sender, decision, **kwargs):
        received.append((decision.pk, current_actor(), is_sudo()))

    decision_answered.connect(collect, weak=False)
    try:
        with pytest.raises(RuntimeError), transaction.atomic():
            question.decide(actor=reviewer, chosen=["complete"])
            assert received == [(question.pk, to_subject_ref(reviewer), False)]
            raise RuntimeError("Roll back")
        question.refresh_from_db()
        assert question.is_open
        received.clear()
        question.decide(actor=reviewer, chosen=["complete"])
        assert received == [(question.pk, to_subject_ref(reviewer), False)]
    finally:
        decision_answered.disconnect(collect)


def test_verdict_audit_is_database_consistent(people):
    requester, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    with pytest.raises(IntegrityError), transaction.atomic():
        Decision.system_queryset().filter(pk=question.pk).owner_update(verdict=["complete"])


@pytest.mark.parametrize("withdrawn", [False, True])
def test_supplied_values_cannot_be_stored_on_open_or_withdrawn_decisions(people, withdrawn):
    requester, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    if withdrawn:
        with system_context(reason="test.withdraw"):
            question = question.withdraw(actor=requester)
    with pytest.raises(IntegrityError), transaction.atomic():
        Decision.system_queryset().filter(pk=question.pk).owner_update(verdict_values={"record": {"name": "value"}})
    question.refresh_from_db()
    assert question.verdict_values is None


def test_choose_requires_the_answerers_record_write_permission(people):
    requester, reviewer, _, _, subject = people
    proposal = DecisionProposal(alternatives=[{
        "key": "complete", "label": "Complete", "outcome": "completed",
        "actions": {subject.sqid: {"fields": {"name": {"choose": {}}}}},
    }])
    question = Decision.objects.ask(request_for(people, proposal=proposal), actor=requester)
    with pytest.raises(PermissionDenied, match="write"):
        question.decide(actor=reviewer, chosen=["complete"], values={subject.sqid: {"name": "Chosen"}})
    question.refresh_from_db()
    assert question.is_open and question.verdict_values is None


def test_system_withdrawal_retains_time_without_inventing_a_user(people):
    requester, *_ = people
    question = Decision.objects.ask(request_for(people), actor=requester)
    with system_context(reason="tests.decisions.system_withdrawal"):
        withdrawn = question.withdraw(actor=None)
    assert withdrawn.verdict == []
    assert withdrawn.answered_by_id is None
    assert withdrawn.answered_at is not None
    with pytest.raises(IntegrityError), transaction.atomic():
        Decision.system_queryset().filter(pk=withdrawn.pk).owner_update(verdict=["complete"])


def test_an_account_merge_hands_its_questions_to_the_account_kept(people):
    """The kept account owns the merged account's questions; who asked stays a receipt."""

    requester, reviewer, *_ = people
    with actor_context(requester):
        question = Decision.objects.ask(request_for(people), actor=requester)
    kept, admin = create_user("kept-requester", audience="member"), create_platform_admin("decisions-merge-admin")
    with system_context(reason="tests.decisions.read"):
        assert Decision._base_manager.get(pk=question.pk).owner_id == requester.pk
    with actor_context(admin):
        kept.with_actor(admin).merge(records=[requester.public_id])
    with system_context(reason="tests.decisions.read"):
        stored = Decision._base_manager.get(pk=question.pk)
        assert list(stored.assignees.values_list("pk", flat=True)) == [reviewer.pk]
    assert (stored.owner_id, stored.requester_id) == (kept.pk, requester.pk)
