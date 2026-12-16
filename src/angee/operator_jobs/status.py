"""Request-driven collection and the console's allowlisted subset of jobs status."""

import json
from dataclasses import field
from enum import StrEnum, auto
from hashlib import sha256
from secrets import token_hex
from threading import Lock, Thread
from time import monotonic, time
from typing import Any

import strawberry
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from pydantic import TypeAdapter

from angee.jobs import status
from angee.jobs.celery import app
from angee.jobs.inflight import BeatState
from angee.jobs.lanes import Layout, routing

DEADLINE = 8
FLOOR = 15
_admission = Lock()
_collector: tuple[Thread, float] | None = None


def cache_key() -> str:
    """Scope evidence to one broker, database and routing generation without exposing credentials."""
    database = settings.DATABASES["default"]
    layout = Layout.parse(settings.ANGEE_JOB_LAYOUT)
    scope = [app.conf.broker_url, *(str(database.get(k, "")) for k in ("HOST", "PORT", "NAME")), str(layout), routing()]
    digest = sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    return f"angee:jobs:status:v1:{digest[:16]}"


@strawberry.enum
class JobsFreshness(StrEnum):
    fresh = auto()
    stale = auto()
    unknown = auto()


@strawberry.enum
class JobsCoverage(StrEnum):
    certified = auto()
    failed = auto()
    unknown = auto()


@strawberry.enum
class JobsWorkerClassification(StrEnum):
    ok = auto()
    missing = auto()
    extra = auto()
    duplicate = auto()
    older_worker = auto()
    worker_error = auto()
    malformed = auto()


@strawberry.type
class JobsWorker:
    role: str | None
    node: str | None
    classification: JobsWorkerClassification
    pool: str | None
    concurrency: int | None
    queues: list[str]
    active: int | None
    reserved: int | None
    scheduled: int | None

    @classmethod
    def from_worker(cls, worker: dict[str, Any]) -> JobsWorker:
        def total(state: str) -> int | None:
            if "per_queue" not in worker:
                return None
            return sum(counts[state] for counts in worker["per_queue"].values())

        return cls(
            role=worker["role"],
            node=worker["node"],
            classification=JobsWorkerClassification(worker["classification"]),
            pool=worker.get("pool"),
            concurrency=worker.get("concurrency"),
            queues=worker.get("queues", []),
            active=total("active"),
            reserved=total("reserved"),
            scheduled=total("scheduled"),
        )


@strawberry.type
class JobsQueue:
    name: str
    ready: int | None
    consumers: list[str]
    kinds: list[str]
    routed_by: list[str]


@strawberry.enum
class JobsInflightKey(StrEnum):
    """Console codes for the provider observations displayed without a drain cutoff."""

    turns_pending = "turns.pending"
    turns_pending_dispatched = "turns.pending_dispatched"
    turns_claimed = "turns.claimed"
    turns_awaiting_approval = "turns.awaiting_approval"
    turns_expired_unswept = "turns.expired_unswept"
    turns_failed_recent_shutdown = "turns.failed_recent.shutdown"
    turns_failed_recent_lost = "turns.failed_recent.lost"
    turns_failed_recent_other = "turns.failed_recent.other"
    steps_ready = "steps.ready"
    steps_ready_dispatched = "steps.ready_dispatched"
    steps_running = "steps.running"
    steps_past_deadline = "steps.past_deadline"
    attempts_failed_recent = "attempts.failed_recent"
    attempts_repeat_interrupted = "attempts.repeat_interrupted"
    bridges_limit = "bridges.limit"
    bridges_queued = "bridges.queued"
    bridges_syncing = "bridges.syncing"
    bridges_stale = "bridges.stale"
    bridges_failed_recent = "bridges.failed_recent"
    unknown = auto()


@strawberry.type
class JobsInflight:
    key: JobsInflightKey
    count: int | None
    age_seconds: float | None
    seconds_to_deadline: float | None


strawberry.enum(BeatState, name="JobsBeatState")


@strawberry.type
class JobsBeat:
    name: str
    state: BeatState
    age_seconds: float | None
    stale: bool


@strawberry.type
class JobsStatus:
    """Only this projection enters the shared cache. CLI samples and task details never cross it."""

    freshness: JobsFreshness = JobsFreshness.unknown
    collecting: bool = False
    collector_age_seconds: float | None = None
    age_seconds: float | None = None
    fresh_for: float = 0
    coverage: JobsCoverage = JobsCoverage.unknown
    findings: list[str] = field(default_factory=list)
    workers: list[JobsWorker] = field(default_factory=list)
    queues: list[JobsQueue] = field(default_factory=list)
    inflight: list[JobsInflight] = field(default_factory=list)
    beat: list[JobsBeat] = field(default_factory=list)
    unacked: int | None = None

    @classmethod
    def from_snapshot(cls, sample: dict[str, Any]) -> JobsStatus:
        if sample["broker"] == "deadline":
            return cls(findings=["deadline"])
        return cls(
            freshness=JobsFreshness.fresh,
            coverage=(JobsCoverage.certified, JobsCoverage.failed, JobsCoverage.unknown)[sample["coverage"]],
            findings=sample["findings"],
            workers=[JobsWorker.from_worker(w) for w in sample["workers"]],
            queues=[
                JobsQueue(
                    name=name, ready=q["ready"], consumers=q["consumers"], kinds=q["kinds"], routed_by=q["routed_by"]
                )
                for name, q in sample["queues"].items()
            ],
            inflight=[
                JobsInflight(
                    key=JobsInflightKey(key) if key in JobsInflightKey else JobsInflightKey.unknown,
                    count=row["count"],
                    age_seconds=row.get("age_seconds"),
                    seconds_to_deadline=row.get("seconds_to_deadline"),
                )
                for key, row in sample["inflight"].items()
                if not key.endswith("_before_switch")
            ],
            beat=[
                JobsBeat(
                    name=name,
                    state=BeatState(b["state"]),
                    age_seconds=b.get("age_seconds"),
                    stale=b.get("stale", False),
                )
                for name, b in sample["beat"].items()
            ],
            unacked=sample["unacked"],
        )


_projection = TypeAdapter(JobsStatus)


def _track(thread: Thread) -> None:
    global _collector
    _collector = thread, monotonic()


def _collector_age() -> float | None:
    current = _collector
    if current is None or not current[0].is_alive():
        return None
    return monotonic() - current[1]


def _recent(entry: dict[str, Any] | None) -> bool:
    # A timeout also consumes the refresh window.
    return entry is not None and time() - entry["taken_at"] < FLOOR


def _refresh(key: str, lock: str) -> None:
    if not _admission.acquire(blocking=False):
        return
    try:
        if _collector_age() is not None:
            return
        token = token_hex()
        if not cache.add(lock, token, timeout=30):
            return
        try:
            # A different process may have completed after our initial cache read.
            if _recent(cache.get(key)):
                return
            # Return the request's checkout before the daemon needs the same pool.
            if connection.connection is not None and not connection.in_atomic_block and connection.get_autocommit():
                connection.close()
            try:
                sample = JobsStatus.from_snapshot(status.snapshot(timeout=DEADLINE, on_start=_track))
            except Exception as exc:
                sample = JobsStatus(findings=[type(exc).__name__])
            if cache.get(lock) == token:
                cache.set(
                    key, {"taken_at": time(), "snapshot": _projection.dump_python(sample, mode="json")}, timeout=300
                )
        finally:
            # Leave an abandoned thread's lease to expire, even if it finishes shortly afterwards.
            if _collector_age() is None and cache.get(lock) == token:
                cache.delete(lock)
    finally:
        _admission.release()


def read_status(refresh: bool) -> JobsStatus:
    """Return immediately on contention. Only the admitted request waits for the daemon thread."""
    try:
        scope = cache_key()
        lock = scope + ":lock"
        # Share admission across a rolling upgrade without ever unpickling the old projection.
        key = scope + ":sample:v3"
        entry = cache.get(key)
        if refresh and not _recent(entry):
            _refresh(key, lock)
            entry = cache.get(key)
        collecting = cache.get(lock) is not None
        sample = JobsStatus() if entry is None else _projection.validate_python(entry["snapshot"])
        if entry is not None and sample.freshness != JobsFreshness.unknown:
            age = max(0.0, time() - entry["taken_at"])
            sample.age_seconds = age
            sample.fresh_for = max(0, FLOOR - age)
            if age >= FLOOR:
                sample.freshness = JobsFreshness.stale
    except Exception as exc:
        # Cache connection failures can also include URLs and credentials.
        collecting = False
        sample = JobsStatus(findings=[type(exc).__name__])
    sample.collector_age_seconds = _collector_age()
    sample.collecting = collecting or sample.collector_age_seconds is not None
    return sample
