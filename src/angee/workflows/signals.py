"""Workflow lifecycle receivers and transactional run cleanup."""

import logging
from collections.abc import Callable
from functools import partial, wraps
from typing import Any

from asgiref.sync import iscoroutinefunction
from django.apps import apps
from django.db import transaction
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import Signal
from rebac import system_context
from rebac.resources import model_resource_type

from angee.base.signals import connect_for_models
from angee.decisions.signals import decision_answered
from angee.workflows.scheduling import MissingWorkflowScheduler, get_scheduler
from angee.workflows.transactions import is_lock_timeout

logger = logging.getLogger(__name__)


def wake_decision(sender: Any, *, decision: Any, **kwargs: Any) -> None:
    """Schedule a wake that can reach waiters admitted concurrently with the verdict."""
    try:
        scheduler = get_scheduler()
    except MissingWorkflowScheduler:
        steps = apps.get_model("workflows", "StepRun").system_queryset().using(decision._state.db)
        if steps.in_active_runs().answered_decisions(decision_id=decision.pk).exists():
            raise
    else:
        scheduler.wake_decisions(decision.pk)


def deactivate_workflow_principal(sender: Any, *, instance: Any, **kwargs: Any) -> None:
    """Deactivate the linked user after any workflow deletion path."""

    instance.deactivate_service_user()


def revoke_deleted_trigger_grants(sender: Any, *, instance: Any, **kwargs: Any) -> None:
    """Release a trigger's tuples on instance and queryset deletion alike."""

    sender.objects.lock_grants(instance.workflow_id)
    sender.objects.reconcile_grants(instance, ())


def stop_deleted_record_runs(sender: Any, *, instance: Any, **kwargs: Any) -> None:
    """Deletion leaves retained identities, but no run continues asking about them."""

    model = apps.get_model("workflows", "WorkflowRun")
    with system_context(reason="workflows.deleted_record"):
        for run in model.objects.working_on(instance):
            run.cancel_on_commit(None)


def connect() -> None:
    """Connect each lifecycle receiver only to the models it concerns."""

    decision_answered.connect(wake_decision, dispatch_uid="workflows.decision_answered")
    connect_for_models(
        pre_delete,
        stop_deleted_record_runs,
        applies=lambda model: model._meta.app_label not in {"workflows", "decisions"}
        and bool(model_resource_type(model)),
        dispatch_uid="workflows.deleted_record",
    )
    post_delete.connect(
        deactivate_workflow_principal, sender=apps.get_model("workflows", "Workflow"),
        dispatch_uid="workflows.service_user.deactivate",
    )
    pre_delete.connect(
        revoke_deleted_trigger_grants, sender=apps.get_model("workflows", "Trigger"),
        dispatch_uid="workflows.trigger_grants.revoke",
    )


def isolated_run_cleanup[**P, R](receiver: Callable[P, R]) -> Callable[P, R | Exception]:
    """Wrap a synchronous cleanup receiver in its own savepoint before connecting it."""
    if iscoroutinefunction(receiver):
        raise TypeError("Run cleanup receivers must be synchronous to share the terminal transaction.")

    @wraps(receiver)
    def receive(*args: P.args, **kwargs: P.kwargs) -> R | Exception:
        try:
            with transaction.atomic():
                return receiver(*args, **kwargs)
        except Exception as error:
            if not is_lock_timeout(error):
                logger.exception("Workflow cleanup receiver %r failed.", receiver)
            return error

    return receive


run_lock_scope = Signal()
"""Enter addon contexts on the outermost run lock's ExitStack (contexts).

They exit after all nested work and run_stopping receivers, before commit,
and receive the exception on failure. Keep one outermost scope per transaction.
"""


run_stopping = Signal()
"""Release run-owned resources once on each transition from open to terminal.

Dispatch uses ``send_robust`` inside a savepoint owned by the terminal writer.
A lock timeout rolls back the terminal transition so a retry can release all
resources together. Decorate every receiver with ``isolated_run_cleanup``
before connecting through Django's public Signal API. Receivers perform
synchronous, database-only, idempotent cleanup in the terminal writer's
transaction. Other failures roll back only the affected receiver's savepoint.
The decorator logs the failure and lets later receivers finish. An undecorated
receiver that leaves the transaction unusable rolls back every receiver's
cleanup, still without blocking the terminal write.
Receivers needing other addons' locks register their work with a run_lock_scope
context for ordered release. Retried runs can reach another terminal transition.
The run instance may still carry its previous status. Deferred cancellation
performs cleanup when the executor acquires the run locks.
"""


run_state_changed = Signal()
"""Wake consumers after a run is admitted or its native status changes.

Receivers get the run id, previous status and new status. These are transition
facts, not a readiness or permission proof. Receivers read current committed
work under their own scope. Rollback discards the wake.
"""


def notify_run_state_after_commit(
    sender: type, *, run_id: int, previous_status: str | None, status: str, using: str | None,
) -> None:
    """Publish immutable transition facts after the write's outer transaction commits."""
    transaction.on_commit(
        partial(run_state_changed.send_robust, sender=sender, run_id=run_id,
                previous_status=previous_status, status=status),
        using=using, robust=True,
    )
