"""Celery transport for committed workflow identifiers."""

import logging
from datetime import timedelta

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import transaction
from rebac import system_context

from angee.jobs.autoconfig import control_queue
from angee.jobs.enqueue import enqueue_task
from angee.jobs.timeouts import task_time_budget
from angee.workflows.execution import executor
from angee.workflows.scheduling import ExecutionLimits
from angee.workflows.transactions import RECOVERY_LOCK_TIMEOUT, atomic_with_lock_timeout, isolate_failure
from angee.workflows_celery.constants import (
    CANCEL_TASK,
    EXECUTE_TASK,
    WAKE_DECISIONS_TASK,
    WAKE_RECORDS_TASK,
    WAKE_RUN_TASK,
)

logger = logging.getLogger(__name__)
DELIVERY_AGE = timedelta(seconds=60)
DELIVERY_RETURN_WAIT = timedelta(milliseconds=100)
DELIVERY_BATCH_LIMIT = 25


def workflow_queue() -> str | None:
    """The optional execution and wake queue, falling back to Celery's default."""
    return getattr(settings, "ANGEE_WORKFLOW_QUEUE", None) or None


class CeleryScheduler:
    """Send Celery messages and recover durable READY rows at a bounded rate."""

    def execution_limits(self) -> ExecutionLimits:
        return ExecutionLimits(
            hard_limit=timedelta(seconds=settings.CELERY_TASK_TIME_LIMIT),
            io_budget=task_time_budget(),
            timeout_errors=(SoftTimeLimitExceeded,),
        )

    def dispatch(self, ready: tuple[tuple[int, str], ...]) -> None:
        """Reserve each READY stamp once, without renewing it on initial delivery."""
        with transaction.atomic(), system_context(reason="workflows.delivery.dispatch"):
            for step_run_id, stamp in ready:
                if executor.step_model.objects.reserve_delivery(step_run_id, stamp):
                    self._enqueue_execute(step_run_id)

    def return_delivery(self, step_run_id: int) -> None:
        """Give the lock owner a replacement opportunity for a consumed copy."""
        with system_context(reason="workflows.delivery.return_delivery"):
            executor.step_model.objects.return_delivery(step_run_id, wait=DELIVERY_RETURN_WAIT)

    def redispatch(self) -> int:
        """Reserve the oldest available deliveries under run then step locks."""
        count = 0
        with atomic_with_lock_timeout(RECOVERY_LOCK_TIMEOUT), system_context(reason="workflows.delivery.redispatch"):
            steps = executor.step_model.objects
            batch = steps.overdue_deliveries(DELIVERY_AGE, limit=DELIVERY_BATCH_LIMIT)
            for step_run_id, stamp in batch:
                with isolate_failure(f"delivery recovery for step {step_run_id}"):
                    if steps.reserve_delivery(step_run_id, stamp, age=DELIVERY_AGE):
                        self._enqueue_execute(step_run_id)
                        count += 1
            if len(batch) == DELIVERY_BATCH_LIMIT:
                logger.info(
                    "Workflow redispatch cap %s reached, %s overdue deliveries left.",
                    DELIVERY_BATCH_LIMIT,
                    steps.ready_for_delivery(age=DELIVERY_AGE).count(),
                )
        return count

    @staticmethod
    def _enqueue_execute(step_run_id: int) -> None:
        enqueue_task(EXECUTE_TASK, kwargs={"step_run_id": step_run_id}, queue=workflow_queue(), robust=True)

    def wake_run(self, run_id: int) -> None:
        enqueue_task(WAKE_RUN_TASK, kwargs={"run_id": run_id}, queue=workflow_queue(), robust=True)

    def wake_decisions(self, decision_id: int) -> None:
        enqueue_task(WAKE_DECISIONS_TASK, kwargs={"decision_id": decision_id}, queue=workflow_queue(), robust=True)

    def wake_records(self, content_type_id: int, object_id: int) -> None:
        enqueue_task(
            WAKE_RECORDS_TASK, kwargs={"content_type_id": content_type_id, "object_id": object_id},
            queue=workflow_queue(), robust=True,
        )

    def cancel(self, run_id: int, actor: str | None) -> None:
        enqueue_task(CANCEL_TASK, kwargs={"run_id": run_id, "actor": actor}, queue=control_queue(), robust=True)
