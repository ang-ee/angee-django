"""Advisory locks for model operations, external work and background tasks."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from django.db import connection, models

_local_released = threading.Condition()
_local_holders: dict[AdvisoryLock, int] = {}


@dataclass(frozen=True, slots=True)
class AdvisoryLock:
    """A named unit of exclusive work on the default database.

    PostgreSQL uses session-level pair locks and requires a direct database
    connection or session pooling. SQLite coordinates threads within one process.
    """

    namespace: str
    parts: tuple[str, ...]

    @classmethod
    def for_record(cls, model: type[models.Model], pk: object, purpose: str) -> AdvisoryLock:
        """Name work on a saved Django record, including native addon subjects."""

        if pk is None:
            raise ValueError("A primary key is required for a record advisory lock.")
        return cls("record", (model._meta.label_lower, str(pk), purpose))

    @property
    def name(self) -> str:
        """Return the stable name that PostgreSQL lock keys are derived from."""

        return "angee:" + ":".join((self.namespace, *self.parts))

    @property
    def _pair(self) -> tuple[int, int]:
        digest = hashlib.sha256(self.name.encode("utf-8")).digest()
        return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF, int.from_bytes(digest[4:8], "big") & 0x7FFFFFFF

    @contextmanager
    def hold(self, *, blocking: bool = False) -> Iterator[bool]:
        """Yield whether this caller acquired the lock and release it on exit.

        A busy lock yields false by default. A blocking caller waits for the
        holder to release it and raises if it already owns the lock. Put the
        work's atomic block inside the lock so PostgreSQL can unlock after a
        rollback. Wait outside any transaction holding row locks the holder
        may need.
        """

        hold = self._hold_postgres if connection.vendor == "postgresql" else self._hold_local
        with hold(blocking=blocking) as acquired:
            yield acquired

    @contextmanager
    def _hold_postgres(self, *, blocking: bool) -> Iterator[bool]:
        pair = self._pair
        # PostgreSQL lets its own session reacquire a held key. Check ownership
        # before either native acquire call, which arbitrates between sessions.
        if pair in self._held_pairs((pair,), this_session=True):
            if blocking:
                raise RuntimeError(f"{self.name} is already held by this session. Advisory locks are not reentrant.")
            yield False
            return

        with connection.cursor() as cursor:
            if blocking:
                cursor.execute("SELECT pg_advisory_lock(%s, %s)", pair)
                acquired = True
            else:
                cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", pair)
                acquired = bool(cursor.fetchone()[0])
            session = connection.connection
        try:
            yield acquired
        finally:
            # An unlock on a replacement connection would act on a different owner.
            if acquired and connection.connection is session:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s, %s)", pair)

    @contextmanager
    def _hold_local(self, *, blocking: bool) -> Iterator[bool]:
        holder = threading.get_ident()
        with _local_released:
            if blocking:
                if _local_holders.get(self) == holder:
                    raise RuntimeError(f"{self.name} is already held by this thread. Advisory locks are not reentrant.")
                _local_released.wait_for(lambda: self not in _local_holders)
            acquired = self not in _local_holders
            if acquired:
                _local_holders[self] = holder
        try:
            yield acquired
        finally:
            if acquired:
                with _local_released:
                    del _local_holders[self]
                    _local_released.notify_all()

    def is_held(self) -> bool:
        """Return whether any caller currently holds this lock."""

        return self in self.held((self,))

    @classmethod
    def held(cls, locks: Iterable[AdvisoryLock]) -> set[AdvisoryLock]:
        """Return the held subset in one lock catalogue snapshot."""

        if connection.vendor != "postgresql":
            requested = set(locks)
            with _local_released:
                return requested.intersection(_local_holders)
        pairs = {lock: lock._pair for lock in locks}
        if not pairs:
            return set()
        held_pairs = cls._held_pairs(tuple(dict.fromkeys(pairs.values())))
        return {lock for lock, pair in pairs.items() if pair in held_pairs}

    @staticmethod
    def _held_pairs(pairs: tuple[tuple[int, int], ...], *, this_session: bool = False) -> set[tuple[int, int]]:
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
                (*[part for pair in pairs for part in pair], this_session),
            )
            return set(cursor.fetchall())


def task_locks_are_cross_process() -> bool:
    """Return whether workers in other processes can observe these locks."""

    return connection.vendor == "postgresql"


# The optional messaging bridges' external tests still import this name.
task_lock_is_held = AdvisoryLock.is_held
