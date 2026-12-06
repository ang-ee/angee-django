"""A recording scheduler for tests that drive the real executor without a broker."""

from datetime import timedelta
from typing import ClassVar

from django.db import transaction

from angee.workflows.scheduling import ExecutionLimits


class FakeScheduler:
    """Select by dotted path and inspect its committed identifier deliveries."""

    limits = ExecutionLimits(timedelta(minutes=15), timedelta(minutes=13), (TimeoutError,))
    deliveries: ClassVar[list[tuple[str, tuple[int | str | None, ...]]]] = []

    def execution_limits(self) -> ExecutionLimits:
        return self.limits

    def dispatch(self, ready: tuple[tuple[int, str], ...]) -> None:
        for step_run_id, _stamp in ready:
            self._deliver("execute", step_run_id)

    def return_delivery(self, step_run_id: int) -> None:
        self._deliver("return_delivery", step_run_id)

    def redispatch(self) -> int:
        return 0

    def wake_run(self, run_id: int) -> None:
        self._deliver("wake_run", run_id)

    def wake_decisions(self, decision_id: int) -> None:
        self._deliver("wake_decisions", decision_id)

    def wake_records(self, content_type_id: int, object_id: int) -> None:
        self._deliver("wake_records", content_type_id, object_id)

    def cancel(self, run_id: int, actor: str | None) -> None:
        self._deliver("cancel", run_id, actor)

    def _deliver(self, name: str, *identifiers: int | str | None) -> None:
        transaction.on_commit(lambda: self.deliveries.append((name, identifiers)), robust=True)
