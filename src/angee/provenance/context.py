"""Logical write attribution for native Django capture entrypoints."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime
from threading import RLock
from types import TracebackType
from typing import Any, ClassVar, Protocol, cast

from asgiref.sync import sync_to_async
from django.apps import apps
from django.conf import settings
from django.db import connection, models, transaction
from django.db.models.base import ModelState
from django.utils import timezone

logger = logging.getLogger(__name__)

REQUIRED_MESSAGE = "A captured write requires an open changeset."

type _IndependentWrite = Callable[[Callable[[bool], None]], None]


class ChangesetRequired(Exception):
    """A captured write has no logical attribution boundary."""


def changeset_model_label() -> str:
    """Return the swappable storage label; empty when attribution storage is disabled."""

    return settings.ANGEE_CHANGESET_MODEL


def changeset_model() -> type[models.Model]:
    """Return the configured concrete changeset model."""

    return cast(type[models.Model], apps.get_model(changeset_model_label()))


class ChangesetLike(Protocol):
    """Storage contract supplied by ANGEE_CHANGESET_MODEL."""

    required_context_error: ClassVar[type[Exception]]

    @classmethod
    def context_required(cls) -> bool: ...

    @classmethod
    def ambient_attribution(cls) -> tuple[str, str]: ...

    @property
    def pk(self) -> object: ...

    def _set_pk_val(self, value: None) -> None: ...

    actor_ref: str
    change_reason: str
    touched: list[str]
    counts: dict[str, int]
    created_row: models.Model | None
    origin: models.Model | None
    _state: ModelState

    def save(self, *, force_insert: bool = False, using: str | None = None) -> None: ...

    def close(self, outcome: str) -> None: ...

    def record_created(self, row: models.Model) -> None: ...

    def history_user(self) -> models.Model | None: ...


@dataclass
class _ChangesetRow:
    """The stored changeset of one writing thread and actor, touched only by that thread."""

    instance: ChangesetLike
    attributed: bool = False
    persisted: bool = False
    independent: bool = False
    pending_commit: Callable[[], None] | None = None

    def pending(self) -> bool:
        """Django drops this marker when the insert's managed savepoint rolls back."""
        return self.pending_commit is not None and any(
            entry[1] is self.pending_commit for entry in connection.run_on_commit
        )


class _ChangesetBoundary:
    """Shared facts of one logical boundary, stored as one row per writing thread and actor.

    Django connections are per thread, so a row's insert must share the thread
    and transaction of the captured writes that reference it; ``copy_context().run``
    in a worker pool therefore records its own row under the boundary's facts.
    A row per actor keeps attribution exact when one boundary serves several
    actors, such as a per-event trigger loop. Every row closes with the boundary.
    """

    def __init__(
        self,
        facts: dict[str, object],
        *,
        defaults: bool,
        transactional: bool | None,
        on_independent_write: _IndependentWrite | None,
        parent: _ChangesetBoundary | None,
    ) -> None:
        # A nested fresh claim owns its rows, but the operation owns the
        # decision to commit, even after the claim's context has closed.
        self.operation: _ChangesetBoundary | None = parent.operation if parent and transactional is None else None
        self.owner = transaction.get_connection() if transactional else None
        self.on_independent_write = on_independent_write
        if transactional:
            self.operation = self
        self.lock = RLock()
        self.facts = facts
        if self.operation is not None and parent is not None:
            with parent.lock:
                self.facts = parent.facts | facts
        self.explicit = set() if defaults else set(self.facts)
        self.rows: dict[tuple[threading.Thread, str], _ChangesetRow] = {}
        self.staged: dict[Callable[[], None], tuple[Callable[[], None], bool]] = {}
        self.failed = False
        self.savepoint_depth = 0

    def mark_failed(self) -> None:
        (self.operation or self).failed = True

    @property
    def in_transaction(self) -> bool:
        """Only the operation's own connection shares its savepoints and commit queue."""
        return (
            self.operation is not None
            and self.operation.owner is transaction.get_connection()
            and connection.in_atomic_block
        )

    @contextmanager
    def observe_savepoints(self) -> Iterator[None]:
        """Count live Django savepoints, including those absent from atomic()'s stack."""
        ops = connection.ops
        create = ops.savepoint_create_sql("").removesuffix(ops.quote_name(""))
        release = ops.savepoint_commit_sql("").removesuffix(ops.quote_name(""))

        def observe(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            result = execute(sql, params, many, context)
            if isinstance(sql, str):
                if sql.startswith(create):
                    self.savepoint_depth += 1
                elif sql.startswith(release):
                    self.savepoint_depth -= 1
            return result

        with connection.execute_wrapper(observe):
            yield

    def require_managed_savepoints(self) -> None:
        # Explicit savepoints don't participate in Django's on_commit bookkeeping.
        # Latch the refusal through any subsequent rollback and replacement write.
        if self.savepoint_depth != sum(sid is not None for sid in connection.savepoint_ids):
            self.mark_failed()

    def stage(self, apply: Callable[[], None], *, on_rollback: bool = False) -> None:
        """At close, count surviving captures and reject discarded refinements."""

        def marker() -> None:
            pass

        self.staged[marker] = apply, on_rollback
        transaction.on_commit(marker)

    @property
    def recording(self) -> bool:
        return any(row.pending_commit is not None or row.persisted for row in self.rows.values())

    def refine(self, facts: dict[str, object]) -> None:
        with self.lock:
            for name, value in facts.items():
                previous = self.facts.get(name)
                if previous != value and (name in self.explicit or self.recording):
                    raise ValueError(f"Conflicting changeset {name}: {previous!r} and {value!r}.")
            if self.operation is not None and facts.keys() - self.explicit and self.in_transaction:
                self.operation.require_managed_savepoints()
                # Savepoints cannot restore these in-memory facts or the row instances.
                self.operation.stage(self.operation.mark_failed, on_rollback=True)
            self.facts.update(facts)
            self.explicit.update(facts)
            for row in self.rows.values():
                for name, value in facts.items():
                    setattr(row.instance, name, value)

    def row(self) -> _ChangesetRow:
        """Return the current thread's row for the ambient actor, constructing it lazily.

        The thread object, not its recyclable identifier, is the key: Django binds
        connections to the thread object as well.
        """

        model = changeset_model()
        actor_ref, _ = cast(type[ChangesetLike], model).ambient_attribution()
        key = (threading.current_thread(), actor_ref)
        with self.lock:
            row = self.rows.get(key)
            if row is None:
                facts = dict(self.facts)
                origin = facts.pop("origin", None)
                facts.setdefault("occurred_at", timezone.now())
                instance = cast(ChangesetLike, model(actor_ref=key[1], **facts))
                if origin is not None:
                    setattr(instance, "origin", origin)
                row = self.rows[key] = _ChangesetRow(instance)
            return row

    def capture(self, *, record: bool) -> ChangesetLike:
        row = self.row()
        instance = row.instance
        if record and self.operation is not None and not row.independent:
            if self.in_transaction:
                self.operation.require_managed_savepoints()
            elif (notify := self.operation.on_independent_write) is not None:
                row.independent = True
                notify(lambda committed: self._close_row(row, "success" if committed else "failure"))
        if not row.attributed:
            instance.change_reason = cast(str, self.facts.get("change_reason", instance.ambient_attribution()[1]))
            row.attributed = True
        if record and not row.persisted:
            if not row.pending():
                instance._set_pk_val(None)
                instance._state.adding = True
                instance.save(force_insert=True)

                def mark_persisted() -> None:
                    row.persisted = True

                row.pending_commit = mark_persisted
                transaction.on_commit(mark_persisted)
        return instance

    def discard(self, instance: ChangesetLike) -> None:
        """Forget a claim row whose insert lost a uniqueness race."""

        with self.lock:
            for key, row in tuple(self.rows.items()):
                if row.instance is instance:
                    del self.rows[key]
                    return

    def close(self, outcome: str) -> None:
        with self.lock:
            rows = list(self.rows.values())
            if self.staged:
                pending = {id(entry[1]) for entry in connection.run_on_commit}
                for marker, (apply, on_rollback) in self.staged.items():
                    rolled_back = id(marker) not in pending
                    if rolled_back == on_rollback:
                        apply()
            if self.failed:
                if self.operation is self and self.in_transaction:
                    transaction.set_rollback(True)
                    return
                outcome = "failure"
        for row in rows:
            if row.independent:
                continue
            if self.in_transaction:
                # A failing callback must never strand a committed MCP write with open attribution.
                if not connection.needs_rollback and (row.persisted or row.pending()):
                    row.instance.close(outcome)
                continue
            self._close_row(row, outcome)

    @staticmethod
    def _close_row(row: _ChangesetRow, outcome: str) -> None:
        instance = row.instance

        def close_persisted() -> None:
            if not row.persisted:
                return
            with transaction.atomic():
                instance.close(outcome)

        try:
            if connection.in_atomic_block:
                transaction.on_commit(close_persisted, robust=True)
            else:
                close_persisted()
        except Exception:
            logger.exception("Could not close changeset %s", instance.pk)


_current_changeset: ContextVar[_ChangesetBoundary | None] = ContextVar("angee_current_changeset", default=None)


_process_boundary: _ChangesetBoundary | None = None
"""The boundary a whole-process entrypoint publishes to every thread it starts.

A process entrypoint or test fixture owns the process while it runs, so a thread
or pool it starts without
copying the context (``threading.Thread``, ``ThreadPoolExecutor``) writes under their
boundary, in its own row. Concurrent entrypoints (requests, connections, tasks) never
publish one: their threads carry the context explicitly (``copy_context().run``).
"""


def _open_boundary() -> _ChangesetBoundary | None:
    """The boundary this thread writes under: its context's, else the process's."""

    return _current_changeset.get() or _process_boundary


def current_changeset(*, required: bool = False, record: bool = False) -> ChangesetLike | None:
    """Return the concrete open changeset, recording it before a captured write.

    Empty boundaries create no database rows, allowing checks and schema commands
    to run before migrations. Configured storage owns strictness and attribution.
    Explicit required writes fail closed when storage is disabled. The row belongs
    to the current thread and actor; its ambient reason resolves
    on the first captured write (``required`` or ``record``).
    """

    if not changeset_model_label():
        if required:
            raise ChangesetRequired(REQUIRED_MESSAGE)
        return None
    boundary = _open_boundary()
    if boundary is None:
        if required:
            model = cast(type[ChangesetLike], changeset_model())
            if model.context_required():
                raise model.required_context_error(REQUIRED_MESSAGE)
        return None
    return boundary.capture(record=record) if required or record else boundary.row().instance


def record_captures(label: str, count: int) -> None:
    """Count durable history at commit, or at transactional closure for a separate write."""
    boundary = _open_boundary()
    if boundary is None or not changeset_model_label():
        return
    row = boundary.row()

    def accumulate() -> None:
        row.instance.touched.append(label)
        row.instance.counts[label] = row.instance.counts.get(label, 0) + count

    if boundary.in_transaction:
        boundary.stage(accumulate)
    else:
        transaction.on_commit(accumulate)


def require_changeset(*, record: bool = False) -> ChangesetLike:
    """Return attribution for an operation that cannot run without its storage."""

    context = current_changeset(required=True, record=record)
    if context is None:
        raise ChangesetRequired(REQUIRED_MESSAGE)
    return context


def discard_changeset_claim(instance: ChangesetLike) -> None:
    """Remove the current boundary row after a rolled-back claim insert."""

    boundary = _open_boundary()
    if boundary is not None:
        boundary.discard(instance)


class ChangesetContext:
    """One ``changeset()`` entry, usable with ``with`` and ``async with``.

    The asynchronous exit closes the boundary in Django's thread-sensitive worker
    so an async entrypoint never hops threads for the request itself.
    """

    def __init__(
        self,
        facts: dict[str, object],
        *,
        fresh: bool,
        process: bool = False,
        transactional: bool | None = None,
        on_independent_write: _IndependentWrite | None = None,
    ) -> None:
        self.facts = facts
        self.transactional = transactional
        self.on_independent_write = on_independent_write
        self.fresh = fresh
        self.process = process
        self.previous_process: _ChangesetBoundary | None = None
        self.boundary: _ChangesetBoundary | None = None
        self.joined: _ChangesetBoundary | None = None
        self.token: Token[_ChangesetBoundary | None] | None = None
        self.stack = ExitStack()

    def __enter__(self) -> Callable[[], None]:
        global _process_boundary
        existing = _open_boundary()
        if existing is not None and not self.fresh:
            existing.refine(self.facts)
            self.joined = existing
            return existing.mark_failed
        self.boundary = _ChangesetBoundary(
            self.facts,
            defaults=self.fresh,
            transactional=self.transactional,
            on_independent_write=self.on_independent_write,
            parent=existing,
        )
        if self.transactional:
            self.stack.enter_context(self.boundary.observe_savepoints())
        self.token = _current_changeset.set(self.boundary)
        if self.process:
            self.previous_process, _process_boundary = _process_boundary, self.boundary
        return self.boundary.mark_failed

    def _leave(self, exc_type: type[BaseException] | None) -> str | None:
        """Reset the context; return the outcome to close, or ``None`` for a joined boundary."""

        if self.joined is not None:
            if exc_type is not None:
                self.joined.mark_failed()
            return None
        assert self.boundary is not None and self.token is not None
        _current_changeset.reset(self.token)
        self.stack.close()
        if self.process:
            global _process_boundary
            _process_boundary = self.previous_process
        return "failure" if exc_type is not None else "success"

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        outcome = self._leave(exc_type)
        if outcome is not None and self.boundary is not None:
            self.boundary.close(outcome)

    async def __aenter__(self) -> Callable[[], None]:
        return self.__enter__()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        outcome = self._leave(exc_type)
        if outcome is not None and self.boundary is not None and (self.boundary.rows or self.boundary.operation):
            await sync_to_async(self.boundary.close)(outcome)


def changeset(
    *,
    action: str | None = None,
    activity: str | None = None,
    change_reason: str | None = None,
    correlation_id: str | None = None,
    origin: models.Model | None = None,
    occurred_at: datetime | None = None,
    fresh: bool = False,
    transactional: bool | None = None,
    on_independent_write: _IndependentWrite | None = None,
    process: bool = False,
) -> ChangesetContext:
    """Open logical attribution, yielding a callback to mark a handled failure.

    Entrypoints use ``fresh=True`` to own a boundary. Their facts are defaults.
    Use ``transactional=True`` inside the owning mutation's outermost transaction.
    Nested fresh claims inherit its transaction by default. A separate query uses
    ``transactional=False`` to isolate its failure from any enclosing mutation.
    Only ``atomic()`` savepoints may surround refinements or captured writes.
    For writes on other connections, ``on_independent_write`` receives a
    closure to call with the owner's commit result after leaving its transaction.
    Fresh transactional entries inherit caller facts as defaults. Their rows
    and failure state belong to that operation alone. A joined failure or
    a savepoint rollback that discards a refinement forces the entire
    operation to roll back, even if the caller caught the exception.
    Ad-hoc nested boundaries join and refine defaults before recording, while
    conflicting explicit facts fail fast. No boundary changes the ambient actor or
    grants authority. A changeset row is constructed when a caller needs the
    concrete instance and persisted in the first captured write's transaction;
    each writing thread and actor records its own row under the shared facts.
    Asynchronous entrypoints use ``async with``. ``process=True`` is for an
    entrypoint that owns the whole process (a management command, a test): threads
    it starts without copying the context write under this boundary too. Angee runs
    on one database; Django places the rows. Nested scopes restore the previous
    boundary.
    """

    facts: dict[str, object] = {
        name: value
        for name, value in (
            ("action", action),
            ("activity", activity),
            ("change_reason", change_reason),
            ("correlation_id", correlation_id),
            ("origin", origin),
            ("occurred_at", occurred_at),
        )
        if value is not None
    }
    return ChangesetContext(
        facts, fresh=fresh, process=process, transactional=transactional, on_independent_write=on_independent_write
    )


@dataclass
class _WriteGroup:
    """Coordinate bulk snapshots with rows still owned by a native save's receiver."""

    seen: set[tuple[str, object, str]] = field(default_factory=set)
    saving: set[tuple[str, object]] = field(default_factory=set)


_current_write_group: ContextVar[_WriteGroup | None] = ContextVar("angee_write_group", default=None)


@contextmanager
def write_group() -> Iterator[_WriteGroup]:
    """Share an identity during nested save/MTI/bulk dispatch, never across writes."""

    existing = _current_write_group.get()
    if existing is not None:
        yield existing
        return
    group = _WriteGroup()
    token = _current_write_group.set(group)
    try:
        yield group
    finally:
        _current_write_group.reset(token)
