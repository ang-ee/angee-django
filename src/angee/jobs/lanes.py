"""Celery routes by task name. Worker safety follows physical queues across route changes."""

from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from django.conf import settings
from django.core import checks
from django.utils.module_loading import import_string

from angee.jobs import drain
from angee.jobs.kinds import CONTRACTS, JobKind


def rendered_queues() -> set[str] | None:
    """Return the stack subscriptions, or None for an externally managed topology."""
    queues = settings.ANGEE_JOB_QUEUES
    return None if queues is None else {name.strip() for name in queues.split(",") if name.strip()}


def _default_queue() -> str:
    # The app imports LaneCheck while registering its bootsteps.
    from angee.jobs.celery import app

    return str(app.conf.task_default_queue)


def queue_for(kind: JobKind) -> str | None:
    """Return the configured lane, leaving explicit and default queues to Celery."""
    setting = CONTRACTS[kind].lane_setting
    return (getattr(settings, setting, "") or None) if setting else None


def route(name: str, args: Any, kwargs: Any, options: Any, task: Any = None, **kw: Any) -> dict[str, str] | None:
    """Use only composed settings, including on beat publication and retry."""
    queue = queue_for(JobKind(settings.ANGEE_JOB_KINDS.get(name, JobKind.DEFAULT)))
    return {"queue": queue} if queue else None


def _queue_kinds() -> dict[str, set[JobKind]]:
    """Include permanent subscriptions even with publication disabled."""
    queues: dict[str, set[JobKind]] = defaultdict(set)
    queues[_default_queue()].add(JobKind.DEFAULT)
    for kind, contract in CONTRACTS.items():
        if contract.fixed_queue:
            queues[contract.fixed_queue].add(kind)
        if queue := queue_for(kind):
            queues[queue].add(kind)
    for name, provider in settings.ANGEE_JOB_EXPLICIT_QUEUES.items():
        for queue in import_string(provider)():
            queues[queue].add(JobKind(name))
    return queues


def check_lanes(**kwargs: Any) -> list[checks.Error]:
    """Reject ambiguous task and queue ownership before deployment."""
    errors = []
    for name, kind in settings.ANGEE_JOB_KINDS.items():
        if kind not in JobKind or not name or any(char in name for char in "*?[]"):
            errors.append(checks.Error(f"Invalid ANGEE_JOB_KINDS entry {name!r}: {kind!r}.", id="jobs.E001"))
    for queue, kinds in sorted(_queue_kinds().items()):
        if len(kinds) > 1:
            owners = ", ".join(CONTRACTS[k].lane_setting or k.value for k in sorted(kinds))
            errors.append(checks.Error(f"Queue {queue!r} conflicts across {owners}.", id="jobs.E002"))
    subscribed = rendered_queues()
    if subscribed is not None:
        for kind, contract in CONTRACTS.items():
            destination = queue_for(kind)
            if destination and destination not in subscribed:
                errors.append(
                    checks.Error(
                        f"{contract.lane_setting} queue {destination!r} is missing from ANGEE_JOB_QUEUES.",
                        hint="Subscribe a compatible worker before enabling this lane.",
                        id="jobs.E003",
                    )
                )
    return errors


def check_worker(pool: str, queues: Iterable[str]) -> None:
    """Every kind on every subscribed queue must admit the worker's pool."""
    by_queue = _queue_kinds()
    default = _default_queue()
    by_queue[default].update(kind for kind in JobKind if kind != JobKind.LIVE)
    for queue in sorted(queues) or [default]:
        kinds = by_queue.get(queue, set())
        incompatible = sorted(kind for kind in kinds if pool not in CONTRACTS[kind].pools)
        if incompatible:
            raise SystemExit(f"Queue {queue!r} carries {', '.join(incompatible)} jobs, incompatible with {pool}.")
        if JobKind.AGENT in kinds and settings.ANGEE_JOBS_STOP_GRACE is not None:
            required = drain.delay_seconds() + CONTRACTS[JobKind.AGENT].min_grace
            try:
                grace = float(settings.ANGEE_JOBS_STOP_GRACE)
            except TypeError, ValueError, OverflowError:
                raise SystemExit("ANGEE_JOBS_STOP_GRACE must be a number of seconds.") from None
            if not grace >= required:
                raise SystemExit(f"Queue {queue!r} carries agent jobs. ANGEE_JOBS_STOP_GRACE must be >= {required:g}.")
