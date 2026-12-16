"""Django startup for Celery workers and beat."""

from typing import Any

import django
from celery import Celery, bootsteps, concurrency
from celery.concurrency.prefork import TaskPool as PreforkPool
from celery.worker.components import Pool
from django_compose.provision import require_provisioned

from angee.jobs import drain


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


class DrainStep(bootsteps.StartStopStep):
    """Start after Pool and leave the drain thread running through the pool join."""

    requires = (Pool,)

    def start(self, worker: Any) -> None:
        pool = type(worker.pool)
        target = f"{pool.__module__}:{pool.__qualname__}"
        kind = next((name for name, path in concurrency.ALIASES.items() if path == target), pool.__name__)
        drain.start(worker.hostname, kind, in_process=not isinstance(worker.pool, PreforkPool))
