"""Agent lifecycle rules on instance, queryset, and cascade deletion paths."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from asgiref.sync import iscoroutinefunction
from celery.signals import worker_init, worker_process_init
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import Signal
from rebac import system_context

from angee.agents.keeper import keeper
from angee.agents.models import ACTIVE_TURN_DELETE_MESSAGE, Agent, AgentSession, AgentTurn
from angee.base.signals import (
    connect_for_models,
    publish_change,
    record_access_granted,
    record_access_revoked,
    starts_delete,
)
from angee.jobs import drain

turn_admission = Signal()
"""Ask the concrete governor model whether work bound at a generation may still start or act.

Receivers get object_id, generation and lock. They share the caller's transaction.
For claims (lock=True) hold the governor row to commit. For effects read committed
state. None abstains, only literal True admits and exceptions abort the caller.
Connect through govern_turns. At least one receiver must answer and all must agree.
"""


def govern_turns(receiver: Callable[..., bool | None], *, sender: type[models.Model], dispatch_uid: str) -> None:
    """Connect a synchronous admission receiver for the given governor model."""
    if iscoroutinefunction(receiver):
        raise TypeError("Turn admission receivers must be synchronous to share the claim's transaction.")
    turn_admission.connect(receiver, sender=sender, dispatch_uid=dispatch_uid, weak=False)


def _enable_keeper(**kwargs: object) -> None:
    keeper.enable()
    drain.on_drain(keeper.drain, dispatch_uid="agents.turn_keeper")


def connect() -> None:
    """Wire lifecycle receivers to concrete agents, sessions, and turns."""

    worker_init.connect(_enable_keeper)
    worker_process_init.connect(_enable_keeper)
    connect_for_models(
        pre_delete, refuse_agent_delete, applies=lambda model: issubclass(model, Agent),
        dispatch_uid="angee.agents.agent.delete_blocker",
    )
    connect_for_models(
        pre_delete, refuse_session_delete, applies=lambda model: issubclass(model, AgentSession),
        dispatch_uid="angee.agents.session.delete_blocker",
    )
    connect_for_models(
        pre_delete, forget_recorded_session, applies=lambda model: issubclass(model, AgentSession),
        dispatch_uid="angee.agents.session.forget_recorded",
    )
    connect_for_models(
        pre_delete, refuse_active_turn_delete, applies=lambda model: issubclass(model, AgentTurn),
        dispatch_uid="angee.agents.turn.delete_blocker",
    )
    connect_for_models(
        post_delete, deactivate_agent_service_user, applies=lambda model: issubclass(model, Agent),
        dispatch_uid="angee.agents.agent.service_user.deactivate",
    )
    for signal, action in ((record_access_granted, "grant"), (record_access_revoked, "revoke")):
        connect_for_models(
            signal, publish_session_access, applies=lambda model: issubclass(model, AgentSession),
            dispatch_uid=f"angee.agents.session.access.{action}",
        )


def publish_session_access(sender: Any, instance: AgentSession, **kwargs: Any) -> None:
    """Queue an empty session change on commit when a direct grant changes."""

    publish_change(instance, action="update", update_fields=())


def refuse_agent_delete(sender: Any, instance: Agent, *, origin: Any, **kwargs: Any) -> None:
    """Require teardown, rereading only a direct delete's potentially stale instance."""

    current = type(instance)._base_manager.filter(pk=instance.pk).first() if origin is instance else instance
    if current is None:
        return
    if blocker := current.delete_blocker():
        raise ValidationError(blocker)


def refuse_session_delete(sender: Any, instance: AgentSession, **kwargs: Any) -> None:
    """Serialize deletion with claims, checking hidden work under the session lock."""

    locked = type(instance).system_queryset(lock=("self",)).filter(pk=instance.pk).first()
    if locked is None:
        return
    turn_model = type(locked).turn_model()
    if turn_model.objects.system_context(reason="agents.session.delete").active().filter(session_id=locked.pk).exists():
        raise ValidationError(ACTIVE_TURN_DELETE_MESSAGE)


def forget_recorded_session(sender: Any, instance: AgentSession, *, origin: Any, **kwargs: Any) -> None:
    """Record a deleted import on its recorder, unless the recorder itself is being deleted."""

    model = origin.model if isinstance(origin, models.QuerySet) else type(origin)
    if instance.recorder_id is None or not (origin is None or issubclass(model, AgentSession)):
        return
    with system_context(reason="agents.recorder.forget"):
        if instance.recorder is not None:
            instance.recorder.forget_session(instance.external_id)


def refuse_active_turn_delete(sender: Any, instance: AgentTurn, *, origin: Any, **kwargs: Any) -> None:
    """Recheck direct targets in domain order. Cascades are covered by the session guard."""
    if not starts_delete(instance, origin):
        return
    current = instance.lock_for_delete()
    if current is None:
        return
    if blocker := current.delete_blocker():
        raise ValidationError(blocker)


def deactivate_agent_service_user(sender: Any, instance: Agent, **kwargs: Any) -> None:
    """Deactivate the agent's service account after every supported delete path."""

    instance.deactivate_service_user()
