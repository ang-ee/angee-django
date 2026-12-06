"""Proposal ladders compose Work's live team authority without lending containers."""

from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from rebac import actor_context, system_context
from rebac.testing import assert_decisions

from angee.base.testing.permissions import seat_cells
from angee.iam.testing import create_platform_admin
from angee.proposals.testing.campaign import ProposalCampaign, as_actor, grant
from angee.proposals.testing.campaign import campaign as campaign
from angee.proposals.testing.campaign import campaign_schema as campaign_schema

Answer = apps.get_model("proposals", "Answer")
Proposal = apps.get_model("proposals", "Proposal")
Review = apps.get_model("proposals", "Review")
Round = apps.get_model("proposals", "Round")
Topic = apps.get_model("proposals", "Topic")


def test_proposals_follow_closed_ladders_and_keep_tracks_independent(campaign: ProposalCampaign) -> None:
    c = campaign
    u = c.person
    team = c.team(**{"team-owner": "owner", "moderator": "moderator", "member": "member"})
    round = c.round(team=team)
    own, peer = c.admit(round, "responder", track=True), c.admit(round, "peer")
    retired = c.admit(round, "retired")
    answer, narrowed, sealed = (c.answer(own, visibility=value) for value in ("round", "responder", "sealed"))
    with system_context(reason="fixtures.load"):
        topic = Topic.objects.create(call=round.call, key="brief", name="Brief")
        review = Review.objects.create(proposal=own, reviewer=u("reviewer"))
    grant(round, "viewer", u("viewer"))
    grant(round, "editor", u("editor"))
    grant(own, "viewer", u("proposal-reader"))
    grant(round.call, "viewer", u("brief-reader"))
    grant(round.project, "viewer", u("project-reader"))
    with actor_context(u("facilitator")):
        as_actor(round, u("facilitator")).remove_responder(u("retired"))
        as_actor(round, u("facilitator")).open()
    specials = {"admin": create_platform_admin(f"{c.prefix}-admin"), "anonymous": AnonymousUser()}
    readers = "facilitator team-owner moderator editor viewer admin"
    writers = "facilitator team-owner moderator editor admin"
    managers = "facilitator team-owner admin"
    assert_decisions(
        checks=seat_cells(
            lambda seat: specials.get(seat) or u(seat),
            (round, "create", "outsider responder", "anonymous"),
            (round, "read", readers, "member responder peer retired project-reader outsider anonymous"),
            (round, "write", writers, "member responder viewer"),
            *((round, action, managers, "moderator editor responder viewer")
              for action in ("manage", "share", "delete", "write__team")),
            (topic, "read", "brief-reader member facilitator", "responder outsider viewer"),
            *((topic, action, "facilitator moderator", "member responder viewer")
              for action in ("create", "write", "delete")),
            (own, "read", f"{readers} responder proposal-reader", "peer retired outsider"),
            (own, "create", managers, "responder moderator editor"),
            (own, "write", f"{writers} responder", "peer viewer"),
            *((own, action, f"{managers} responder", "moderator editor peer viewer")
              for action in ("manage", "share", "delete")),
            (retired, "read", readers, "retired outsider"),
            (answer, "read", f"{readers} responder proposal-reader", "peer outsider"),
            (narrowed, "read", f"{writers} responder", "viewer proposal-reader peer outsider"),
            (sealed, "read", f"{readers} responder", "peer outsider"),
            *((answer, action, f"{writers} responder", "viewer peer")
              for action in ("create", "write", "delete")),
            (answer, "manage", f"{managers} responder", "moderator viewer peer"),
            (review, "read", f"{writers} reviewer", "responder viewer"),
            *((review, action, writers, "reviewer responder viewer") for action in ("create", "write", "delete")),
            (own.track, "read", "admin", "responder facilitator peer viewer project-reader"),
            (round.project, "read", "project-owner project-reader", "responder viewer"),
            (u("responder"), "manage", "admin", "facilitator responder"),
        ),
        accessible=(
            (u("responder"), "read", Proposal, (own,)),
            (u("peer"), "read", Proposal, (peer,)),
            (u("viewer"), "read", Proposal, (own, peer, retired)),
            (u("member"), "read", Round, ()),
            (u("outsider"), "read", Proposal, ()),
            (u("viewer"), "read", Answer, (answer, sealed)),
        ),
    )
