"""Exclusive jobs keyed by work identity, independent of model transactions."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from threading import Condition, get_ident

from django.db import connection


@dataclass(frozen=True, slots=True)
class LockKey:
    namespace: str
    parts: tuple[str, ...]

    @property
    def name(self) -> str:
        return ":".join(("angee", self.namespace, *self.parts))

    @property
    def pair(self) -> tuple[int, int]:
        """PostgreSQL's two-int advisory key, also visible in pg_locks."""
        digest = sha256(self.name.encode()).digest()
        return int.from_bytes(digest[:4]) & 0x7FFFFFFF, int.from_bytes(digest[4:8]) & 0x7FFFFFFF


def record_lock_key(model_label: str, pk: object, purpose: str) -> LockKey:
    return LockKey("record", (model_label, str(pk), purpose))


def task_locks_are_cross_process() -> bool:
    """Only a PostgreSQL session can establish worker liveness across processes."""
    return connection.vendor == "postgresql"


# SQLite has no advisory locks. Serialize local workers through the same key API.
_condition = Condition()
_owners: dict[LockKey, int] = {}


@contextmanager
def _local_lock(key: LockKey, blocking: bool) -> Iterator[bool]:
    with _condition:
        if blocking:
            if _owners.get(key) == get_ident():
                raise RuntimeError(f"Already holding {key.name} in this thread.")
            _condition.wait_for(lambda: key not in _owners)
        acquired = key not in _owners
        if acquired:
            _owners[key] = get_ident()
    try:
        yield acquired
    finally:
        if acquired:
            with _condition:
                del _owners[key]
                _condition.notify_all()


def _held_pairs(keys: set[LockKey], *, own_session: bool = False) -> set[tuple[int, int]]:
    left, right = zip(*(key.pair for key in keys), strict=True)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT requested.a, requested.b
              FROM unnest(%s::int[], %s::int[]) AS requested(a, b)
              JOIN pg_locks AS held ON held.classid = requested.a::oid AND held.objid = requested.b::oid
             WHERE held.locktype = 'advisory' AND held.granted AND held.objsubid = 2
               AND held.database = (SELECT oid FROM pg_database WHERE datname = current_database())
               AND (NOT %s OR held.pid = pg_backend_pid())
            """,
            [list(left), list(right), own_session],
        )
        return set(cursor.fetchall())


@contextmanager
def task_lock(key: LockKey, *, blocking: bool = False) -> Iterator[bool]:
    """Acquire for the duration of a job. PostgreSQL requires a session-pinned connection."""
    if not task_locks_are_cross_process():
        with _local_lock(key, blocking) as acquired:
            yield acquired
        return

    if _held_pairs({key}, own_session=True):
        if blocking:
            raise RuntimeError(f"Already holding {key.name} in this session.")
        yield False
        return

    with connection.cursor() as cursor:
        if blocking:
            cursor.execute("SELECT pg_advisory_lock(%s, %s)", key.pair)
            acquired = True
        else:
            cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", key.pair)
            acquired = bool(cursor.fetchone()[0])
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s, %s)", key.pair)


def task_locks_held(keys: Iterable[LockKey]) -> set[LockKey]:
    requested = set(keys)
    if not requested:
        return set()
    if task_locks_are_cross_process():
        pairs = _held_pairs(requested)
        return {key for key in requested if key.pair in pairs}
    with _condition:
        return requested.intersection(_owners)


def task_lock_is_held(key: LockKey) -> bool:
    return bool(task_locks_held((key,)))
