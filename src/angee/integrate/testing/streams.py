"""In-memory stream rows for transport-only adapter tests; DB tests use the driver."""

from collections import deque
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from django.apps import apps
from rebac import system_context

from angee.integrate.states import SyncFailure


def applied_history() -> Any:
    """Read application snapshots pinned by current or historical link states."""

    record_link = apps.get_model("integrate", "RecordLink")
    return record_link.history.filter(
        history_id__in=record_link.history.order_by()
        .values("applied_base_id")
        .union(record_link.system_queryset().order_by().values("applied_base_id"))
    )


def failure_state(failure: SyncFailure, **values: Any) -> SyncFailure:
    """Reload retained evidence, optionally seeding a test's scheduling facts."""

    owner = failure.link or failure.stream
    owner.refresh_from_db()
    if values:
        if failure.slot is None:
            link = failure.link
            assert link is not None
            state = link.outbox_last_error
            fields = ["outbox_last_error"]
            if "retry_at" in values:
                link.outbox_retry_at = values["retry_at"]
                fields.append("outbox_retry_at")
        else:
            state = owner.inbound[failure.slot]
            fields = ["inbound"]
        state.update(
            {key: value.isoformat() if isinstance(value, datetime) else value for key, value in values.items()}
        )
        with system_context(reason="fixtures.load"):
            try:
                owner.sudo(reason="fixtures.load").save(update_fields=fields)
            finally:
                owner.unsudo()
    return next(row for row in owner.failures() if row.slot == failure.slot)


class AdapterPages:
    """Consume the actual extract protocol while retaining committed test cursors."""

    def __init__(self, backend: Any, *, cursors: dict[str, dict[str, Any]] | None = None) -> None:
        self.backend = backend
        self.initial_cursors = deepcopy(cursors or {})
        self.rows: dict[str, Any] = {}
        self.pending: deque[Any] | None = None

    def next_batch(self, *, deadline: float | None = None) -> list[Any]:
        """Return the next nonempty page, committing only successful extractions."""

        if self.pending is None:
            self.rows = {
                spec.partition: SimpleNamespace(
                    key=spec.key,
                    partition=spec.partition,
                    generation=1,
                    cursor=self.initial_cursors.get(spec.partition, spec.cursor),
                    config=spec.config,
                )
                for spec in self.backend.streams(deadline=deadline)
            }
            self.pending = deque(self.rows.values())
        while self.pending:
            stream = self.pending[0]
            page = self.backend.extract(stream, 200, deadline=deadline)
            stream.cursor = page.cursor
            if page.exhausted:
                self.pending.popleft()
            if page.records:
                return list(page.records)
        self.backend.close()
        return []

    @property
    def cursors(self) -> dict[str, dict[str, Any]]:
        """Expose the independent retained cursors by partition."""

        return {**self.initial_cursors, **{key: stream.cursor for key, stream in self.rows.items()}}
