"""Django startup for Celery workers and beat."""

from typing import Any

import django
from celery import Celery, bootsteps
from django_compose.provision import require_provisioned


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
