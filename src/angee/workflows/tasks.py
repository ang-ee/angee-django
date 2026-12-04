"""Historical imports for the optional workflow Celery tasks.

Celery imports this module during Django app discovery. The optional addon
registers the tasks through its own app; only an explicit legacy import here
loads those objects.
"""

from importlib import import_module
from typing import Any

_TASK_NAMES = ("cancel", "execute", "tick", "wake_decisions", "wake_records", "wake_run")
__all__ = list(_TASK_NAMES)


def __getattr__(name: str) -> Any:
    if name in _TASK_NAMES:
        return getattr(import_module("angee.workflows_celery.tasks"), name)
    raise AttributeError(name)
