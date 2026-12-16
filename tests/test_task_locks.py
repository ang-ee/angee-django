"""Tests for the base advisory lock owner."""

from __future__ import annotations

import multiprocessing
import threading
import time
import uuid
from contextlib import ExitStack
from unittest.mock import MagicMock

import psycopg
import pytest
from django.apps import apps
from django.db import DatabaseError, connection, transaction
from psycopg import sql

from angee.base import locks
from angee.base.locks import AdvisoryLock
from tests.task_lock_process import hold_postgres_advisory_lock


def _postgres_process_params() -> dict[str, object]:
    """Return the serializable libpq fields a spawned test process needs."""

    configured = connection.settings_dict
    return {
        "dbname": configured["NAME"],
        "user": configured.get("USER") or None,
        "password": configured.get("PASSWORD") or None,
        "host": configured.get("HOST") or None,
        "port": configured.get("PORT") or None,
    }


def test_record_lock_key_is_stable() -> None:
    """The default manager and record use the deployed lock identity."""

    model = apps.get_model("linesdemo", "Document")
    key = model.objects.advisory_lock(42, "sync")

    assert model(pk=42).advisory_lock("sync") == key
    assert key.name == "angee:record:linesdemo.document:42:sync"
    assert key._pair == (838136223, 274407900)
    with pytest.raises(ValueError, match="primary key"):
        model().advisory_lock("sync")


@pytest.fixture
def sqlite_lock_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the in-process fallback even on the PostgreSQL test lane."""

    monkeypatch.setattr(locks, "connection", MagicMock(vendor="sqlite"))


@pytest.mark.usefixtures("sqlite_lock_connection")
def test_local_lock_keeps_structured_parts_distinct() -> None:
    left, right = AdvisoryLock("test", ("a:b",)), AdvisoryLock("test", ("a", "b"))
    with left.hold(), right.hold() as acquired:
        assert acquired
        assert AdvisoryLock.held([left, right]) == {left, right}


@pytest.mark.usefixtures("sqlite_lock_connection")
def test_bulk_lock_snapshot_matches_individual_probes() -> None:
    keys = [AdvisoryLock("snapshot", (str(index),)) for index in range(12)]
    with ExitStack() as acquired:
        for key in keys[::2]:
            assert acquired.enter_context(key.hold())
        assert AdvisoryLock.held(keys) == {key for key in keys if key.is_held()} == set(keys[::2])
    assert AdvisoryLock.held(keys) == set()


def test_postgres_bulk_lock_probe_uses_one_catalogue_snapshot(monkeypatch) -> None:
    """Verify SQL binding and result mapping without starting a database server."""
    keys = [AdvisoryLock("snapshot", (str(index),)) for index in range(12)]
    database = MagicMock(vendor="postgresql")
    cursor = database.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [key._pair for key in keys[::2]]
    monkeypatch.setattr(locks, "connection", database)
    assert AdvisoryLock.held([*keys, keys[0]]) == set(keys[::2])
    cursor.execute.assert_called_once()
    query, params = cursor.execute.call_args.args
    assert "objsubid = 2" in query and "current_database()" in query and "AND granted" in query
    assert params == (*[part for key in keys for part in key._pair], False)


@pytest.mark.usefixtures("sqlite_lock_connection")
def test_local_blocking_acquire_waits_for_another_threads_release() -> None:
    """A blocking acquire waits for the holder and then owns the key."""

    key = AdvisoryLock("test", ("wait",))
    acquired = threading.Event()
    release = threading.Event()

    def wait_for_key() -> None:
        with key.hold(blocking=True) as held:
            if held:
                acquired.set()
                release.wait(5)

    waiter = threading.Thread(target=wait_for_key)
    try:
        with key.hold() as held:
            assert held
            waiter.start()
            assert not acquired.wait(0.1)
        assert acquired.wait(5)
        assert key.is_held()
    finally:
        release.set()
        waiter.join(5)
    assert not key.is_held()


@pytest.mark.usefixtures("sqlite_lock_connection")
def test_local_blocking_acquire_refuses_the_holders_own_key() -> None:
    """Waiting on a key this thread holds could never end, so it fails fast."""

    key = AdvisoryLock("test", ("reentrant",))
    with key.hold() as held:
        assert held
        with key.hold() as skipped:
            assert not skipped
        with pytest.raises(RuntimeError, match="not reentrant"), key.hold(blocking=True):
            pytest.fail("blocking acquisition reentered its own lock")
    assert not key.is_held()


@pytest.mark.django_db
def test_task_lock_blocking_acquires_a_free_key() -> None:
    """``blocking=True`` yields an owned key and releases it on exit."""

    key = AdvisoryLock("record", ("integrate.credential", "9", "refresh"))
    with key.hold(blocking=True) as acquired:
        assert acquired is True
        assert key.is_held() is True
    assert key.is_held() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("key_kind", ["bridge", "account"])
def test_postgres_advisory_probe_tracks_pair_lock_across_processes_only(key_kind: str) -> None:
    """Same bridge/account pair locks contend cross-process; bigint keys remain distinct."""

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory lock behavior")
    nonce = uuid.uuid4().hex
    key = (
        AdvisoryLock("record", ("messaging.channel", nonce, "sync"))
        if key_kind == "bridge"
        else AdvisoryLock("fake_live-account", (nonce,))
    )
    params = _postgres_process_params()
    context = multiprocessing.get_context("spawn")

    for pair, expected_held in ((True, True), (False, False)):
        parent_pipe, child_pipe = context.Pipe()
        process = context.Process(
            target=hold_postgres_advisory_lock,
            args=(params, key._pair, pair, child_pipe),
        )
        process.start()
        try:
            assert parent_pipe.poll(10), "spawned lock holder did not report readiness"
            assert parent_pipe.recv() == "held"
            assert key.is_held() is expected_held
            with key.hold() as acquired:
                assert acquired is not expected_held
        finally:
            if process.is_alive():
                parent_pipe.send("release")
            process.join(timeout=10)
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            parent_pipe.close()
            child_pipe.close()
            assert process.exitcode == 0


@pytest.mark.django_db(transaction=True)
def test_postgres_advisory_probe_ignores_same_pair_in_other_database() -> None:
    """Advisory liveness is scoped to the current database OID."""

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory lock behavior")
    params = _postgres_process_params()
    database_name = f"angee_lock_test_{uuid.uuid4().hex}"
    marker = f"Angee task lock cross-database test {database_name}"
    admin_params = {**params, "dbname": "postgres"}
    other_params = {**params, "dbname": database_name}
    key = AdvisoryLock("test", (uuid.uuid4().hex,))

    with psycopg.connect(**admin_params, autocommit=True) as admin, admin.cursor() as cursor:
        try:
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
            cursor.execute(
                sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(database_name), sql.Literal(marker))
            )
            with psycopg.connect(**other_params, autocommit=True) as other, other.cursor() as other_cursor:
                other_cursor.execute("SELECT pg_advisory_lock(%s, %s)", key._pair)
                assert not key.is_held()
                with key.hold() as acquired:
                    assert acquired
        finally:
            cursor.execute(
                "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = %s",
                (database_name,),
            )
            if cursor.fetchone() == (marker,):
                cursor.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database_name)))


@pytest.mark.django_db(transaction=True)
def test_postgres_blocking_acquire_waits_for_another_session() -> None:
    """A second consumer waits in ``pg_advisory_lock`` until the holder releases."""

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory lock behavior")
    key = AdvisoryLock("test", (uuid.uuid4().hex,))
    context = multiprocessing.get_context("spawn")
    parent_pipe, child_pipe = context.Pipe()
    process = context.Process(
        target=hold_postgres_advisory_lock,
        args=(_postgres_process_params(), key._pair, True, child_pipe),
    )
    process.start()
    try:
        assert parent_pipe.poll(10), "spawned lock holder did not report readiness"
        assert parent_pipe.recv() == "held"
        with key.hold() as acquired:
            assert not acquired
        release = threading.Timer(0.5, parent_pipe.send, args=("release",))
        started = time.monotonic()
        release.start()
        with key.hold(blocking=True) as acquired:
            assert acquired
            assert time.monotonic() - started >= 0.4
            assert key.is_held()
        assert not key.is_held()
    finally:
        process.join(timeout=10)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        parent_pipe.close()
        child_pipe.close()
        assert process.exitcode == 0


@pytest.mark.django_db(transaction=True)
def test_postgres_blocking_acquire_refuses_this_sessions_own_key() -> None:
    """A session lock would nest silently, so a wait on this session's own key fails fast."""

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory lock behavior")
    key = AdvisoryLock("test", (uuid.uuid4().hex,))
    with key.hold() as holder:
        assert holder
        with pytest.raises(RuntimeError, match="not reentrant"), key.hold(blocking=True):
            pytest.fail("blocking acquisition reentered its own lock")
    # The refusal took no nested session lock: one release frees the key.
    assert not key.is_held()


@pytest.mark.django_db
def test_task_lock_releases_after_context() -> None:
    """The context releases the lock after the work's failed transaction rolls back."""

    key = AdvisoryLock("test", ("release",))

    with pytest.raises(DatabaseError, match="angee_lock_test_missing_table"), key.hold() as acquired:
        assert acquired is True
        with key.hold() as reacquired:
            assert reacquired is False
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT * FROM angee_lock_test_missing_table")

    with key.hold() as acquired_again:
        assert acquired_again is True


@pytest.mark.django_db
def test_task_lock_reports_held_state() -> None:
    """Read-side lock checks use the same database-selected backend."""

    key = AdvisoryLock("test", ("liveness",))

    assert key.is_held() is False
    with key.hold() as acquired:
        assert acquired is True
        assert key.is_held() is True
    assert key.is_held() is False


def test_cross_process_capability_matches_the_native_database() -> None:
    assert locks.task_locks_are_cross_process() is (connection.vendor == "postgresql")
