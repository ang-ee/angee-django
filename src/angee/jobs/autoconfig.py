"""Settings fragments required by Angee's job seam."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypedDict

from django.conf import settings as django_settings


class _Settings(TypedDict):
    ANGEE_CONTROL_QUEUE: str
    ANGEE_WORKFLOW_QUEUE: str
    ANGEE_AGENT_QUEUE: str
    ANGEE_BULK_QUEUE: str
    ANGEE_JOB_KINDS: dict[str, str]
    ANGEE_JOB_INFLIGHT: dict[str, str]
    ANGEE_JOB_EXPLICIT_QUEUES: dict[str, str]
    ANGEE_JOB_QUEUES: str | None
    ANGEE_JOB_LAYOUT: str | None
    ANGEE_JOB_ROLE: str | None
    ANGEE_JOBS_STOP_GRACE: str | float | None
    ANGEE_JOBS_DRAIN_DELAY: float
    CELERY_TASK_ROUTES: tuple[str, ...]
    CELERY_BEAT_SCHEDULER: str
    CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP: bool
    CELERY_BROKER_TRANSPORT_OPTIONS: dict[str, float]
    CELERY_TASK_PUBLISH_RETRY_POLICY: dict[str, float]
    CELERY_TASK_IGNORE_RESULT: bool
    CELERY_TASK_SOFT_TIME_LIMIT: int
    CELERY_TASK_TIME_LIMIT: int
    CELERY_TASK_TRACK_STARTED: bool
    CELERY_TIMEZONE: str
    CELERY_WORKER_PREFETCH_MULTIPLIER: int
    CELERY_WORKER_PROC_ALIVE_TIMEOUT: float


class _BrokerSettings(TypedDict, total=False):
    CELERY_BROKER_URL: str


_BROKER_RETRY: dict[str, float] = {
    "max_retries": 1,
    "interval_start": 0,
    "interval_step": 0.2,
    "interval_max": 0.2,
}

SETTINGS: _Settings = {
    "ANGEE_CONTROL_QUEUE": "",
    "ANGEE_WORKFLOW_QUEUE": "",
    "ANGEE_AGENT_QUEUE": "",
    "ANGEE_BULK_QUEUE": "",
    "ANGEE_JOB_KINDS": {},
    "ANGEE_JOB_INFLIGHT": {},
    "ANGEE_JOB_EXPLICIT_QUEUES": {},
    "ANGEE_JOB_QUEUES": None,
    "ANGEE_JOB_LAYOUT": None,
    "ANGEE_JOB_ROLE": None,
    "ANGEE_JOBS_STOP_GRACE": None,
    "CELERY_TASK_ROUTES": ("angee.jobs.lanes.route",),
    # On turn workers allow at least another 30 seconds of supervisor grace for settlement.
    "ANGEE_JOBS_DRAIN_DELAY": 10,
    # Beat keeps its schedule in the database (django-celery-beat) while code owns
    # it: addons declare CELERY_BEAT_SCHEDULE, beat writes those entries into
    # PeriodicTask rows at startup and prunes rows no longer declared. Rows hold
    # run state and the enabled flag; see angee.jobs.scheduler.
    "CELERY_BEAT_SCHEDULER": "angee.jobs.scheduler:DatabaseScheduler",
    "CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP": True,
    # Bound Redis I/O and Kombu's initial connection attempts separately from
    # publication retries. Worker startup retains its own reconnect policy.
    "CELERY_BROKER_TRANSPORT_OPTIONS": {
        "visibility_timeout": 3600,
        "socket_connect_timeout": 1,
        "socket_timeout": 2,
        **_BROKER_RETRY,
    },
    "CELERY_TASK_PUBLISH_RETRY_POLICY": _BROKER_RETRY,
    "CELERY_TASK_IGNORE_RESULT": True,
    "CELERY_TASK_SOFT_TIME_LIMIT": 840,
    "CELERY_TASK_TIME_LIMIT": 900,
    "CELERY_TASK_TRACK_STARTED": True,
    "CELERY_TIMEZONE": "UTC",
    "CELERY_WORKER_PREFETCH_MULTIPLIER": 1,
    # A prefork child sets up Django and every addon before it reports up. Billiard
    # spawns children on macOS, where that takes seconds under load, so Celery's 4 s
    # default killed each replacement child in turn. A forked child (Linux) is up at once.
    "CELERY_WORKER_PROC_ALIVE_TIMEOUT": 30,
}
"""Django settings contributed when the framework job seam is installed."""


def control_queue(namespace: Mapping[str, Any] | None = None) -> str | None:
    """Resolve the optional recovery queue during settings composition or at delivery."""
    if namespace is not None:
        return namespace.get("ANGEE_CONTROL_QUEUE") or None
    return getattr(django_settings, "ANGEE_CONTROL_QUEUE", None) or None


def settings(namespace: Mapping[str, Any]) -> _BrokerSettings:
    """Return environment-sensitive job settings.

    The host/stack owns broker topology and supplies ``CELERY_BROKER_URL``
    through its environment or settings namespace; the framework job seam has
    no deployment-specific broker default.
    """

    result: _BrokerSettings = {}
    broker_url = namespace.get("CELERY_BROKER_URL")
    if broker_url:
        result["CELERY_BROKER_URL"] = str(broker_url)
    return result
