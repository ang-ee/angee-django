"""Celery routes by task name. Worker safety follows physical queues across route changes."""

import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.core import checks
from django.utils.module_loading import import_string

from angee.jobs import drain
from angee.jobs.kinds import CONTRACTS, JobKind

LANE_KINDS = frozenset(k for k, contract in CONTRACTS.items() if contract.lane_setting)


@dataclass(frozen=True)
class Layout:
    """The template's exact role subscriptions, independent of declaration order."""

    roles: dict[str, tuple[str, frozenset[str]]]

    @classmethod
    def parse(cls, value: str | None) -> Layout | None:
        if not isinstance(value, str):
            return None
        roles = {}
        for entry in value.split(";"):
            match = re.fullmatch(r"([\w.-]+)=(prefork|threads):([^;=]+)", entry)
            if not match:
                return None
            role, pool, names = match.groups()
            queues = names.split(",")
            if role in roles or len(set(queues)) != len(queues) or not all(map(valid_name, queues)):
                return None
            roles[role] = pool, frozenset(queues)
        return cls(roles)

    def __str__(self) -> str:
        return ";".join(
            f"{role}={pool}:{','.join(sorted(queues))}" for role, (pool, queues) in sorted(self.roles.items())
        )

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(str(self).encode()).hexdigest()[:12]


def valid_name(name: str) -> bool:
    """Keep diagnostic names printable and exclude URLs."""
    return bool(name.strip()) and name.isprintable() and "://" not in name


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


def routing() -> dict[str, str]:
    """Show all configurable lanes, including those using the default queue."""
    return {kind.value: queue_for(kind) or "" for kind in sorted(LANE_KINDS)}


def queue_kinds() -> dict[str, set[JobKind]]:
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
    for queue, kinds in sorted(queue_kinds().items()):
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


def _worker_kinds(queue: str, by_queue: dict[str, set[JobKind]]) -> set[JobKind]:
    if JobKind.DEFAULT in by_queue.get(queue, set()):
        return by_queue[queue].union(kind for kind in JobKind if kind != JobKind.LIVE)
    return by_queue.get(queue, set())


def incompatible_kinds(
    pool: str,
    queues: Iterable[str],
    *,
    by_queue: dict[str, set[JobKind]] | None = None,
) -> dict[str, list[JobKind]]:
    """Include every possible default delivery even while dedicated lanes are routed."""
    if by_queue is None:
        by_queue = queue_kinds()
    conflicts = {}
    for queue in sorted(queues):
        kinds = sorted(kind for kind in _worker_kinds(queue, by_queue) if pool not in CONTRACTS[kind].pools)
        if kinds:
            conflicts[queue] = kinds
    return conflicts


def check_worker(pool: str, queues: Iterable[str]) -> None:
    """Every kind on every subscribed queue must admit the worker's pool."""
    by_queue = queue_kinds()
    subscriptions = sorted(queues) or [_default_queue()]
    for queue, incompatible in incompatible_kinds(pool, subscriptions, by_queue=by_queue).items():
        raise SystemExit(f"Queue {queue!r} carries {', '.join(incompatible)} jobs, incompatible with {pool}.")
    for queue in subscriptions:
        if settings.ANGEE_JOBS_STOP_GRACE is not None and JobKind.AGENT in _worker_kinds(queue, by_queue):
            required = drain.delay_seconds() + CONTRACTS[JobKind.AGENT].min_grace
            try:
                grace = float(settings.ANGEE_JOBS_STOP_GRACE)
            except TypeError, ValueError, OverflowError:
                raise SystemExit("ANGEE_JOBS_STOP_GRACE must be a number of seconds.") from None
            if not grace >= required:
                raise SystemExit(f"Queue {queue!r} carries agent jobs. ANGEE_JOBS_STOP_GRACE must be >= {required:g}.")
