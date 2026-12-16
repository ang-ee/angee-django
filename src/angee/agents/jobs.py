"""Turn queues, execution claims and recovery outcomes for jobs status."""

from datetime import datetime, timedelta

from django.apps import apps
from django.db.models import Count, Min, Q, Value

from angee.agents.models import ACTIVE_TURN_STATUSES, CLAIMED_TURN_STATUSES, AgentTurn, TurnStatus
from angee.agents.protocol import turn_recovery_message
from angee.jobs.inflight import Evidence, summarize
from angee.jobs.kinds import JobKind

_AGENT = frozenset({JobKind.AGENT})


def inflight(*, now: datetime, since: datetime | None) -> list[Evidence]:
    """A pending turn without a delivery reservation only blocks the maintenance hold."""
    turns = apps.get_model("agents", "AgentTurn")._base_manager
    reserved = Q(dispatched_at__lte=since) if since else Q(dispatched_at__isnull=False)
    pending, pending_ids = summarize(
        turns.filter(status=TurnStatus.PENDING).order_by("pk"),
        "session",
        oldest=Min("created_at"),
        dispatched=Count("pk", filter=reserved),
        first_dispatch=Min("dispatched_at", filter=reserved),
    )
    claimed = Q(status__in=CLAIMED_TURN_STATUSES)
    active, active_ids = summarize(
        turns.filter(status__in=ACTIVE_TURN_STATUSES)
        .alias(parked=Q(status=TurnStatus.AWAITING_APPROVAL))
        .order_by("parked", "deadline_at", "pk"),
        "session",
        claimed=Count("pk", filter=claimed),
        earliest=Min("deadline_at", filter=claimed),
        expired=Count("pk", filter=AgentTurn.expired_q(Value(now - timedelta(seconds=30)))),
    )

    def recovery(shutdown: bool) -> Q:
        return Q(error__in=[turn_recovery_message(governed=g, shutdown=shutdown) for g in (False, True)])

    failed = turns.filter(status=TurnStatus.FAILED, updated_at__gte=now - timedelta(hours=1)).aggregate(
        total=Count("pk"), shutdown=Count("pk", filter=recovery(True)), lost=Count("pk", filter=recovery(False))
    )
    claims = active.get("claimed", 0)
    return [
        Evidence(
            "turns.pending",
            _AGENT,
            pending["total"],
            pending.get("oldest"),
            blocks=frozenset({"quiesced"}),
            sample=pending_ids,
        ),
        Evidence(
            "turns.pending_dispatched",
            _AGENT,
            pending.get("dispatched", 0),
            pending.get("first_dispatch"),
            blocks=frozenset({"drained"}),
        ),
        Evidence(
            "turns.claimed",
            _AGENT,
            claims,
            active.get("earliest"),
            blocks=frozenset({"quiesced"}),
            sample=active_ids[:claims],
            deadline=True,
        ),
        Evidence("turns.awaiting_approval", _AGENT, active["total"] - claims, sample=active_ids[claims:]),
        Evidence("turns.expired_unswept", _AGENT, active.get("expired", 0), recovery_behind=True),
        Evidence("turns.failed_recent.shutdown", _AGENT, failed["shutdown"]),
        Evidence("turns.failed_recent.lost", _AGENT, failed["lost"]),
        Evidence("turns.failed_recent.other", _AGENT, failed["total"] - failed["shutdown"] - failed["lost"]),
    ]
