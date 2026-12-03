"""Give every task the evaluator scope a request has."""

from __future__ import annotations

from typing import Any

from celery.signals import task_postrun, task_prerun

from angee.base.permissions import ensure_evaluator_scope

_SCOPE = "angee_evaluator_scope"
"""Where a running task's request keeps the scope its prerun opened."""


def open_evaluator_scope(task: Any = None, **facts: Any) -> None:
    """Open the task's evaluator scope before its body runs; a scope already current is kept.

    A task is one unit of work, as a request is: its permission reads share
    what the scope decided and its pinned policy. A task that walks many
    records or readers still opens REBAC's own fresh ``evaluator_scope()`` for
    each, since a scope keeps what it decided until it ends.
    """

    del facts
    scope = ensure_evaluator_scope()
    scope.__enter__()
    setattr(task.request, _SCOPE, scope)


def close_evaluator_scope(task: Any = None, **facts: Any) -> None:
    """Close the scope the task's prerun opened, whether its body returned or raised."""

    del facts
    scope = vars(task.request).pop(_SCOPE, None)
    if scope is not None:
        scope.__exit__(None, None, None)


def connect() -> None:
    """Receive Celery's native signals around every task body, eager ones included."""

    task_prerun.connect(open_evaluator_scope, dispatch_uid="jobs.evaluator_scope.open")
    task_postrun.connect(close_evaluator_scope, dispatch_uid="jobs.evaluator_scope.close")
