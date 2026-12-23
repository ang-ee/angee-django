"""Native Celery application for Angee jobs.

Provenance owns the sole ``ANGEE_CELERY_TASK_CLASS`` scalar default; jobs falls back to Celery's native DjangoTask.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from celery import Celery
from celery.signals import worker_init
from django.conf import settings

from angee.jobs import drain
from angee.jobs.bootsteps import DrainStep, LaneCheck, RequireProvisioned

if TYPE_CHECKING:
    from celery.worker import WorkController

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")


app = Celery("angee", task_cls=getattr(settings, "ANGEE_CELERY_TASK_CLASS", "celery.contrib.django.task:DjangoTask"))
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

# __init__ gates the entire blueprint; start-order dependencies cannot provide that guarantee.
app.steps["worker"].update({RequireProvisioned, LaneCheck, DrainStep})


@worker_init.connect
def _prepare_spawn(sender: WorkController, **kwargs: object) -> None:
    """Prepare this worker's children before any blueprint step starts."""
    if sender.app is not app:
        return
    drain.prepare()
    # Use the project directory Celery's Django fixup adds to sys.path. Otherwise
    # billiard's legacy layout probe reads __file__ on a namespace package.
    os.environ.setdefault("DJANGO_PROJECT_DIR", os.getcwd())
    # Run after Celery's built-in fixups when it rebuilds the app in a child.
    fixup = "angee.jobs.bootsteps:setup_django"
    if fixup not in app.fixups:
        app.fixups = [*app.fixups, fixup]
