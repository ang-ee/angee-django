"""Celery task wrappers for integrate bridge schedulers and live sessions."""

from __future__ import annotations

import logging
import threading
from typing import Any

from celery import shared_task
from django.apps import apps
from rebac import system_context

from angee.base.locks import task_locks_are_cross_process
from angee.integrate import scheduler
from angee.integrate.constants import (
    DISCOVERY_TASK,
    DISCOVERY_TASK_EXPIRES,
    ENSURE_SESSIONS_TASK,
    RUN_SESSION_TASK,
    SYNC_BRIDGE_TASK,
)
from angee.integrate.models import Bridge
from angee.integrate.registry import models_with
from angee.integrate.session_runner import run_bridge_session_job
from angee.integrate.sync_runner import run_bridge_sync_job
from angee.jobs.drain import on_shutdown_requested
from angee.jobs.scheduler import periodic_now

logger = logging.getLogger(__name__)

_shutdown = threading.Event()
"""Set on worker shutdown so every live session exits within one wake."""
on_shutdown_requested(_shutdown.set, dispatch_uid="integrate.live.shutdown")


@shared_task(name=DISCOVERY_TASK, expires=DISCOVERY_TASK_EXPIRES)
def discover_connection(integration_pk: int, credential_pk: int | None, generation: int) -> dict[str, Any]:
    """Dispatch connection discovery through its integration owner."""

    with system_context(reason="integrate.connection.discovery"):
        model = apps.get_model("integrate", "Integration")
        integration = model.objects.filter(pk=integration_pk).first()
        if integration is None:
            return {"ok": False, "reason": "missing"}
        return integration.run_discovery(credential_pk=credential_pk, generation=generation)


@shared_task(
    name=SYNC_BRIDGE_TASK,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def sync_bridge_now(model_label: str, pk: int, timestamp: str | None = None) -> dict[str, Any]:
    """Run one queued bridge sync task."""

    return run_bridge_sync_job(model_label, pk, timestamp, require_queue_token=True)


@shared_task(
    name="integrate.sync_due_bridges",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def sync_due_bridges(timestamp: int | None = None) -> None:
    """Queue every bridge row whose ``next_sync_at`` is due."""

    del timestamp
    for step in (scheduler.enqueue_pending_discoveries, scheduler.enqueue_due_bridges):
        try:
            step()
        except Exception:  # noqa: BLE001 — independent scheduler steps must all run.
            logger.exception("Integration scheduler step %s failed.", step.__name__)


@shared_task(name=RUN_SESSION_TASK)
def run_bridge_session(model_label: str, pk: Any) -> dict[str, Any]:
    """Run on the dedicated threads queue, where shutdown is cooperative."""

    return run_bridge_session_job(model_label, pk, stop_event=_shutdown)


@shared_task(name=ENSURE_SESSIONS_TASK)
def ensure_bridge_sessions(timestamp: int | None = None) -> dict[str, Any]:
    """Reconcile every healthy connected live-capable bridge to a running session.

    ``IntegrationQuerySet.live_session_candidates`` owns selection, including the
    ``live_retry_at`` deferral after a transient failure; each candidate's
    ``Bridge.reconcile_live_session`` dispatches a missing session.
    """

    now = periodic_now(timestamp)
    dispatched = 0
    starved_by_queue: dict[str, int] = {}
    cross_process = task_locks_are_cross_process()
    with system_context(reason="integrate.ensure_bridge_sessions"):
        for model in models_with(base=Bridge):
            for bridge in model._default_manager.live_session_candidates(now=now):
                queue = bridge.reconcile_live_session(cross_process=cross_process)
                if queue is None:
                    continue
                dispatched += 1
                if queue:
                    starved_by_queue[queue] = starved_by_queue.get(queue, 0) + 1
    for queue, count in sorted(starved_by_queue.items()):
        logger.warning(
            "%s live-desired bridge(s) show an active stage with no running session - "
            "is the dedicated '%s' queue worker up and unsaturated?",
            count,
            queue,
        )
    return {"ok": True, "dispatched": dispatched}
