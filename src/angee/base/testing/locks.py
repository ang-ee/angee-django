"""Django lock requests and contender connections for PostgreSQL lock-wait races.

A race holds a lock in the test's connection, starts the competing operation
through :func:`submit`, and proves with :func:`wait_for_lock` that PostgreSQL
parked it on that lock before the holder commits. Failures raise
``AssertionError``, so pytest modules and composed-host ``TransactionTestCase``
modules report them the same way.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from time import monotonic, sleep
from typing import Any

from django.db import close_old_connections, connection, connections, models


def capture_row_locks(monkeypatch: Any, model: type[models.Model]) -> list[tuple[bool, bool, tuple[str, ...], bool]]:
    """Record select_for_update requests for one model, even on SQLite."""

    locked = []
    original = models.QuerySet.select_for_update

    def capture(rows, nowait=False, skip_locked=False, of=(), no_key=False):
        if rows.model is model:
            locked.append((nowait, skip_locked, of, no_key))
        return original(rows, nowait, skip_locked, of, no_key)

    monkeypatch.setattr(models.QuerySet, "select_for_update", capture)
    return locked


def submit[T](pool: ThreadPoolExecutor, call: Callable[[], T]) -> tuple[Future[T], int]:
    """Run ``call`` on its own database connection; return its future and PostgreSQL backend pid.

    The worker runs in a copy of the caller's context, so the test's attribution
    boundary and actor reach its writes the way a framework thread pool carries
    them, and it closes its connections when ``call`` returns. A worker that fails
    before reporting its backend raises that failure here.
    """

    started: Future[int] = Future()

    def invoke() -> T:
        try:
            try:
                close_old_connections()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    started.set_result(cursor.fetchone()[0])
            except BaseException as error:
                started.set_exception(error)
                raise
            return call()
        finally:
            connections.close_all()

    return pool.submit(copy_context().run, invoke), started.result(timeout=10)


def wait_for_lock(pid: int, future: Future[Any]) -> None:
    """Return once backend ``pid`` waits on a PostgreSQL lock; fail if it finishes first or never waits."""

    deadline = monotonic() + 10
    while monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", [pid])
            if cursor.fetchone() == ("Lock",):
                return
        if future.done():
            raise AssertionError(f"The contender finished before waiting on a lock: {future.result()!r}")
        sleep(0.01)
    raise AssertionError(f"PostgreSQL backend {pid} did not reach a lock wait.")


def hold_key_share(row: Any) -> None:
    """Hold PostgreSQL's foreign-key lock in the caller's transaction. Django exposes only writer locks."""
    assert connection.vendor == "postgresql" and connection.in_atomic_block
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT 1 FROM {quote(row._meta.db_table)} WHERE {quote(row._meta.pk.column)} = %s FOR KEY SHARE",
            [row.pk],
        )
        assert cursor.fetchone() == (1,)


def terminate_contender(pid: int) -> None:
    """Interrupt a test contender's PostgreSQL backend in this same database."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_terminate_backend(pid, 1000) FROM pg_stat_activity "
            "WHERE pid = %s AND datname = current_database()",
            [pid],
        )
        assert cursor.fetchone() == (True,)
