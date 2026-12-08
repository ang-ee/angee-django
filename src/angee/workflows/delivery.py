"""Historical imports for the optional workflow Celery delivery addon."""

from importlib import import_module
from typing import Any

from angee.workflows import tasks

_SCHEDULER_NAME = "CeleryScheduler"
__all__ = [_SCHEDULER_NAME, *tasks.__all__]


def __getattr__(name: str) -> Any:
    if name == _SCHEDULER_NAME:
        return import_module("angee.workflows_celery.delivery").CeleryScheduler
    if name in tasks.__all__:
        return getattr(tasks, name)
    raise AttributeError(name)
