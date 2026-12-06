"""The proposal decision table with Work team access composed."""

from __future__ import annotations

from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from rebac import ObjectRef, actor_context, system_context
from rebac.testing import assert_decisions

from angee.base.testing.permissions import seat_cells
from angee.iam.testing import create_platform_admin
from angee.proposals.testing.campaign import ProposalCampaign, as_actor, grant
from angee.proposals.testing.campaign import campaign as campaign
from angee.proposals.testing.campaign import campaign_schema as campaign_schema

Answer = apps.get_model("proposals", "Answer")
Membership = apps.get_model("spaces", "Membership")
Person = apps.get_model("parties", "Person")
Project = apps.get_model("projects", "Project")
Proposal = apps.get_model("proposals", "Proposal")
Review = apps.get_model("proposals", "Review")
Round = apps.get_model("proposals", "Round")
Task = apps.get_model("projects", "Task")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
Topic = apps.get_model("proposals", "Topic")


def test_the_policy_decides_every_proposals_permission(campaign: ProposalCampaign) -> None:
    """One world, every declared permission with an allow and a deny, and the read scopes it compiles."""

    c = campaign
    u = c.person
    admin = create_platform_admin(f"{c.prefix}-admin")
    viewer_role = ObjectRef("proposals/role", "proposal_viewer")
    with system_context(reason="tests.proposals.policy.parties"):
        requester_party = Person.objects.for_user(u("requester"))
        service = type(u("outsider")).objects.create_user(
            username=f"{c.prefix}-service", kind="service", audience="member",
        )

    # Round one: opened, answers and tracks, a named roster, a round team and a requester.
    team = c.team(**{"moderator": "moderator", "member": "member", "team-viewer": "viewer",
                     "inactive-moderator": "moderator"})
    round1 = c.round(policy="answers_and_tracks", team=team, requester_party=requester_party, roster_visibility="named")
    project1 = round1.project
    prop_r, prop_p = c.admit(round1, "responder", track=True), c.admit(round1, "peer")
    prop_d, prop_x = c.admit(round1, "drafter"), c.admit(round1, "retired")
    prop_former = c.admit(round1, "former")
    with system_context(reason="tests.proposals.policy.round1"):
        Project._base_manager.filter(pk=project1.pk).update(team=c.team(**{"project-member": "member"}))
        topic = Topic.objects.create(call=round1.call, key="approach", name="Approach")
        a_round, a_resp, a_sealed, a_live = (
            Answer.objects.create(
                proposal=prop_r, topic=Topic.objects.create(call=round1.call, key=key, name=key), visibility=visibility,
            )
            for key, visibility in (("a", "round"), ("b", "responder"), ("c", "sealed"), ("d", "responder"))
        )
        a_draft = Answer.objects.create(proposal=prop_d, topic=topic, visibility="round")
        review = Review.objects.create(proposal=prop_r, reviewer=u("evaluator"))
    for row, relation, seat in (
        (round1, "evaluator", "evaluator"), (round1, "reader", "reader"), (round1, "reader", "retired"),
        (round1, "proposal_viewer", "round-viewer"), (project1, "proposal_viewer", "project-viewer"),
        (project1, "proposal_viewer", service), (prop_r, "reader", "proposal-reader"), (prop_r, "reader", "retired"),
        (a_sealed, "reader", "answer-reader"), (viewer_role, "member", "global-viewer"),
    ):
        grant(row, relation, u(seat) if isinstance(seat, str) else seat)
    manager = u("facilitator")
    with actor_context(manager):
        as_actor(round1, manager).message_post("Kickoff")
        for proposal in (prop_r, prop_p):
            as_actor(proposal, manager).submit()
        for seat in ("retired", "former"):
            as_actor(round1, manager).remove_responder(u(seat))
        as_actor(a_live, manager).set_responder_share(True)
    c.open(round1)
    with system_context(reason="tests.proposals.policy.round1_after"):
        track_task = Task.objects.create(project=prop_r.track, title="Track work")
        trashed_task = Task.objects.create(
            project=prop_r.track, title="Withdrawn work", owner=u("track-owner"), visibility="restricted",
        )
        trashed_task.trash(reason="Withdrawn")
        attachment = ThreadAttachment._base_manager.get(content_type=ContentType.objects.get_for_model(Round))
        # A retired seat that later moderates the round team manages it, with current manager authority.
        Membership.objects.create(group=team, party=Person.objects.for_user(u("former")), role="moderator",
                                  is_confirmed=True)
        type(manager)._base_manager.filter(pk=u("inactive-moderator").pk).update(is_active=False)

    # Round two: a task target, facilitator-only, a status roster and a private published track.
    round2 = c.round(policy="facilitator_only", target_kind="task", roster_visibility="status")
    prop2_r, prop2_p = c.admit(round2, "responder", track=True), c.admit(round2, "peer")
    grant(round2.task, "proposal_viewer", u("task-viewer"))
    with actor_context(manager):
        for proposal in (prop2_r, prop2_p):
            as_actor(proposal, manager).submit()
    c.open(round2)
    with actor_context(manager):
        as_actor(prop2_r, manager).publish_track()
    with system_context(reason="tests.proposals.policy.round2"):
        prop2_r.refresh_from_db()
        shared_task = Task.objects.create(project=prop2_r.track, title="Shared detail")
    with actor_context(manager):
        as_actor(shared_task, manager).set_responder_share(True)

    # Round three: a hidden roster, canceled while both shells are drafts.
    round3 = c.round(roster_visibility="hidden")
    prop3_r = c.admit(round3, "responder")
    prop3_p = c.admit(round3, "peer")
    with actor_context(manager):
        as_actor(round3, manager).cancel()

    specials = {"admin": admin, "anonymous": AnonymousUser(), "service": service}
    offer_fields = ("cost", "currency", "staffing", "confidence", "timeframe_start", "timeframe_end",
                    "valid_until", "source_message", "statement")
    assert_decisions(
        checks=seat_cells(
            lambda seat: specials.get(seat) or u(seat),
            (viewer_role, "effective_member", "global-viewer admin", "outsider"),
            # proposals/round
            (round1, "manage", "facilitator moderator admin", "member inactive-moderator responder"),
            (round1, "evaluate", "evaluator", "facilitator responder"),
            (round1, "respond", "responder drafter", "retired outsider"),
            (round1, "ask", "responder facilitator", "outsider evaluator"),
            (round1, "roster_status", "facilitator", "responder"),
            (round2, "roster_status", "responder peer", "outsider"),
            (round1, "see_roster", "responder", "outsider"),
            (round3, "see_roster", "", "responder"),
            (round1, "receive_track", "responder peer", "drafter retired"),
            (round1, "view_proposals", "round-viewer project-viewer global-viewer admin", "facilitator outsider"),
            (round2, "view_proposals", "task-viewer", "outsider"),
            (round1, "create", "project-owner admin", "facilitator responder"),
            (round2, "create", "project-owner", "responder"),
            (round1, "read", "facilitator moderator member responder drafter reader evaluator requester "
             "round-viewer project-viewer global-viewer service admin",
             "team-viewer retired project-owner project-member outsider anonymous"),
            (round1, "write", "facilitator moderator", "member responder"),
            (round1, "share", "facilitator", "responder"),
            (round1, "delete", "facilitator", "responder"),
            (round1, "read__roster_visibility", "facilitator", "responder"),
            # proposals/topic
            (topic, "read", "responder", "outsider"),
            *((topic, action, "facilitator", "responder") for action in ("create", "write", "delete")),
            # proposals/proposal
            (prop_r, "manage", "facilitator", "responder"),
            (prop_r, "oversee", "evaluator requester proposal-reader", "responder retired"),
            (prop_r, "read_narrowed", "responder", "peer"),
            (prop_r, "peer_read", "peer", "drafter"),
            (prop_r, "read_answers", "peer", "drafter"),
            (prop_r, "read", "responder peer facilitator evaluator requester round-viewer global-viewer service",
             "drafter retired outsider anonymous"),
            (prop_d, "read", "drafter", "peer"),
            (prop2_r, "read", "task-viewer", "peer"),
            (prop_r, "create", "facilitator", "responder"),
            (prop_d, "write", "drafter facilitator", "peer"),
            (prop_r, "write", "facilitator", "responder"),
            (prop3_r, "write", "", "responder"),
            (prop_d, "delete", "drafter", "peer"),
            (prop_r, "share", "facilitator", "responder"),
            (prop_r, "evaluate", "evaluator facilitator", "responder"),
            (prop_r, "publish", "responder facilitator", "peer"),
            (prop3_r, "publish", "", "responder"),
            (prop_r, "withdraw", "responder", "peer"),
            (prop_r, "write_track", "responder", "peer"),
            (prop_r, "read_track", "facilitator responder peer", "outsider"),
            (prop2_r, "read_track", "responder", "peer"),
            (prop2_r, "read_track_status", "peer", "outsider"),
            (prop_r, "read_offer", "responder evaluator requester facilitator", "peer retired"),
            *((prop_r, f"read__{field}", "evaluator", "peer") for field in offer_fields),
            (prop_r, "read__responder", "peer", "outsider"),
            (prop2_r, "read__responder", "peer", "outsider"),
            (prop3_r, "read__responder", "", "peer"),
            # proposals/answer
            (a_round, "manage", "facilitator", "responder"),
            (a_round, "narrow", "responder", "peer"),
            (a_round, "read", "peer evaluator", "drafter"),
            (a_resp, "read", "responder evaluator", "peer"),
            (a_sealed, "read", "facilitator answer-reader", "responder evaluator"),
            (a_live, "read", "peer drafter", "retired"),
            (a_draft, "create", "drafter", "peer"),
            (a_draft, "write", "drafter", "peer"),
            (a_round, "write", "facilitator", "responder"),
            (a_draft, "delete", "drafter", "peer"),
            # proposals/review
            (review, "create", "evaluator", "facilitator"),
            (review, "read", "evaluator facilitator", "responder"),
            (review, "write", "evaluator", "facilitator"),
            (review, "delete", "evaluator", "facilitator"),
            # projects/project through tracks and round targets
            (prop_r.track, "read", "responder peer facilitator", "drafter outsider"),
            (project1, "read", "responder drafter project-owner project-member", "retired member outsider"),
            (prop2_r.track, "read", "responder", "peer"),
            (prop_r.track, "write", "responder facilitator", "peer"),
            (prop_r.track, "share", "facilitator", "responder"),
            # projects/task: proposal track tasks
            (track_task, "write", "facilitator responder", "outsider"),
            (track_task, "share", "facilitator", "outsider"),
            (trashed_task, "read", "track-owner admin", "facilitator"),
            (trashed_task, "write", "admin", "facilitator"),
            (trashed_task, "share", "admin", "facilitator"),
            (shared_task, "read", "peer", "outsider"),
            # messaging/thread_attachment: a round's chatter is written by its writers
            (attachment, "target_write", "facilitator", "responder"),
            # Round management never reaches a responder's account.
            (u("responder"), "view_as", "admin", "facilitator"),
        ),
        accessible=(
            (u("responder"), "read", Proposal, (prop_r, prop_p, prop2_r, prop3_r)),
            (u("peer"), "read", Proposal, (prop_p, prop_r, prop2_p, prop3_p)),
            (u("evaluator"), "read", Proposal, (prop_r, prop_p, prop_d, prop_x, prop_former)),
            (u("outsider"), "read", Proposal, ()),
            (u("member"), "read", Round, (round1,)),
            (u("peer"), "read", Answer, (a_round, a_live)),
        ),
    )
