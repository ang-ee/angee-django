"""Classify PostgreSQL failures reported through Django's database exceptions."""

LOCK_NOT_AVAILABLE = "55P03"
DEADLOCK_DETECTED = "40P01"
QUERY_CANCELED = "57014"

LOCK_CONFLICT_SQLSTATES = frozenset({LOCK_NOT_AVAILABLE, DEADLOCK_DETECTED})
RETRYABLE_SQLSTATES = LOCK_CONFLICT_SQLSTATES | {QUERY_CANCELED}
"""A canceled statement, a deadlock or an unavailable lock may succeed on retry."""


def sqlstate(error: Exception) -> str | None:
    """Read the native driver's SQLSTATE, if the database cause carries one."""
    return getattr(error.__cause__, "sqlstate", None)
