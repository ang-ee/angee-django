"""The worker panel's versioned, closed projection of in-memory Celery state."""

import os
from collections import defaultdict
from typing import Annotated, Any, Literal

from celery.concurrency.prefork import TaskPool as PreforkPool
from celery.concurrency.thread import TaskPool as ThreadPool
from celery.worker import state as worker_state
from celery.worker.control import inspect_command
from django.conf import settings
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, field_validator

from angee.jobs.lanes import LANE_KINDS, Layout, routing, valid_name

ACTIVE_LIMIT = 50


def pool_name(pool: type) -> Literal["prefork", "threads", "other"]:
    if pool is PreforkPool:
        return "prefork"
    if pool is ThreadPool:
        return "threads"
    return "other"


def _name(value: str) -> str:
    if not valid_name(value):
        raise ValueError("Invalid name")
    return value


Name = Annotated[str, AfterValidator(_name)]


class _Fields(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Counts(_Fields):
    active: NonNegativeInt
    reserved: NonNegativeInt
    scheduled: NonNegativeInt


class Active(_Fields):
    name: Name
    queue: Name
    started: float | None


class Reply(_Fields):
    """Reject partial, extended or coercible bodies before they become evidence."""

    v: Annotated[int, Field(ge=1, le=1)]
    role: Name | None
    pid: PositiveInt
    layout: Annotated[str, Field(pattern="^[a-f0-9]{12}$")] | None
    routing: dict[str, Name | Literal[""]]
    pool: Literal["prefork", "threads", "other"]
    concurrency: PositiveInt
    queues: list[Name]
    per_queue: dict[Name, Counts]
    active: Annotated[list[Active], Field(max_length=ACTIVE_LIMIT)]

    @field_validator("routing")
    @classmethod
    def all_lanes(cls, value: dict[str, str]) -> dict[str, str]:
        if value.keys() != LANE_KINDS:
            raise ValueError("Incomplete routing")
        return value


def _request_sets() -> dict[str, set[Any]]:
    """Pool threads can resize Celery's WeakSets during iteration."""
    for _ in range(3):
        try:
            active = set(worker_state.active_requests)
            return {
                "active": active,
                "reserved": set(worker_state.reserved_requests) - active,
                "scheduled": set(worker_state.scheduled_requests),
            }
        except RuntimeError:
            continue
    raise RuntimeError("Worker request sets kept changing")


@inspect_command()
def angee_jobs(state: Any) -> dict[str, Any]:
    """Summarize subscriptions and deliveries without serializing requests or queue definitions."""
    try:
        consumer = state.consumer
        layout = Layout.parse(settings.ANGEE_JOB_LAYOUT)
        counts: dict[str, dict[str, int]] = defaultdict(lambda: dict(active=0, reserved=0, scheduled=0))
        sample: list[Active] = []
        for category, requests in _request_sets().items():
            for request in requests:
                queue = (request.delivery_info or {}).get("routing_key") or "?"
                counts[queue][category] += 1
                if category == "active" and len(sample) < ACTIVE_LIMIT:
                    name = request.name if request.name in state.app.tasks else "unregistered"
                    sample.append(Active(name=name, queue=queue, started=request.time_start))
        return Reply.model_validate(
            dict(
                v=1,
                role=settings.ANGEE_JOB_ROLE or None,
                pid=os.getpid(),
                layout=layout.fingerprint if layout else None,
                routing=routing(),
                pool=pool_name(type(consumer.pool)),
                concurrency=consumer.pool.limit,
                queues=sorted(queue.name for queue in consumer.task_consumer.queues),
                per_queue=dict(counts),
                active=sample,
            )
        ).model_dump()
    except Exception as exc:
        # Otherwise pidbox logs repr(exc), which may contain an entire request.
        return {"v": 1, "error": type(exc).__name__}
