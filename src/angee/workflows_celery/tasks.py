"""Celery entrypoints that deliver workflow identifiers to their executor."""

from celery import shared_task
from celery.signals import worker_init, worker_process_init
from rebac import SubjectRef

from angee.base.locks import LockKey, task_lock
from angee.jobs.drain import on_drain
from angee.workflows.execution import executor
from angee.workflows.managers import CancellationBusy
from angee.workflows_celery.constants import (
    CANCEL_TASK,
    EXECUTE_TASK,
    TICK_TASK,
    WAKE_DECISIONS_TASK,
    WAKE_RECORDS_TASK,
    WAKE_RUN_TASK,
)
from angee.workflows_celery.delivery import CeleryScheduler


@worker_init.connect
@worker_process_init.connect
def _register_drain(**kwargs: object) -> None:
    on_drain(executor.stopping.set, dispatch_uid="workflows_celery.stopping")


@shared_task(name=EXECUTE_TASK)
def execute(step_run_id: int) -> bool:
    """Execute one ready step through its declared transaction mode."""
    return executor.execute(step_run_id, limits=CeleryScheduler().execution_limits())


@shared_task(name=WAKE_RUN_TASK)
def wake_run(run_id: int) -> int:
    """Wake target waiters after terminal settlement releases the child's lock."""
    return executor.wake_runs(run_id)


@shared_task(name=WAKE_DECISIONS_TASK)
def wake_decisions(decision_id: int) -> int:
    """Wake one answered decision's waiters after its verdict commits."""
    return executor.wake_decisions(decision_id)


@shared_task(
    name=CANCEL_TASK,
    autoretry_for=(CancellationBusy,),
    max_retries=None,
    retry_backoff=True,
    retry_backoff_max=15,
    retry_jitter=False,
)
def cancel(run_id: int, actor: str | None) -> None:
    """Retry lock contention on the original queue with the original requester."""
    executor.cancel(run_id, actor=SubjectRef.parse(actor) if actor is not None else None)


@shared_task(name=WAKE_RECORDS_TASK)
def wake_records(content_type_id: int, object_id: int) -> int:
    """Wake changed-record waiters after the source transaction releases its locks."""
    return executor.wake_records(
        content_type_id=content_type_id, object_id=object_id,
    )


@shared_task(name=TICK_TASK)
def tick() -> dict[str, int]:
    """Serialize recovery passes across workers."""
    with task_lock(LockKey("workflows", ("tick",))) as acquired:
        return executor.tick() if acquired else {}
