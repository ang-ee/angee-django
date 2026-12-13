"""Transaction-local database limits and advisory locks for model operations and background tasks.

A key names work that must not run twice at once, such as a bridge sync, a
live session host or a credential refresh. PostgreSQL arbitrates across
processes through session-level advisory locks; the SQLite floor uses an
in-process table that another process cannot see
(:func:`task_locks_are_cross_process`).
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from django.core.exceptions import ImproperlyConfigured
from django.db import connection


def sqlstate(error: Exception) -> str | None:
    """Read the native database driver's SQLSTATE at one boundary."""
    # psycopg database errors carry SQLSTATE; other Django DB causes need not.
    return getattr(error.__cause__, "sqlstate", None)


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


@dataclass(frozen=True)
class LockKey:
    """Stable advisory lock key."""

    namespace: str
    parts: tuple[str, ...]

    @property
    def name(self) -> str:
        """Return the canonical string key used by lock backends."""

        return "angee:" + ":".join((self.namespace, *self.parts))


class LockHandle(Protocol):
    """Owned advisory lock handle."""

    def release(self) -> None:
        """Release the lock if still owned."""


class LockBackend(Protocol):
    """Backend capable of acquiring one advisory lock."""

    def try_acquire(self, key: LockKey) -> LockHandle | None:
        """Return a handle when ``key`` is acquired, else ``None``."""

    def acquire(self, key: LockKey) -> LockHandle:
        """Wait until ``key`` is free, then return its handle.

        A caller already holding ``key`` is refused: the local wait could never
        end, and a PostgreSQL session lock would silently nest.
        """

    def is_held(self, key: LockKey) -> bool:
        """Return whether ``key`` is currently held."""

    def held(self, keys: Iterable[LockKey]) -> set[LockKey]:
        """Return the held subset in one catalogue read."""

    cross_process: bool
    """Whether another OS process can observe this backend's locks.

    A process-local backend (the SQLite floor) makes ``is_held`` blind to a
    worker's locks, so callers deriving liveness from a lock must not do so
    unless this is true.
    """


@dataclass
class _LocalLockHandle:
    backend: LocalLockBackend
    key: LockKey
    released: bool = False

    def release(self) -> None:
        """Release a local lock once."""

        if self.released:
            return
        self.released = True
        self.backend.release(self.key)


class LocalLockBackend:
    """In-process lock backend for tests and SQLite development."""

    cross_process = False

    def __init__(self) -> None:
        """Create an empty local lock table."""

        self._released = threading.Condition()
        self._held: dict[LockKey, int] = {}

    def try_acquire(self, key: LockKey) -> LockHandle | None:
        """Acquire ``key`` when no local caller already holds it."""

        with self._released:
            if key in self._held:
                return None
            self._held[key] = threading.get_ident()
        return _LocalLockHandle(self, key)

    def acquire(self, key: LockKey) -> LockHandle:
        """Wait for another thread's release; refuse a wait on this thread's own key."""

        with self._released:
            while (holder := self._held.get(key)) is not None:
                if holder == threading.get_ident():
                    raise RuntimeError(f"{key.name} is already held by this thread; advisory locks are not reentrant.")
                self._released.wait()
            self._held[key] = threading.get_ident()
        return _LocalLockHandle(self, key)

    def release(self, key: LockKey) -> None:
        """Release ``key`` from the local table and wake its waiters."""

        with self._released:
            self._held.pop(key, None)
            self._released.notify_all()

    def is_held(self, key: LockKey) -> bool:
        """Return whether ``key`` is held locally."""

        return key in self.held((key,))

    def held(self, keys: Iterable[LockKey]) -> set[LockKey]:
        """Read a consistent snapshot of the requested local keys."""

        with self._released:
            return set(keys).intersection(self._held)


@dataclass
class _PostgresAdvisoryLockHandle:
    key: tuple[int, int]
    released: bool = False

    def release(self) -> None:
        """Release the Postgres session-level advisory lock once."""

        if self.released:
            return
        self.released = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s, %s)", self.key)


class PostgresAdvisoryLockBackend:
    """Postgres session-level advisory lock backend on the database connection.

    Session-level advisory locks are connection-scoped. Deployments using this
    backend must connect directly to Postgres or use session pooling; pgbouncer
    transaction pooling silently breaks both ``is_held`` liveness probes and the
    lock-liveness checks that depend on them.
    """

    cross_process = True

    def try_acquire(self, key: LockKey) -> LockHandle | None:
        """Acquire ``key`` through ``pg_try_advisory_lock``."""

        if connection.vendor != "postgresql":
            raise ImproperlyConfigured("PostgresAdvisoryLockBackend requires a PostgreSQL database connection.")
        # PostgreSQL session locks are reentrant, while a task key excludes
        # another acquisition even on this connection. Reuse the native lock
        # catalogue probe. Django binds the connection to this thread and this
        # synchronous path yields no control between probe and acquisition;
        # pg_try_advisory_lock still arbitrates a competing connection's race.
        if self.is_held(key):
            return None
        advisory_key = _advisory_pair(key.name)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", advisory_key)
            acquired = bool(cursor.fetchone()[0])
        if not acquired:
            return None
        return _PostgresAdvisoryLockHandle(advisory_key)

    def acquire(self, key: LockKey) -> LockHandle:
        """Wait in ``pg_advisory_lock`` until another session releases ``key``.

        ``pg_advisory_lock`` is reentrant within a session, so a wait on a key
        this session already holds would return at once; it is refused, as the
        local backend refuses a thread's wait on its own key.
        """

        if key in self.held((key,), this_session=True):
            raise RuntimeError(f"{key.name} is already held by this session; advisory locks are not reentrant.")
        advisory_key = _advisory_pair(key.name)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s, %s)", advisory_key)
        return _PostgresAdvisoryLockHandle(advisory_key)

    def is_held(self, key: LockKey) -> bool:
        """Return whether Postgres reports ``key`` as held."""

        return key in self.held((key,))

    def held(self, keys: Iterable[LockKey], *, this_session: bool = False) -> set[LockKey]:
        """Read requested pair locks in this database in one ``pg_locks`` snapshot."""

        if connection.vendor != "postgresql":
            raise ImproperlyConfigured("PostgresAdvisoryLockBackend requires a PostgreSQL database connection.")
        pairs = {key: _advisory_pair(key.name) for key in keys}
        if not pairs:
            return set()
        placeholders = ", ".join("(%s, %s)" for _ in pairs)
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                    SELECT classid, objid
                    FROM pg_locks
                    WHERE locktype = 'advisory'
                      AND database = (
                          SELECT oid FROM pg_database WHERE datname = current_database()
                      )
                      AND (classid, objid) IN ({placeholders})
                      AND objsubid = 2
                      AND granted
                      AND (NOT %s OR pid = pg_backend_pid())
                """,
                (*[part for pair in pairs.values() for part in pair], this_session),
            )
            held_pairs = set(cursor.fetchall())
        return {key for key, pair in pairs.items() if pair in held_pairs}


_LOCAL_BACKEND = LocalLockBackend()


def record_lock_key(model_label: str, pk: object, purpose: str) -> LockKey:
    """Return a stable lock key for one model record and purpose."""

    return LockKey("record", (str(model_label), str(pk), str(purpose)))


@contextmanager
def task_lock(key: LockKey, *, blocking: bool = False) -> Iterator[bool]:
    """Yield whether the configured backend acquired ``key``, releasing it on exit.

    By default a held key yields ``False`` at once, so duplicate work is skipped.
    ``blocking=True`` waits for the holder's release and always yields ``True``,
    so a second consumer can adopt the result the first one persisted. Wait only
    outside a transaction holding row locks the holder may need.
    """

    backend = get_lock_backend()
    handle = backend.acquire(key) if blocking else backend.try_acquire(key)
    if handle is None:
        yield False
        return
    try:
        yield True
    finally:
        handle.release()


def task_locks_are_cross_process() -> bool:
    """Return whether the active lock backend's locks are visible across processes.

    PostgreSQL advisory locks are cross-process; SQLite uses the local backend.
    """

    return get_lock_backend().cross_process


def task_lock_is_held(key: LockKey) -> bool:
    """Return whether the configured backend reports ``key`` as held."""

    return get_lock_backend().is_held(key)


def task_locks_held(keys: Iterable[LockKey]) -> set[LockKey]:
    """Read the held subset through one backend catalogue read."""

    return get_lock_backend().held(keys)


def get_lock_backend() -> LockBackend:
    """Select the native backend for the database."""

    if connection.vendor == "postgresql":
        return PostgresAdvisoryLockBackend()
    return _LOCAL_BACKEND


def _advisory_pair(name: str) -> tuple[int, int]:
    """Return a stable positive int4 pair for Postgres advisory locks."""

    digest = hashlib.sha256(name.encode("utf-8")).digest()
    return (_positive_int4(digest[:4]), _positive_int4(digest[4:8]))


def _positive_int4(raw: bytes) -> int:
    """Interpret four digest bytes inside Postgres' non-negative int4 range."""

    return int.from_bytes(raw, byteorder="big", signed=False) & 0x7FFFFFFF
