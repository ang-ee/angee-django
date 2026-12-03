"""Celery delivery and identifier-only task entrypoints for workflows."""

from datetime import datetime, timedelta

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.conf import settings
from django.db import transaction
from rebac import SubjectRef, system_context

from angee.base.locks import LockKey, task_lock
from angee.jobs.enqueue import enqueue_task
from angee.jobs.timeouts import task_time_budget
from angee.workflows.execution import executor
from angee.workflows.scheduling import ExecutionLimits
from angee.workflows.transactions import isolate_failure

DELIVERY_AGE = timedelta(seconds=60)
DELIVERY_RETURN_WAIT = timedelta(milliseconds=100)
DELIVERY_BATCH_LIMIT = 1000


class CeleryScheduler:
    """Send Celery messages and recover durable READY rows at a bounded rate."""

    def execution_limits(self) -> ExecutionLimits:
        return ExecutionLimits(
            hard_limit=timedelta(seconds=settings.CELERY_TASK_TIME_LIMIT),
            io_budget=task_time_budget(),
            timeout_errors=(SoftTimeLimitExceeded,),
        )

    def dispatch(self, ready: tuple[tuple[int, datetime], ...]) -> None:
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
        """Reserve one oldest-first batch while taking the run lock before each step."""
        count = 0
        with system_context(reason="workflows.delivery.redispatch"):
            steps = executor.step_model.objects
            candidates = list(
                steps.overdue_deliveries(DELIVERY_AGE)
                .values_list("pk", "run_id", "dispatched_at")[:DELIVERY_BATCH_LIMIT]
            )
            for step_run_id, run_id, stamp in candidates:
                with isolate_failure(f"delivery recovery for step {step_run_id}"):
                    with executor.run_model.objects.lock_run(run_id, skip_locked=True) as run:
                        if run is not None and not run.is_terminal and steps.reserve_delivery(
                            step_run_id, stamp, age=DELIVERY_AGE,
                        ):
                            self._enqueue_execute(step_run_id)
                            count += 1
        return count

    @staticmethod
    def _enqueue_execute(step_run_id: int) -> None:
        enqueue_task(
            "workflows.execute", kwargs={"step_run_id": step_run_id},
            queue=settings.ANGEE_WORKFLOW_QUEUE or None, robust=True,
        )

    def wake_run(self, run_id: int) -> None:
        enqueue_task("workflows.wake_run", kwargs={"run_id": run_id}, robust=True)

    def wake_decisions(self, decision_id: int) -> None:
        enqueue_task("workflows.wake_decisions", kwargs={"decision_id": decision_id}, robust=True)

    def wake_records(self, content_type_id: int, object_id: int) -> None:
        enqueue_task(
            "workflows.wake_records", kwargs={"content_type_id": content_type_id, "object_id": object_id},
            robust=True,
        )

    def cancel(self, run_id: int, actor: str) -> None:
        enqueue_task("workflows.cancel", kwargs={"run_id": run_id, "actor": actor}, robust=True)


@shared_task(name="workflows.execute")
def execute(step_run_id: int) -> bool:
    """Execute one ready step through its declared transaction mode."""
    return executor.execute(step_run_id, limits=CeleryScheduler().execution_limits())


@shared_task(name="workflows.wake_run")
def wake_run(run_id: int) -> int:
    """Wake target waiters after terminal settlement releases the child's lock."""
    return executor.wake_runs(run_id)


@shared_task(name="workflows.wake_decisions")
def wake_decisions(decision_id: int) -> int:
    """Wake one answered decision's waiters after its verdict commits."""
    return executor.wake_decisions(decision_id)


@shared_task(name="workflows.cancel")
def cancel(run_id: int, actor: str) -> None:
    """Cancel outside the requesting transaction, retaining its permission scope."""
    model = apps.get_model("workflows", "WorkflowRun")
    run = model.system_queryset().filter(pk=run_id).first()
    if run is not None:
        model.objects.cancel(run, actor=SubjectRef.parse(actor), timeout=None)


@shared_task(name="workflows.wake_records")
def wake_records(content_type_id: int, object_id: int) -> int:
    """Wake changed-record waiters after the source transaction releases its locks."""
    return executor.wake_records(
        content_type_id=content_type_id, object_id=object_id,
    )


@shared_task(name="workflows.tick")
def tick() -> dict[str, int]:
    """Recover due rows on the shared worker, using the database clock."""
    with task_lock(LockKey("workflows", ("tick",))) as acquired:
        return executor.tick() if acquired else {}
