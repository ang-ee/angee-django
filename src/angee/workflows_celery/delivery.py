"""Celery transport for committed workflow identifiers."""

import logging
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from datetime import timedelta

from celery.exceptions import SoftTimeLimitExceeded
from celery.utils.functional import LRUCache
from django.apps import apps
from django.conf import settings
from django.db import transaction
from rebac import system_context

from angee.jobs.enqueue import enqueue_task
from angee.jobs.kinds import JobKind
from angee.jobs.lanes import queue_for
from angee.jobs.timeouts import task_time_budget
from angee.workflows.definition import Definition
from angee.workflows.execution import executor
from angee.workflows.scheduling import ExecutionLimits
from angee.workflows.steps import Workload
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


@dataclass
class _VersionWorkloads:
    """Resolve only requested nodes, remembering failures alongside successful lookups."""

    version_id: int
    definition: Definition | None = None
    reason: str = "missing version"
    nodes: dict[str, Workload] = field(default_factory=dict)

    @classmethod
    def for_batch(cls, version_ids: set[int]) -> dict[int, _VersionWorkloads]:
        """Hold all entries for this batch even if it exceeds the process cache."""
        versions = {pk: entry for pk in version_ids if (entry := _versions.get(pk)) is not None}
        if missing := version_ids - versions.keys():
            model = apps.get_model("workflows", "WorkflowVersion")
            for snapshot in model.objects.filter(pk__in=missing).only("document"):
                try:
                    entry = cls(snapshot.pk, snapshot.definition)
                except Exception as error:
                    entry = cls(snapshot.pk, reason=type(error).__name__)
                versions[snapshot.pk] = _versions[snapshot.pk] = entry
            # Only a returned snapshot is immutable. Retry absent versions next batch.
            for pk in missing - versions.keys():
                versions[pk] = cls(pk)
        return versions

    def workload(self, node: str) -> Workload:
        if node in self.nodes:
            return self.nodes[node]
        if self.definition is None:
            reason = self.reason
        else:
            try:
                self.nodes[node] = self.definition.step(node).workload
                return self.nodes[node]
            except Exception as error:
                reason = type(error).__name__
        logger.warning(
            "Cannot classify workflow version %s node %s (%s). Using the workflow lane.",
            self.version_id,
            node,
            reason,
        )
        self.nodes[node] = Workload.STANDARD
        return Workload.STANDARD


# Scheduler instances are short-lived. Keep immutable versions across batches, never deployment queue names.
_versions: MutableMapping[int, _VersionWorkloads] = LRUCache(limit=128)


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
            queues = self._bulk_queues(ready)
            for step_run_id, stamp in ready:
                if executor.step_model.objects.reserve_delivery(step_run_id, stamp):
                    self._enqueue_execute(step_run_id, queues.get(step_run_id))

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
            queues = self._bulk_queues(batch)
            for step_run_id, stamp in batch:
                with isolate_failure(f"delivery recovery for step {step_run_id}"):
                    if steps.reserve_delivery(step_run_id, stamp, age=DELIVERY_AGE):
                        self._enqueue_execute(step_run_id, queues.get(step_run_id))
                        count += 1
            if len(batch) == DELIVERY_BATCH_LIMIT:
                logger.info(
                    "Workflow redispatch cap %s reached, %s overdue deliveries left.",
                    DELIVERY_BATCH_LIMIT,
                    steps.ready_for_delivery(age=DELIVERY_AGE).count(),
                )
        return count

    @staticmethod
    def _bulk_queues(batch: tuple[tuple[int, str], ...]) -> dict[int, str]:
        """Override the workflow route only for steps on a distinct bulk lane."""
        bulk = queue_for(JobKind.BULK)
        if not batch or bulk is None or bulk == queue_for(JobKind.WORKFLOW):
            return {}
        try:
            # Roll back failed reads before reserving deliveries in the caller's transaction.
            with transaction.atomic():
                steps = executor.step_model.objects.filter(pk__in=(pk for pk, _ in batch)).order_by()
                rows = steps.values_list("pk", "node_key", "run__version_id")
                versions = _VersionWorkloads.for_batch({version for _, _, version in rows})
            return {pk: bulk for pk, node, version in rows if versions[version].workload(node) is Workload.BULK}
        except Exception:
            logger.exception("Workflow step classification failed. Sending the batch to the workflow lane.")
            return {}

    @staticmethod
    def _enqueue_execute(step_run_id: int, queue: str | None) -> None:
        enqueue_task(EXECUTE_TASK, kwargs={"step_run_id": step_run_id}, queue=queue, robust=True)

    def wake_run(self, run_id: int) -> None:
        enqueue_task(WAKE_RUN_TASK, kwargs={"run_id": run_id}, robust=True)

    def wake_decisions(self, decision_id: int) -> None:
        enqueue_task(WAKE_DECISIONS_TASK, kwargs={"decision_id": decision_id}, robust=True)

    def wake_records(self, content_type_id: int, object_id: int) -> None:
        enqueue_task(
            WAKE_RECORDS_TASK,
            kwargs={"content_type_id": content_type_id, "object_id": object_id},
            robust=True,
        )

    def cancel(self, run_id: int, actor: str | None) -> None:
        enqueue_task(CANCEL_TASK, kwargs={"run_id": run_id, "actor": actor}, robust=True)
