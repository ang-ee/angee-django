"""Deployment-selected delivery and execution budgets for workflow identifiers."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string


class MissingWorkflowScheduler(ImproperlyConfigured):
    """A deployment has no selected workflow scheduler."""


@dataclass(frozen=True)
class ExecutionLimits:
    """The hard attempt ceiling, IO budget, and adapter timeout exceptions."""

    hard_limit: timedelta
    io_budget: timedelta
    timeout_errors: tuple[type[Exception], ...] = ()

    def __post_init__(self) -> None:
        if self.hard_limit <= timedelta() or not timedelta() <= self.io_budget <= self.hard_limit:
            raise ValueError("Workflow execution budgets require a positive hard limit and an IO budget within it.")


class WorkflowScheduler(Protocol):
    """Deliver committed workflow identifiers and recover missing deliveries.

    Caller transactions can invoke wake and cancel methods before they commit.
    Implementations defer those sends with robust after-commit callbacks.
    The run lock calls dispatch after commit.
    """

    def execution_limits(self) -> ExecutionLimits: ...

    def dispatch(self, ready: tuple[tuple[int, str], ...]) -> None:
        """Send the identifiers, fenced by their opaque database READY stamps."""
        ...

    def return_delivery(self, step_run_id: int) -> None: ...

    def redispatch(self) -> int: ...

    def wake_run(self, run_id: int) -> None: ...

    def wake_decisions(self, decision_id: int) -> None: ...

    def wake_records(self, content_type_id: int, object_id: int) -> None: ...

    def cancel(self, run_id: int, actor: str | None) -> None:
        """Deliver admitted cancellation; a null actor denotes trusted lifecycle cleanup."""
        ...


def get_scheduler() -> WorkflowScheduler:
    """Instantiate the one scheduler selected by this deployment."""
    path = getattr(settings, "ANGEE_WORKFLOW_SCHEDULER", None)
    if not path:
        raise MissingWorkflowScheduler("Set ANGEE_WORKFLOW_SCHEDULER to execute workflows.")
    return import_string(path)()
