"""The proposals decision table, each enforcement point, and the verbs that write proposal grants."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import PermissionDenied, SubjectRef, actor_context, system_context, to_subject_ref
from rebac.models import active_relationship_model

from angee.base.exceptions import RecordAccessSubjectRefused
from angee.graphql.access import ChangeReadGate
from angee.graphql.events import ChangePayload
from angee.proposals.testing.campaign import ProposalCampaign, as_actor, grant
from angee.proposals.testing.campaign import campaign as campaign
from angee.proposals.testing.campaign import campaign_schema as campaign_schema

Answer = apps.get_model("proposals", "Answer")
Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Person = apps.get_model("parties", "Person")
Project = apps.get_model("projects", "Project")
Proposal = apps.get_model("proposals", "Proposal")
Round = apps.get_model("proposals", "Round")
Task = apps.get_model("projects", "Task")
Topic = apps.get_model("proposals", "Topic")




def assert_read(row: Any, actor: Any, expected: bool) -> None:
    """The model's point check and its scoped manager agree on one row."""
    with actor_context(actor):
        assert as_actor(row, actor).has_access("read") is expected, (row._meta.label, actor, expected)
        assert type(row).objects.as_user(actor).filter(pk=row.pk).exists() is expected, (row._meta.label, actor)


def test_scoped_managers_and_point_checks_admit_each_seat_its_rows(campaign: ProposalCampaign) -> None:
    """Queryset scope and ``has_access`` enforce the table; a round manager's viewer grant widens both."""

    c = campaign
    round = c.round()
    own, other = c.admit(round, "responder"), c.admit(round, "peer")
    own_answer, other_answer = c.answer(own), c.answer(other)
    responder, viewer, outsider = c.person("responder"), c.person("viewer"), c.person("outsider")
    for actor, rows in ((responder, {own, own_answer}), (viewer, set()), (outsider, set())):
        for row in (own, other, own_answer, other_answer):
            assert_read(row, actor, row in rows)
    owner = c.person("facilitator")
    with actor_context(owner):
        as_actor(round, owner).grant_record_access("viewer", viewer)
    for row in (own, other, own_answer, other_answer):
        assert_read(row, viewer, True)
    assert not as_actor(own, viewer).has_access("read__cost")


def test_inserts_authorize_the_seat_before_creating_proposals_answers_or_shared_items(
    campaign: ProposalCampaign,
) -> None:
    """The create preflight refuses an unauthorized seat before any row exists, whatever its audience."""

    c = campaign
    round = c.round()
    proposal = c.admit(round, "responder", track=True)
    c.admit(round, "peer")
    manager, responder, peer = c.person("facilitator"), c.person("responder"), c.person("peer")
    with system_context(reason="tests.proposals.insert.topic"):
        topics = [Topic.objects.create(call=round.call, key=f"t{index}", name="Topic") for index in range(3)]
    with actor_context(peer), pytest.raises(PermissionDenied):
        Proposal.objects.insert(Proposal(round=round, responder=c.person("newcomer")))
    with actor_context(peer), pytest.raises(PermissionDenied):
        Answer.objects.insert(Answer(proposal=proposal, topic=topics[0], visibility="responder"))
    with actor_context(responder), pytest.raises(PermissionDenied, match="manager"):
        Answer(proposal=proposal, topic=topics[0], shared_with_responders=True).save()
    with actor_context(responder), pytest.raises(PermissionDenied):
        Task(project=proposal.track, title="Shared", shared_with_responders=True).save()
    assert not Answer._base_manager.filter(proposal=proposal).exists()
    with actor_context(responder):
        narrowed = Answer.objects.insert(Answer(proposal=proposal, topic=topics[1], visibility="responder"))
    with actor_context(manager):
        shared = Answer(proposal=proposal, topic=topics[2], shared_with_responders=True)
        shared.sudo(reason="tests.proposals.insert.manager").save()
    assert Answer._base_manager.get(pk=narrowed.pk).visibility == "responder"
    assert Answer._base_manager.get(pk=shared.pk).shared_with_responders
    c.open(round)
    assert_read(narrowed, peer, False)
    assert_read(shared, peer, False)
    assert_read(shared, manager, True)


def test_subscription_gate_keeps_narrowed_answers_private_under_explicit_round_shares(
    campaign: ProposalCampaign,
) -> None:
    c = campaign
    round = c.round()
    proposal = c.admit(round, "responder")
    c.admit(round, "peer")
    answer = c.answer(proposal, visibility="responder")
    peer = c.person("peer")
    answer_gate = ChangeReadGate(Answer, to_subject_ref(peer))
    proposal_gate = ChangeReadGate(Proposal, to_subject_ref(peer))
    answer_change = ChangePayload(
        model=Answer._meta.label,
        id=str(answer.sqid),
        resource_id=str(answer.pk),
        action="update",
        changed_fields=("body",),
        changed_values={"body": "Secret reply"},
    )
    proposal_change = ChangePayload(
        model=Proposal._meta.label,
        id=str(proposal.sqid),
        resource_id=str(proposal.pk),
        action="update",
        changed_fields=("state", "statement", "responder"),
        changed_values={
            "state": "draft",
            "statement": "Secret commitment",
            "responder": str(c.person("responder").sqid),
        },
    )
    with actor_context(peer):
        assert answer_gate.filter(answer_change) is None
        assert proposal_gate.filter(proposal_change) is None
    c.open(round)
    grant(round, "viewer", peer)
    with actor_context(peer):
        assert answer_gate.filter(answer_change) is None
        event = proposal_gate.filter(proposal_change)
        assert event is not None
        assert event.changed_values == proposal_change.changed_values
        assert set(event.changed_fields or ()) == set(proposal_change.changed_fields or ())


def test_following_admission_requires_separate_round_read_authority(campaign: ProposalCampaign) -> None:
    """A responder shell grants no round read; a refused follow rolls admission back."""

    c = campaign
    round = c.round()
    responder = c.person("new-responder")
    manager = c.person("facilitator")
    with actor_context(manager):
        with pytest.raises(PermissionDenied):
            as_actor(round, manager).admit(responder, follow=True)
        assert not Proposal._base_manager.filter(round=round, responder=responder).exists()
        as_actor(round, manager).grant_record_access("viewer", responder)
        as_actor(round, manager).admit(responder, follow=True)
    assert_read(round, responder, True)
    assert round.message_is_follower(user=responder)


def test_retirement_removes_direct_and_track_group_access_but_preserves_unrelated_shares(
    campaign: ProposalCampaign,
) -> None:
    c = campaign
    round = c.round()
    own = c.admit(round, "responder", track=True)
    peer = c.admit(round, "peer", track=True)
    retiring, manager = c.person("responder"), c.person("facilitator")
    grant(round, "viewer", retiring)
    grant(peer, "viewer", retiring)
    with system_context(reason="fixtures.load"):
        round.message_subscribe(user=retiring)
        group = apps.get_model("iam", "Group").objects.create(name=f"{c.prefix}-reviewers")
        peer_task = Task.objects.create(project=peer.track, title="Peer work")
        Task._base_manager.filter(pk=peer_task.pk).update(owner=retiring, assignee=retiring)
        drive = Drive._base_manager.get(project_bindings__project_id=peer.track_id)
        file = File.objects.create(drive=drive, filename="Review.txt", content_hash="a" * 64)
        ordinary = Task.objects.create(project=round.project, title="Unrelated work")
    grant(group, "member", retiring)
    grant(group, "member", c.person("other-member"))
    subject = SubjectRef.of("auth/group", str(group.pk), "member")
    track_rows = ((own.track, "viewer"), (peer.track, "editor"), (peer_task, "viewer"),
                  (drive, "viewer"), (file, "viewer"))
    for row, relation in track_rows:
        grant(row, relation, subject)
        grant(row, relation, retiring)
    grant(round.project, "viewer", retiring)
    with actor_context(manager):
        with pytest.raises(ValidationError, match="not admitted"):
            as_actor(round, manager).remove_responder(c.person("outsider"))
        report = as_actor(round, manager).remove_responder(retiring)
    removed = {(row["resource"], row["relation"], row["subject"]) for row in report["removed"]}
    for row, relation in track_rows:
        assert (f"{row._meta.rebac_resource_type}:{row.pk}", relation, str(subject)) in removed
        assert_read(row, retiring, False)
        assert_read(row, c.person("other-member"), False)
    for row in (round, own, peer):
        assert_read(row, retiring, False)
    assert not round.message_is_follower(user=retiring)
    assert_read(round.project, retiring, True)
    assert_read(ordinary, retiring, True)
    stored = Task._base_manager.get(pk=peer_task.pk)
    assert stored.owner_id is None and stored.assignee_id is None
    with actor_context(manager):
        assert as_actor(round, manager).remove_responder(retiring) == {"removed": [], "reported": []}
        with pytest.raises(ValidationError, match="retired"):
            as_actor(round, manager).admit(retiring)


def test_legacy_responder_flags_do_not_grant_access_or_materialize_membership(campaign: ProposalCampaign) -> None:
    c = campaign
    round = c.round()
    proposal = c.admit(round, "responder", track=True)
    c.admit(round, "peer")
    manager = c.person("facilitator")
    answer = c.answer(proposal)
    with system_context(reason="fixtures.load"):
        task = Task.objects.create(project=proposal.track, title="Private detail", owner=manager)
    before = active_relationship_model().objects.count()
    for row in (task, answer):
        with actor_context(manager):
            as_actor(row, manager).set_responder_share(True)
        assert_read(row, manager, True)
        assert_read(row, c.person("peer"), False)
    c.admit(round, "late")
    for row in (task, answer):
        assert_read(row, c.person("late"), False)
        with actor_context(c.person("peer")), pytest.raises(PermissionDenied):
            as_actor(row, c.person("peer")).set_responder_share(True)
    assert active_relationship_model().objects.count() == before


def test_answer_audience_requires_manage_and_responder_owns_its_ladder(campaign: ProposalCampaign) -> None:
    c = campaign
    round = c.round()
    answer = c.answer(c.admit(round, "responder"))
    c.admit(round, "peer")
    manager, responder, peer = c.person("facilitator"), c.person("responder"), c.person("peer")
    with actor_context(peer), pytest.raises(PermissionDenied):
        as_actor(answer, peer).set_visibility("sealed")
    for value in ("responder", "round", "sealed", "responder"):
        with actor_context(responder):
            as_actor(answer, responder).set_visibility(value)
        assert_read(answer, responder, True)
        assert_read(answer, peer, False)
    with actor_context(manager):
        as_actor(answer, manager).set_visibility("round")
    assert Answer._base_manager.get(pk=answer.pk).visibility == "round"


def test_named_task_and_document_shares_do_not_expand_to_the_track_or_late_responders(
    campaign: ProposalCampaign,
) -> None:
    c = campaign
    round = c.round()
    proposal = c.admit(round, "responder", track=True)
    c.admit(round, "peer")
    with system_context(reason="tests.proposals.campaign.named_items"):
        task = Task.objects.create(project=proposal.track, title="One private item", visibility="restricted",
                                   owner=c.person("facilitator"))
        drive = Drive.objects.get(project_bindings__project=proposal.track)
        file = File.objects.create(
            drive=drive, filename="Details.txt", storage_path="details.txt", content_hash="d" * 64, parent=task
        )
        file.occurrence(task)
    manager, responder, peer = c.person("facilitator"), c.person("responder"), c.person("peer")
    for row, relation in ((task, "viewer"), (file, "viewer")):
        with actor_context(manager):
            as_actor(row, manager).grant_record_access(relation, peer)
        with actor_context(responder), pytest.raises(PermissionDenied):
            as_actor(row, responder).grant_record_access(relation, peer)
    c.admit(round, "late")
    assert_read(proposal.track, peer, False)
    for row in (task, file):
        assert_read(row, peer, True)
        assert_read(row, c.person("late"), False)
    with actor_context(manager):
        as_actor(task, manager).revoke_record_access("viewer", peer)
    assert_read(task, peer, False)
    assert_read(file, peer, True)
    with actor_context(manager):
        as_actor(file, manager).revoke_record_access("viewer", peer)
    assert_read(file, peer, False)


def test_requester_ceiling_refuses_every_build_share_without_writing_a_tuple(campaign: ProposalCampaign) -> None:
    """The requester never holds build content, as a user, through a group or through a wildcard."""

    c = campaign
    requester = c.person("requester")
    with system_context(reason="tests.proposals.campaign.ceiling"):
        party = Person.objects.for_user(requester)
        group = apps.get_model("iam", "Group").objects.create(name=f"{c.prefix}-requesters")
    grant(group, "member", requester)
    round = c.round(requester_party=party)
    proposal = c.admit(round, "responder", track=True)
    answer = c.answer(proposal)
    with pytest.raises(ValueError, match="grantable"):
        answer.grant_record_access("viewer", requester)
    with system_context(reason="tests.proposals.campaign.ceiling_content"):
        task = Task.objects.create(project=proposal.track, title="Track task")
        drive = Drive.objects.get(project_bindings__project_id=proposal.track_id)
        file = File.objects.create(drive=drive, filename="Build.txt", storage_path="build.txt", content_hash="b" * 64)
    manager = c.person("facilitator")
    # Exercise the holder ceiling after independently granting the container ladder.
    grant(proposal.track, "manager", manager)
    grant(drive, "manager", manager)
    before = active_relationship_model().objects.count()
    with actor_context(manager):
        for subject in (
            to_subject_ref(requester),
            SubjectRef.of("auth/group", str(group.pk), "member"),
            SubjectRef.of("auth/user", "*"),
        ):
            for row, relation in (
                (proposal, "viewer"),
                (proposal.track, "viewer"),
                (task, "viewer"),
                (drive, "viewer"),
                (drive, "editor"),
                (file, "viewer"),
            ):
                with pytest.raises(RecordAccessSubjectRefused):
                    as_actor(row, manager).grant_record_access(relation, subject)
    assert active_relationship_model().objects.count() == before


def test_task_holder_ceiling_asks_the_round_only_for_track_items(
    campaign: ProposalCampaign, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track task keeps the requester out through its round; a question on the
    round's target project never consults that project's own holder policy."""

    c = campaign
    requester = c.person("requester")
    with system_context(reason="tests.proposals.ceiling.requester"):
        party = Person.objects.for_user(requester)
    round = c.round(requester_party=party)
    proposal = c.admit(round, "responder", track=True)
    c.admit(round, "asker")
    with system_context(reason="tests.proposals.ceiling.track_task"):
        track_task = Task.objects.create(project=proposal.track, title="Build detail", owner=c.person("facilitator"))
    with system_context(reason="tests.proposals.ordinary_task"):
        ordinary = Task.objects.create(project=round.project, title="Ordinary task", owner=c.person("facilitator"))

    def forbidden(self: Any, relation: str, subject: Any) -> None:
        pytest.fail("A task outside a track must not consult its project's holder policy.")

    monkeypatch.setattr(Project, "validate_record_access_subject", forbidden)
    manager = c.person("facilitator")
    with actor_context(manager):
        with pytest.raises(RecordAccessSubjectRefused):
            as_actor(track_task, manager).grant_record_access("viewer", requester)
        as_actor(ordinary, manager).grant_record_access("viewer", requester)
    assert_read(track_task, requester, False)
    assert_read(ordinary, requester, True)


def test_requester_cannot_enter_through_admission_shell_insert_or_reassignment(campaign: ProposalCampaign) -> None:
    c = campaign
    requester = c.person("requester")
    with system_context(reason="tests.proposals.campaign.requester"):
        party = Person.objects.for_user(requester)
    round = c.round(requester_party=party)
    manager = c.person("facilitator")
    with actor_context(manager):
        with pytest.raises(RecordAccessSubjectRefused):
            as_actor(round, manager).admit(requester)
        with pytest.raises(RecordAccessSubjectRefused):
            Proposal(round=round, responder=requester).sudo(reason="tests.proposals.campaign.shell").save()
    assert not Proposal._base_manager.filter(round=round, responder=requester).exists()
    assert c.admit(c.round(), "requester").responder_id == requester.pk
    other = c.round()
    c.admit(other, "responder")
    with system_context(reason="tests.proposals.requester.reverse_admission"):
        other.requester_party = Person.objects.for_user(c.person("responder"))
        with pytest.raises(RecordAccessSubjectRefused):
            other.save(update_fields=("requester_party",))
    assert Round._base_manager.get(pk=other.pk).requester_party_id is None


def test_requester_cannot_be_assigned_a_track_task_or_receive_track_ownership(campaign: ProposalCampaign) -> None:
    c = campaign
    requester = c.person("requester")
    with system_context(reason="tests.proposals.campaign.requester_holder"):
        party = Person.objects.for_user(requester)
    round = c.round(requester_party=party)
    proposal = c.admit(round, "responder", track=True)
    with system_context(reason="tests.proposals.campaign.requester_task"):
        task = Task.objects.create(project=proposal.track, title="Build detail")
    manager = c.person("facilitator")
    with system_context(reason="tests.proposals.campaign.legacy_track_owner"):
        # An owned legacy row reaches the holder ceiling through the authorized
        # owner-transfer verb; ordinary round management does not grant transfer.
        Project._base_manager.filter(pk=proposal.track_id).update(owner=manager)
    with actor_context(manager):
        row = as_actor(task, manager)
        row.assignee = requester
        with pytest.raises(RecordAccessSubjectRefused):
            row.save(update_fields=("assignee",))
        with pytest.raises(RecordAccessSubjectRefused):
            as_actor(proposal.track, manager).transfer_ownership(requester)
    assert Task._base_manager.get(pk=task.pk).assignee_id is None
    assert Project._base_manager.get(pk=proposal.track_id).owner_id == manager.pk


def test_responder_and_requester_are_facts_of_the_shell_and_party_never_grantable(campaign: ProposalCampaign) -> None:
    c = campaign
    round = c.round()
    manager = c.person("facilitator")
    with actor_context(manager):
        for relation in ("responder", "requester"):
            with pytest.raises(ValueError, match="grantable"):
                as_actor(round, manager).grant_record_access(relation, c.person("requester"))
    assert not active_relationship_model().objects.filter(
        resource_type="proposals/round", resource_id=str(round.pk), relation__in=("responder", "requester"),
    ).exists()


@pytest.mark.parametrize("verb", ("submit", "create_track"))
def test_write_verbs_recheck_retirement_after_preflight_with_the_pinned_actor(
    campaign: ProposalCampaign, monkeypatch: pytest.MonkeyPatch, verb: str,
) -> None:
    """A seat retired between the preflight and the lock is refused, whatever the ambient actor holds."""

    c = campaign
    round = c.round()
    proposal = c.admit(round, "responder")
    responder, manager = c.person("responder"), c.person("facilitator")
    before = Project._base_manager.count()
    has_access = Proposal.has_access
    retired = False

    def retire_after_preflight(instance: Proposal, action: str, **kwargs: Any) -> bool:
        nonlocal retired
        allowed = has_access(instance, action, **kwargs)
        if instance.pk == proposal.pk and action == "write" and not retired:
            assert allowed
            retired = True
            with actor_context(manager):
                as_actor(round, manager).remove_responder(responder)
        return allowed

    monkeypatch.setattr(Proposal, "has_access", retire_after_preflight)
    with actor_context(manager), pytest.raises(PermissionDenied, match="Proposal write access"):
        getattr(as_actor(proposal, responder), verb)()
    stored = Proposal._base_manager.get(pk=proposal.pk)
    assert retired
    assert stored.retired_at == c.now
    assert stored.state == "draft"
    assert stored.submitted_at is None
    assert stored.submitted_by_id is None
    assert stored.track_id is None
    assert Project._base_manager.count() == before
