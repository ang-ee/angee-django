"""Real PostgreSQL contention, session termination and Celery warm shutdown."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import billiard
import pytest
from django.apps import apps
from django.db import DatabaseError, InterfaceError, connection, transaction
from django.test.utils import CaptureQueriesContext
from fastmcp.exceptions import ToolError
from rebac import actor_context, system_context

from angee.agents import models, protocol, sessions
from angee.agents.testing import drivers
from angee.base.testing.locks import hold_key_share, submit, terminate_contender, wait_for_lock
from angee.base.transactions import database_timeout, sqlstate

AgentTurn = apps.get_model("agents", "AgentTurn")
AgentSession = apps.get_model("agents", "AgentSession")
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL lock and connection interleavings"),
]


@pytest.fixture
def claim(session):
    session.post("Only renew this claim")
    return drivers.claim(session)


def renew(*claims):
    with system_context(reason=models.LEASE_REASON):
        return [status for status, _ in AgentTurn.renew_claims(claims).values()]


def test_renewal_skips_a_locked_row_as_busy(session, claim):
    other = AgentSession.objects.start(session.agent, user=session.user, context={})
    other.post("Free")
    free = drivers.claim(other)
    with drivers.hold(AgentTurn, claim.turn_id):
        began = monotonic()
        assert renew(claim, free) == [models.Renewal.BUSY, models.Renewal.RENEWED]
        assert monotonic() - began < 0.25


def test_renewal_coexists_with_key_share(claim):
    with ThreadPoolExecutor(1) as pool, transaction.atomic():
        hold_key_share(claim.turn)
        future, _ = submit(pool, lambda: renew(claim))
        assert future.result(timeout=1) == [models.Renewal.RENEWED]


def test_renewal_cannot_revive_a_claim_expiring_between_statements(session):
    session.post("Just alive")
    with drivers.short_turn_lease(0.3):
        claim = drivers.claim(session)
    before = claim.turn.deadline_at

    def cross(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if "FOR NO KEY UPDATE" in sql:
            sleep(0.35)
        return result

    with connection.execute_wrapper(cross):
        assert renew(claim) == [models.Renewal.EXPIRED]
    claim.turn.refresh_from_db()
    assert claim.turn.deadline_at == before


def test_renewal_lock_strength_and_shape(claim):
    with system_context(reason=models.LEASE_REASON), CaptureQueriesContext(connection) as captured:
        AgentTurn.renew_claims([claim])
    statements = [q["sql"] for q in captured if q["sql"] != "BEGIN"]
    idle = "idle_in_transaction_session_timeout"
    assert idle in statements[0] and "set_config" in statements[0] and "2000" in statements[0]
    assert sum(idle in sql for sql in statements) == 1
    assert sum("set_config" in sql for sql in statements) == 3
    assert not any("current_setting" in sql for sql in statements)
    (locked,) = [sql for sql in statements if "FOR NO KEY UPDATE" in sql]
    assert "SKIP LOCKED" in locked
    assert all("FOR UPDATE" not in sql and AgentSession._meta.db_table not in sql for sql in statements)


@pytest.mark.slow
def test_stalled_keeper_releases_its_locks(session, claim):
    sink = sessions.TurnExecution(claim, started=monotonic())
    failures = []
    reconnected = Event()
    original = AgentTurn.renew_claims
    apply = sink.apply_renewal

    def delivered(status, *args, **kwargs):
        apply(status, *args, **kwargs)
        if status == models.Renewal.STOP_REQUESTED and failures and connection.connection is not failures[0][1]:
            reconnected.set()

    def observe(claims):
        try:
            result = original(claims)
        except (DatabaseError, InterfaceError) as error:
            failures.append((error, connection.connection))
            raise
        return result

    with (
        patch.object(AgentTurn, "renew_claims", observe),
        patch.object(sink, "apply_renewal", delivered),
        drivers.stall_after_lock(3) as locked,
        drivers.live_keeper() as keeper,
        drivers.registered(keeper, sink),
    ):
        assert locked.wait(1.5)
        began = monotonic()
        session.stop_turns([claim.turn_id])
        assert 1.5 < monotonic() - began < 2.8
        assert reconnected.wait(2)
        error, native = failures[0]
        assert sqlstate(error) == "25P03" or native is None or native.closed
        assert sink.finish(wait=0).stopped.reason == "stop"


def test_lost_keeper_connection_recovers_before_the_horizon(claim):
    sink = sessions.TurnExecution(claim, started=monotonic())
    first = Event()
    resume = Event()
    renewed = Event()
    pids = []
    failures = []
    original = AgentTurn.renew_claims

    def interrupt(claims):
        connection.ensure_connection()
        pids.append(connection.connection.info.backend_pid)
        if len(pids) == 1:
            first.set()
            assert resume.wait(2)
        try:
            result = original(claims)
        except (DatabaseError, InterfaceError) as error:
            failures.append(error)
            raise
        if result[claim.turn_id, claim.attempt][0] == models.Renewal.RENEWED:
            renewed.set()
        return result

    with (
        patch.object(AgentTurn, "renew_claims", interrupt),
        drivers.live_keeper() as keeper,
        drivers.registered(keeper, sink),
    ):
        assert first.wait(2)
        try:
            terminate_contender(pids[0])
        finally:
            resume.set()
        assert renewed.wait(2) and failures and pids[0] != pids[1]
        assert sqlstate(failures[0]) in (None, "57P01")
        sink.require_live()


def test_sweep_discards_a_terminated_connection(claim):
    failures = []

    def interrupted(execute, sql, params, many, context):
        if "MAX(" in sql and AgentTurn._meta.db_table in sql:
            with database_timeout(
                timedelta(milliseconds=80), setting="idle_in_transaction_session_timeout", restore=False
            ):
                sleep(0.2)
                try:
                    return execute(sql, params, many, context)
                except (DatabaseError, InterfaceError) as error:
                    failures.append((sqlstate(error), connection.connection))
                    raise
        return execute(sql, params, many, context)

    with connection.execute_wrapper(interrupted):
        assert AgentSession.objects.sweep_turns() == {}
    (failure,) = failures
    state, native = failure
    assert state == "25P03" or native is None or native.closed
    assert connection.connection is None


def test_renewal_never_rechecks_the_creator_reference(session, claim):
    with drivers.hold(type(session.user), claim.turn.created_by_id):
        assert renew(claim) == [models.Renewal.RENEWED]


def test_busy_round_retries_within_a_second(claim):
    times = []
    busy = Event()
    renewed = Event()
    original = AgentTurn.renew_claims

    def observe(claims):
        result = original(claims)
        times.append(monotonic())
        (busy if result[claim.turn_id, claim.attempt][0] == models.Renewal.BUSY else renewed).set()
        return result

    sink = sessions.TurnExecution(claim, started=monotonic())
    with (
        patch.object(AgentTurn, "renew_claims", observe),
        drivers.live_keeper(renew=5, busy_retry=1) as keeper,
        drivers.registered(keeper, sink),
    ):
        with drivers.hold(AgentTurn, claim.turn_id):
            keeper.wake()
            assert busy.wait(1)
        assert renewed.wait(1.5)
        assert 0.95 <= times[1] - times[0] < 1.5


def test_stop_during_renewal(session, claim):
    waiting = []
    actor = session.user

    def stop(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if "FOR NO KEY UPDATE" in sql:
            future, pid = submit(pool, lambda: session.stop_turns([claim.turn_id], actor=actor))
            wait_for_lock(pid, future)
            waiting.append(future)
        return result

    with ThreadPoolExecutor(1) as pool, connection.execute_wrapper(stop):
        assert renew(claim) == [models.Renewal.RENEWED]
        waiting[0].result(timeout=2)
    assert renew(claim) == [models.Renewal.STOP_REQUESTED]


def test_committed_stop_is_seen_in_the_same_round(session, claim):
    skipped, committed = Event(), Event()

    def pause(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if "FOR NO KEY UPDATE" in sql:
            skipped.set()
            assert committed.wait(1.5)
        return result

    def renew_paused():
        with connection.execute_wrapper(pause):
            return renew(claim)

    with ThreadPoolExecutor(1) as pool:
        with transaction.atomic():
            session.stop_turns([claim.turn_id])
            future, _ = submit(pool, renew_paused)
            assert skipped.wait(1)
        committed.set()
        assert future.result(timeout=2) == [models.Renewal.STOP_REQUESTED]


def test_sweep_holding_an_expired_row_gives_expired(claim):
    drivers.expire(claim.turn)
    with ThreadPoolExecutor(1) as pool, transaction.atomic():
        locked = AgentSession._base_manager.select_for_update().get(pk=claim.session_id)
        assert locked.expire_turn(claim.turn_id)
        result, _ = submit(pool, lambda: renew(claim))
        assert result.result(timeout=2) == [models.Renewal.EXPIRED]


def test_renewal_leaves_expired_rows_available_to_the_sweep(claim):
    drivers.expire(claim.turn)

    def expire():
        with transaction.atomic():
            locked = AgentSession._base_manager.select_for_update().get(pk=claim.session_id)
            return locked.expire_turn(claim.turn_id)

    def sweep(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if "FOR NO KEY UPDATE" in sql:
            future, _ = submit(pool, expire)
            assert future.result(timeout=1)
        return result

    with ThreadPoolExecutor(1) as pool, connection.execute_wrapper(sweep):
        assert renew(claim) == [models.Renewal.ENDED]


def test_native_guard_busy_during_renewal_is_a_proven_refusal(claim):
    sink = sessions.TurnExecution(claim, started=monotonic())
    with actor_context(claim.principal):
        admission = sink.open_call("guard", title="write", raw_input={})
        sink.dispatch(admission, call_id="guard", tool="write", args={})
        with (
            drivers.stall_after_lock(0.6) as locked,
            drivers.live_keeper() as keeper,
            drivers.registered(keeper, sink),
        ):
            assert locked.wait(1)
            with pytest.raises(ToolError, match=protocol.TOOL_BUSY), transaction.atomic():
                sink.guard_mutation(admission=admission)
            sink({"sessionUpdate": "tool_call_update", "toolCallId": "guard", "status": "failed"})
            assert sink._calls["guard"].state.name == "SETTLED"
            assert sink.finish(wait=0).stopped is None


@pytest.mark.slow
def test_blocked_tool_keeps_stopping_unrenewed_until_expiry(session):
    turn = session.post("Block")
    session.post("Wait behind the blocked call")
    release, entered = Event(), Event()

    with (
        drivers.short_turn_lease(1.6),
        drivers.live_keeper() as keeper,
        drivers.async_runner(during=drivers.blocked_tool(release, entered=entered)),
        ThreadPoolExecutor(1) as pool,
    ):
        future, _ = submit(pool, lambda: sessions.run_next_turn(session.pk))
        try:
            assert entered.wait(2)
            sleep(0.35)
            turn.refresh_from_db()
            assert turn.deadline_at - turn.started_at > models.TURN_LEASE
            session.cancel_turn(turn)
            before = turn.deadline_at
            keeper.wake()
            sleep(0.25)
            turn.refresh_from_db()
            assert turn.status == models.TurnStatus.STOPPING and turn.deadline_at == before
            assert not future.done() and not session.claim_turn()
            sleep(1.45)
            assert drivers.sweep()["expired"] == 1
        finally:
            release.set()
        future.result(timeout=2)
    turn.refresh_from_db()
    assert turn.status == models.TurnStatus.CANCELED
    assert turn.effective_updates()[-1]["rawOutput"] == protocol.TOOL_RESULT_UNKNOWN


@pytest.mark.slow
@pytest.mark.parametrize(
    "pool",
    [
        "threads",
        pytest.param(
            "prefork",
            marks=pytest.mark.skipif(
                billiard.get_start_method() != "fork",
                reason="Spawned billiard children cannot import the inline worker's python -c task.",
            ),
        ),
    ],
)
def test_warm_shutdown_keeps_renewing(session, pool, tmp_path):
    """Only a disposable Celery app, the isolated test database and an in-memory broker."""
    turn = session.post("Drain")
    script = """
import os, signal, sys, time
from pathlib import Path
from unittest.mock import patch
import django
from django.conf import settings
from django.db import connections
from celery import Celery
from celery.signals import worker_ready, worker_shutting_down

pool, db, session_id, marker = sys.argv[1:]
settings.DATABASES["default"]["NAME"] = db
django.setup()
from angee.agents import sessions
from angee.agents.testing import drivers

app = Celery("lease_test", broker="memory://", fixups=[])
app.conf.update(worker_enable_remote_control=False, task_ignore_result=True)
parent = os.getpid()
marker = Path(marker)

@worker_shutting_down.connect
def shutting_down(how, **kwargs):
    if how == "Warm":
        marker.touch()

def drain(active, running, emit):
    os.kill(parent, signal.SIGTERM)
    until = time.monotonic() + 2
    while not marker.exists():
        assert time.monotonic() < until
        time.sleep(0.01)
    time.sleep(0.9)

@app.task
def trial():
    sessions.keeper.renew = 0.1
    runner = drivers.FakeRunner()
    runner.during_turn = drain
    with drivers.short_turn_lease(1.6), patch.object(drivers.PydanticAIRuntime, "session_runner", return_value=runner):
        sessions.run_next_turn(int(session_id))

@worker_ready.connect
def ready(**kwargs):
    trial.delay()

connections.close_all()
app.Worker(pool=pool, concurrency=1, without_gossip=True, without_mingle=True, without_heartbeat=True).start()
"""
    marker = tmp_path / "warm"
    run = subprocess.run(
        [sys.executable, "-c", script, pool, connection.settings_dict["NAME"], str(session.pk), str(marker)],
        env=dict(os.environ, CELERY_BROKER_URL="memory://"),
        capture_output=True,
        # Cold subprocesses took 8.1 s (threads) and 10.2 s (prefork). Allow twice the slower run, rounded up.
        timeout=25,
        check=False,
    )
    assert run.returncode == 0 and marker.exists(), (run.stdout, run.stderr)
    turn.refresh_from_db()
    assert turn.status == models.TurnStatus.COMPLETED, run.stderr
    assert turn.deadline_at - turn.started_at > timedelta(seconds=2.2)
