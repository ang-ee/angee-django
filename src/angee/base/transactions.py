"""Scope database timeouts to a transaction and classify driver failures reported by Django."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from time import monotonic
from typing import Any, TypeGuard

from django.db import DatabaseError, InterfaceError, OperationalError, connection, transaction

# Keep the driver optional even when base loads before Django chooses a backend.
SQLITE_BUSY = 5
SQLITE_LOCKED = 6
SQLITE_CONSTRAINT_UNIQUE = 2067

UNIQUE_VIOLATION = "23505"
LOCK_NOT_AVAILABLE = "55P03"
DEADLOCK_DETECTED = "40P01"
QUERY_CANCELED = "57014"

LOCK_CONFLICT_SQLSTATES = frozenset({LOCK_NOT_AVAILABLE, DEADLOCK_DETECTED})
RETRYABLE_SQLSTATES = LOCK_CONFLICT_SQLSTATES | {QUERY_CANCELED}
"""A canceled statement, a deadlock or an unavailable lock may succeed on retry."""

RECOVERY_LOCK_TIMEOUT = timedelta(milliseconds=250)
"""Maximum wait per lock in recovery and deferred cancellation."""


def sqlstate(error: Exception) -> str | None:
    """Read the native driver's SQLSTATE, if the database cause carries one."""
    return getattr(error.__cause__, "sqlstate", None)


def is_connection_lost(error: DatabaseError | InterfaceError) -> bool:
    """Identify a terminated database session without issuing an unbounded health check."""
    native = connection.connection
    state = sqlstate(error) or ""
    return (
        native is None
        or state.startswith(("08", "57P0"))
        or state == "25P03"
        or (connection.vendor == "postgresql" and native.closed)
    )


def is_unique_violation(error: Exception) -> bool:
    """Recognize a duplicate unique key reported by PostgreSQL or SQLite."""
    return (
        sqlstate(error) == UNIQUE_VIOLATION
        or getattr(error.__cause__, "sqlite_errorcode", None) == SQLITE_CONSTRAINT_UNIQUE
    )


def is_lock_conflict(error: Exception) -> bool:
    """Recognize PostgreSQL lock conflicts and SQLite's busy and locked result codes."""
    if sqlstate(error) in LOCK_CONFLICT_SQLSTATES:
        return True
    # The low byte of an extended SQLite result is its primary code.
    code = getattr(error.__cause__, "sqlite_errorcode", None)
    return isinstance(code, int) and code & 0xFF in (SQLITE_BUSY, SQLITE_LOCKED)


def is_lock_timeout(error: object) -> TypeGuard[OperationalError]:
    """Recognize a busy lock, including failures returned by robust signal receivers."""
    return isinstance(error, OperationalError) and sqlstate(error) == LOCK_NOT_AVAILABLE


@contextmanager
def database_timeout(timeout: timedelta, *, setting: str = "statement_timeout", restore: bool = True) -> Iterator[None]:
    """Set a local PostgreSQL limit, flooring sub-millisecond limits to 1 ms.

    With restore=False, skip the initial read and leave restoration to transaction exit.
    """
    previous = None
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            if restore:
                cursor.execute("SELECT current_setting(%s)", [setting])
                previous = cursor.fetchone()[0]
            cursor.execute(
                "SELECT set_config(%s, %s, true)",
                [setting, str(max(1, int(timeout.total_seconds() * 1000)))],
            )
    try:
        yield
    finally:
        # A failed savepoint rollback leaves SQL unusable. The enclosing
        # rollback restores local settings without masking the original error.
        if previous is not None and not connection.needs_rollback:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config(%s, %s, true)", [setting, previous])


@contextmanager
def atomic_with_lock_timeout(timeout: timedelta | None) -> Iterator[None]:
    """Bound every lock wait and roll back failed SQL before restoring the previous limit."""
    with transaction.atomic():
        if timeout is None:
            yield
        else:
            with database_timeout(timeout, setting="lock_timeout"), transaction.atomic():
                yield


class StatementDeadlineExceeded(OperationalError):
    """The caller has no time left to begin another database statement."""


@contextmanager
def statement_deadline(until: float) -> Iterator[None]:
    """Refuse new cursor statements after a monotonic deadline.

    When guarding a whole transaction this includes savepoint cleanup. Django
    escalates a refused savepoint rollback to the enclosing atomic block. The
    outermost rollback uses the native connection outside the cursor guard.
    """

    def guard(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if monotonic() >= until:
            raise StatementDeadlineExceeded("The statement deadline has passed.")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(guard):
        yield
