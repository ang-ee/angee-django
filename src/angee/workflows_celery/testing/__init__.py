"""Capture committed Celery envelopes and replay their workflow wake task."""

from collections.abc import Sequence
from typing import Any

from angee.jobs.testing import capture_task_sends as capture_tasks
from angee.workflows_celery.tasks import wake_decisions

__all__ = ["capture_tasks", "deliver_decision_wakes", "record_deliveries"]


def deliver_decision_wakes(sent: Sequence[tuple[str, dict[str, Any]]], decision_id: int) -> list[int]:
    """Replay captured decision-wake sends through the actual Celery task."""
    return [
        wake_decisions.apply(kwargs=envelope["kwargs"], throw=True).get()
        for name, envelope in sent
        if name == "workflows.wake_decisions" and envelope["kwargs"].get("decision_id") == decision_id
    ]


def record_deliveries(sent):
    """Expose envelopes for record wakes on the Celery transport."""
    return [envelope["kwargs"] for name, envelope in sent if name == "workflows.wake_records"]
