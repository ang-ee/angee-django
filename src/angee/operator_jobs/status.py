"""Request-driven collection and the console's allowlisted subset of jobs status."""

import json
from dataclasses import field, replace
from hashlib import sha256
from secrets import token_hex
from threading import Lock, Thread
from time import time
from typing import Any

import strawberry
from django.conf import settings
from django.core.cache import cache

from angee.jobs import status
from angee.jobs.celery import app
from angee.jobs.lanes import Layout, routing

DEADLINE = 8
FLOOR = 15
_admission = Lock()
_collector: Thread | None = None


def cache_key() -> str:
    """Scope evidence to one broker, database and routing generation without exposing credentials."""
    database = settings.DATABASES["default"]
    layout = Layout.parse(settings.ANGEE_JOB_LAYOUT)
    scope = [app.conf.broker_url, *(str(database.get(k, "")) for k in ("HOST", "PORT", "NAME")), str(layout), routing()]
    digest = sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    return f"angee:jobs:status:v1:{digest[:16]}"


@strawberry.type
class JobsWorker:
    role: str | None
    node: str | None
    classification: str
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
            classification=worker["classification"],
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


@strawberry.type
class JobsInflight:
    key: str
    count: int | None
    age_seconds: float | None
    seconds_to_deadline: float | None


@strawberry.type
class JobsBeat:
    name: str
    state: str
    age_seconds: float | None
    stale: bool


@strawberry.type
class JobsStatus:
    """Only this projection enters the shared cache. CLI samples and task details never cross it."""

    freshness: str = "unknown"
    collecting: bool = False
    age_seconds: float | None = None
    fresh_for: float = 0
    coverage: str = "unknown"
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
            freshness="fresh",
            coverage=("certified", "failed", "unknown")[sample["coverage"]],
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
                    key=key,
                    count=row["count"],
                    age_seconds=row.get("age_seconds"),
                    seconds_to_deadline=row.get("seconds_to_deadline"),
                )
                for key, row in sample["inflight"].items()
            ],
            beat=[
                JobsBeat(name=name, state=b["state"], age_seconds=b.get("age_seconds"), stale=b.get("stale", False))
                for name, b in sample["beat"].items()
            ],
            unacked=sample["unacked"],
        )


def _track(thread: Thread) -> None:
    global _collector
    _collector = thread


def _recent(entry: dict[str, Any] | None) -> bool:
    # A timeout also consumes the refresh window.
    return entry is not None and time() - entry["taken_at"] < FLOOR


def _refresh(key: str, lock: str) -> None:
    if not _admission.acquire(blocking=False):
        return
    try:
        if _collector is not None and _collector.is_alive():
            return
        token = token_hex()
        if not cache.add(lock, token, timeout=30):
            return
        try:
            # A different process may have completed after our initial cache read.
            if _recent(cache.get(key)):
                return
            try:
                sample = JobsStatus.from_snapshot(status.snapshot(timeout=DEADLINE, on_start=_track))
            except Exception as exc:
                sample = JobsStatus(findings=[type(exc).__name__])
            if cache.get(lock) == token:
                cache.set(key, {"taken_at": time(), "snapshot": sample}, timeout=300)
        finally:
            if cache.get(lock) == token:
                cache.delete(lock)
    finally:
        _admission.release()


def read_status(refresh: bool) -> JobsStatus:
    """Return immediately on contention. Only the admitted request waits for the daemon thread."""
    try:
        key = cache_key()
        lock = key + ":lock"
        entry = cache.get(key)
        if refresh and not _recent(entry):
            _refresh(key, lock)
            entry = cache.get(key)
        collecting = cache.get(lock) is not None
        if entry is None:
            return JobsStatus(collecting=collecting)
        sample: JobsStatus = entry["snapshot"]
        age = max(0.0, time() - entry["taken_at"])
        if sample.freshness == "unknown":
            return replace(sample, collecting=collecting)
        return replace(
            sample,
            collecting=collecting,
            age_seconds=age,
            fresh_for=max(0, FLOOR - age),
            freshness="fresh" if age < FLOOR else "stale",
        )
    except Exception as exc:
        # Cache connection failures can also include URLs and credentials.
        return JobsStatus(findings=[type(exc).__name__])
