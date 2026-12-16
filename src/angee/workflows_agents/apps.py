"""Bind agent work to workflow runs and release conversations in one session order."""

import logging
from collections.abc import Collection, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from django.apps import AppConfig, apps
from rebac import system_context

from angee.base.transactions import (
    DEADLOCK_DETECTED,
    RECOVERY_LOCK_TIMEOUT,
    atomic_with_lock_timeout,
    is_lock_timeout,
    sqlstate,
)

logger = logging.getLogger(__name__)


def admit_workflow_turn(sender: Any, *, object_id: int, generation: int, lock: bool, **kwargs: Any) -> bool:
    """A turn can start or act only if its run has never ended since posting it."""
    with system_context(reason="workflows_agents.turn_admission"):
        return sender.objects.admits(object_id, generation, lock=lock)


@dataclass
class _Releases:
    """Each run contributes its terminal generation, created sessions and created turns."""

    runs: dict[int, tuple[int, frozenset[int], frozenset[int]]] = field(default_factory=dict)
    turns: set[int] = field(default_factory=set)


_releases: ContextVar[_Releases | None] = ContextVar("workflows_agents_releases", default=None)


def _apply(releases: _Releases) -> None:
    """Ignore rolled-back endings and release the whole surviving selection in one savepoint."""
    if not (releases.runs or releases.turns):
        return
    try:
        with atomic_with_lock_timeout(RECOVERY_LOCK_TIMEOUT), system_context(reason="workflows_agents.run_stopping"):
            runs = apps.get_model("workflows", "WorkflowRun")._base_manager
            current = dict(runs.filter(pk__in=releases.runs).values_list("pk", "generation"))
            close: set[int] = set()
            stop = set(releases.turns)
            for run_id, (generation, sessions, turns) in releases.runs.items():
                # Discard removed the run. A rolled-back terminal write left an older generation.
                if current.get(run_id, generation) == generation:
                    close.update(sessions)
                    stop.update(turns)
            if close or stop:
                apps.get_model("agents", "AgentSession").objects.release(close=close, stop=stop)
    except Exception as error:
        if is_lock_timeout(error):
            raise
        if sqlstate(error) == DEADLOCK_DETECTED:
            logger.exception("Workflow conversation release lock-order violation.")
            raise
        logger.exception("Workflow conversation release failed.")


@contextmanager
def conversations_released() -> Iterator[None]:
    """Apply registered releases on successful scope exit before the run locks commit."""
    releases = _Releases()
    token = _releases.set(releases)
    try:
        yield
    finally:
        _releases.reset(token)
    _apply(releases)


def collect_conversations(sender: Any, *, contexts: ExitStack, **kwargs: Any) -> None:
    """Share one release across the whole run-lock scope."""
    contexts.enter_context(conversations_released())


def release_turns(*, stop: Collection[int]) -> None:
    """Register settlement stops with the current release, or stop immediately outside a run lock."""
    releases = _releases.get()
    if releases is None:
        _apply(_Releases(turns=set(stop)))
    else:
        releases.turns.update(stop)


def close_run_conversations(sender: Any, *, run: Any, **kwargs: Any) -> None:
    """Register created sessions and turns before discard can delete their records."""
    records = apps.get_model("workflows", "StepRecord")
    types = apps.get_model("contenttypes", "ContentType").objects
    with system_context(reason="workflows_agents.run_stopping"):
        created = records.system_queryset().filter(run=run, operation="created")

        def owned(model: str) -> frozenset[int]:
            content_type = types.get_for_model(apps.get_model("agents", model))
            return frozenset(created.filter(content_type=content_type).values_list("object_id", flat=True))

        generation = sender._base_manager.values_list("generation", flat=True).get(pk=run.pk)
        entry = generation, owned("AgentSession"), owned("AgentTurn")
        releases = _releases.get()
        if releases is None:
            _apply(_Releases(runs={run.pk: entry}))
        else:
            releases.runs[run.pk] = entry


class WorkflowsAgentsConfig(AppConfig):
    """Attach workflow admission and cleanup after composition."""

    name = "angee.workflows_agents"
    verbose_name = "Agents"
    default = True

    def ready(self) -> None:
        """Connect once after autoconfiguration and concrete model registration."""
        from angee.agents.signals import govern_turns
        from angee.workflows.signals import isolated_run_cleanup, run_lock_scope, run_stopping

        govern_turns(
            admit_workflow_turn,
            sender=apps.get_model("workflows", "WorkflowRun"),
            dispatch_uid="workflows_agents.turn_admission",
        )
        run_lock_scope.connect(collect_conversations, dispatch_uid="workflows_agents.run_lock_scope")
        run_stopping.connect(
            isolated_run_cleanup(close_run_conversations),
            dispatch_uid="workflows_agents.run_stopping",
            weak=False,
        )
