"""Celery entrypoint for the non-retrying agent chat loop."""

from celery import shared_task
from django.apps import apps

from angee.agents import sessions
from angee.agents.autoconfig import TURN_SWEEP_TASK
from angee.agents.constants import RUN_SESSION_TASK
from angee.base.locks import LockKey, task_lock


@shared_task(name=RUN_SESSION_TASK)
def run_session(session_id: int, turn_id: int | None = None) -> None:
    """Execute one pending turn through the agents session orchestrator."""

    sessions.run_next_turn(session_id, turn_id)


@shared_task(name=TURN_SWEEP_TASK)
def sweep_turns() -> dict[str, int]:
    """Recover lost claims and deliveries once per control tick."""
    with task_lock(LockKey("agents", ("sweep_turns",))) as acquired:
        return apps.get_model("agents", "AgentSession").objects.sweep_turns() if acquired else {}
