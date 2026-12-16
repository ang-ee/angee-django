"""In-flight workflow delivery and completed attempt evidence."""

from datetime import datetime, timedelta

from django.apps import apps
from django.db.models import Count, Max, Min, Q, Window

from angee.jobs.inflight import SAMPLE_LIMIT, Evidence, NotApplicable, summarize
from angee.jobs.kinds import JobKind
from angee.workflows.scheduling import get_scheduler
from angee.workflows.states import AttemptResult, RunStatus, StepRunStatus
from angee.workflows_celery.delivery import CeleryScheduler

_KINDS = frozenset({JobKind.WORKFLOW, JobKind.BULK})


def steps(*, now: datetime, since: datetime | None) -> list[Evidence] | NotApplicable:
    """Count READY reservations in active runs against both lanes, and every RUNNING claim."""
    if not isinstance(get_scheduler(), CeleryScheduler):
        return NotApplicable("steps are not Celery work")
    runs = apps.get_model("workflows", "StepRun")._base_manager
    attempts = apps.get_model("workflows", "StepAttempt")._base_manager
    sent = Q(dispatches__gt=0)
    before = sent & Q(dispatched_at__lte=since) if since else sent
    ready, ready_ids = summarize(
        runs.filter(status=StepRunStatus.READY)
        .exclude(run__status__in=RunStatus.terminal_values())
        .order_by("-dispatches", "pk"),
        "run",
        sent=Count("pk", filter=sent),
        oldest=Min("dispatched_at", filter=sent),
        maximum=Max("dispatches", filter=sent),
        before=Count("pk", filter=before),
    )
    running, running_ids = summarize(
        runs.filter(status=StepRunStatus.RUNNING).order_by("deadline_at", "pk"),
        "run",
        deadline=Min("deadline_at"),
        late=Count("pk", filter=Q(deadline_at__lt=now - timedelta(seconds=60))),
    )
    hour = now - timedelta(hours=1)
    failed = attempts.filter(
        updated_at__gte=hour, finished_at__gte=hour, result__in=(AttemptResult.FAILED, AttemptResult.TIMED_OUT)
    ).count()
    day = now - timedelta(hours=24)
    repeated = list(
        attempts.filter(result=AttemptResult.INTERRUPTED, updated_at__gte=day, finished_at__gte=day)
        .values("step_run_id", "step_run__run__sqid", "step_run__sqid")
        .annotate(interruptions=Count("pk"), total=Window(Count("*")))
        .filter(interruptions__gte=3)
        .order_by("-interruptions", "step_run_id")[:SAMPLE_LIMIT]
    )
    dispatched = ready.get("sent", 0)
    return [
        Evidence("steps.ready", _KINDS, ready["total"]),
        Evidence(
            "steps.ready_dispatched",
            _KINDS,
            dispatched,
            ready.get("oldest"),
            ready.get("maximum"),
            blocks=frozenset({"quiesced"}),
            sample=ready_ids[:dispatched],
        ),
        Evidence("steps.ready_dispatched_before_switch", _KINDS, ready.get("before", 0), blocks=frozenset({"drained"})),
        Evidence(
            "steps.running",
            _KINDS,
            running["total"],
            running.get("deadline"),
            blocks=frozenset({"quiesced"}),
            sample=running_ids,
            deadline=True,
        ),
        Evidence("steps.past_deadline", _KINDS, running.get("late", 0), recovery_behind=True),
        Evidence("attempts.failed_recent", _KINDS, failed),
        Evidence(
            "attempts.repeat_interrupted",
            _KINDS,
            repeated[0]["total"] if repeated else 0,
            sample=tuple((r["step_run__run__sqid"], r["step_run__sqid"]) for r in repeated),
        ),
    ]
