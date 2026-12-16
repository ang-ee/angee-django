"""Django startup for Celery workers and beat."""

from typing import Any

import django
from celery import Celery, bootsteps
from celery.concurrency.prefork import TaskPool as PreforkPool
from celery.concurrency.thread import TaskPool as ThreadPool
from celery.worker.components import Pool
from django_compose.provision import require_provisioned

from angee.jobs import drain
from angee.jobs.lanes import check_worker


def setup_django(app: Celery) -> None:
    """Finish Django startup when Celery reconstructs the worker app.

    Embedded beat closes file descriptors before loading the ORM scheduler.
    Django must release the composition lock before that happens.
    """
    django.setup()


class RequireProvisioned(bootsteps.StartStopStep):
    """Refuse an unprovisioned database during blueprint construction."""

    def __init__(self, worker: Any, **kwargs: Any) -> None:
        require_provisioned(using="default", timeout=60)
        super().__init__(worker, **kwargs)


def _pool_name(pool: type) -> str:
    if pool is PreforkPool:
        return "prefork"
    if pool is ThreadPool:
        return "threads"
    raise SystemExit(f"Unsupported Celery pool {pool.__module__}.{pool.__qualname__}. Use prefork or threads.")


class LaneCheck(bootsteps.StartStopStep):
    """Check resolved pool identity and subscriptions before any service starts."""

    def __init__(self, worker: Any, **kwargs: Any) -> None:
        check_worker(_pool_name(worker.pool_cls), worker.app.amqp.queues.consume_from)
        super().__init__(worker, **kwargs)


class DrainStep(bootsteps.StartStopStep):
    """Start after Pool and leave the drain thread running through the pool join."""

    requires = (Pool,)

    def start(self, worker: Any) -> None:
        pool = _pool_name(type(worker.pool))
        drain.start(worker.hostname, pool, in_process=pool == "threads")
