"""Execution helpers for queued bridge sync jobs."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
from typing import Any

from django.apps import apps
from django.db import OperationalError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rebac import system_context

from angee.integrate.models import Bridge
from angee.integrate.sync import SyncDispatch


class SyncAdmissionError(OperationalError):
    """Database admission failed before it could consume a queued sync's token."""


def run_bridge_sync_job(
    model_label: str,
    pk: int,
    timestamp: str | datetime | None = None,
    *,
    require_queue_token: bool = False,
) -> dict[str, Any]:
    """Run one concrete bridge sync job through the shared lock/lifecycle path."""

    now = _parse_timestamp(timestamp)
    model = _bridge_model(model_label)
    with system_context(reason="integrate.bridge_sync_job"), ExitStack() as locks:
        committed = False

        def mark_committed() -> None:
            nonlocal committed
            committed = True

        try:
            with transaction.atomic():
                if require_queue_token:
                    transaction.on_commit(mark_committed)
                bridge = model._default_manager.lock_if_supported().get(pk=pk)
                if not bridge.discovery_ready:
                    return {"ok": False, "items": 0, "skipped": True, "reason": "connection-not-ready"}
                if require_queue_token and not bridge.sync_queue_token_matches(now):
                    return {"ok": True, "items": 0, "skipped": True, "stale": True}
                acquired = locks.enter_context(bridge.sync_lock())
                if not acquired:
                    # A live session holds the lock indefinitely. Clear our own claim so
                    # stale-queue recovery does not keep enqueuing work nobody can pick up.
                    bridge.release_sync_queue(now=now)
                    return {"ok": True, "items": 0, "skipped": True}
                dispatched = bridge.sync_is_dispatched
                # Consume the token before another delivery can decline and clear it.
                if not dispatched and not bridge.mark_sync_started(now=now):
                    return {"ok": False, "items": 0, "skipped": True, "reason": "connection-not-ready"}
        except OperationalError as error:
            if not require_queue_token or committed:
                raise
            raise SyncAdmissionError("Database failure while admitting a queued bridge sync.") from error
        items = SyncDispatch.DISPATCHED if dispatched else bridge.run_started_sync()
    if items is SyncDispatch.DISPATCHED:
        return {"ok": True, "items": 0, "skipped": False, "dispatched": True}
    return {"ok": True, "items": items, "skipped": False}


def _bridge_model(model_label: str) -> type[Bridge]:
    """Resolve and validate one concrete bridge model label."""

    try:
        app_label, model_name = model_label.split(".", 1)
    except ValueError as error:
        raise ValueError(f"Invalid bridge model label: {model_label}") from error
    model = apps.get_model(app_label, model_name)
    if not issubclass(model, Bridge):
        raise ValueError(f"Model is not a bridge: {model_label}")
    return model


def _parse_timestamp(value: str | datetime | None) -> datetime:
    """Return an aware timestamp for one queued sync job."""

    if value is None:
        return timezone.now()
    if isinstance(value, datetime):
        timestamp = value
    else:
        parsed = parse_datetime(value)
        if parsed is None:
            raise ValueError(f"Invalid bridge sync timestamp: {value}")
        timestamp = parsed
    if timezone.is_naive(timestamp):
        timestamp = timezone.make_aware(timestamp, timezone.get_current_timezone())
    return timestamp


__all__ = ["SyncAdmissionError", "run_bridge_sync_job"]
