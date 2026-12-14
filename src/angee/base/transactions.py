"""Scope database timeouts to a transaction and classify driver failures reported by Django."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

from django.db import connection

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


def sqlstate(error: Exception) -> str | None:
    """Read the native driver's SQLSTATE, if the database cause carries one."""
    return getattr(error.__cause__, "sqlstate", None)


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


@contextmanager
def database_timeout(timeout: timedelta, *, setting: str = "statement_timeout") -> Iterator[None]:
    """Bound each PostgreSQL statement, flooring sub-millisecond limits to 1 ms."""
    previous = None
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting(%s)", [setting])
            previous = cursor.fetchone()[0]
            cursor.execute(
                "SELECT set_config(%s, %s, true)",
                [setting, str(max(1, int(timeout.total_seconds() * 1000)))],
            )
    try:
        yield
    finally:
        if previous is not None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config(%s, %s, true)", [setting, previous])
