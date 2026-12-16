"""Pure scheduler logic for due integration bridges."""

from __future__ import annotations

from datetime import datetime, timedelta

from django.apps import apps
from django.db import connection, transaction
from django.utils import timezone
from rebac import system_context

from angee.integrate.constants import DISCOVERY_TASK, DISCOVERY_TASK_EXPIRES
from angee.integrate.models import Bridge
from angee.integrate.registry import models_with
from angee.jobs import drain
from angee.jobs.enqueue import enqueue_task

_QUEUED_RECOVERY_SECONDS = 300


def stale_cutoff(now: datetime) -> datetime:
    """Oldest age threshold for replay of an unowned bridge delivery."""
    return now - timedelta(seconds=_QUEUED_RECOVERY_SECONDS)


def enqueue_pending_discoveries(*, now: datetime | None = None) -> int:
    """Redispatch due discovery after broker loss, worker exit, or provider throttling."""

    enqueued = 0
    with system_context(reason="integrate.scheduler.discoveries"):
        model = apps.get_model("integrate", "Integration")
        rows = model.objects.pending_discoveries(now=now or timezone.now()).values_list(
            "pk", "credential_id", "discovery_generation"
        )
        for pk, credential_pk, generation in rows:
            if drain.draining():
                break
            enqueue_task(
                DISCOVERY_TASK,
                kwargs={"integration_pk": pk, "credential_pk": credential_pk, "generation": generation},
                expires=DISCOVERY_TASK_EXPIRES,
                robust=True,
            )
            enqueued += 1
    return enqueued


def enqueue_due_bridges(*, now: datetime | None = None) -> dict[str, int]:
    """Claim and enqueue due bridges from autocommit, recovering send failures.

    The per-bridge transaction must commit before sending so a synchronous broker
    failure can reset its queue token here. An enclosing transaction would defer
    that failure beyond this recovery boundary.
    """

    if connection.in_atomic_block:
        raise RuntimeError("enqueue_due_bridges requires autocommit.")

    timestamp = now or timezone.now()
    stale_before = stale_cutoff(timestamp)
    enqueued = 0
    skipped = 0

    with system_context(reason="integrate.scheduler"):
        for model in models_with(base=Bridge):
            if drain.draining():
                break
            due = model._default_manager.of_concrete_type().due_for_enqueue(
                timestamp=timestamp, stale_before=stale_before
            )
            for pk in due.order_by("pk").values_list("pk", flat=True):
                if drain.draining():
                    break
                with transaction.atomic():
                    bridge = due.lock_if_supported(skip_locked=True).filter(pk=pk).first()
                    if bridge is None or (occurrence := bridge.admit_due_sync(now=timestamp)) is None:
                        skipped += 1
                        continue
                try:
                    bridge.request_sync(now=occurrence, persist=False)
                except Exception:
                    # Only a fresh admission can be reset. A failed resend leaves older copies valid.
                    if occurrence != timestamp:
                        raise
                    with transaction.atomic():
                        reset = model._default_manager.lock_if_supported().filter(pk=pk).first()
                        if reset is not None and reset.sync_queue_token_matches(timestamp):
                            reset.reset_sync_queue(now=timestamp)
                    raise
                enqueued += 1

    return {"enqueued": enqueued, "skipped": skipped}
