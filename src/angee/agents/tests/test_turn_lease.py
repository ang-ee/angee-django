"""Database-time leases and the execution that owns a claimed turn."""

import asyncio
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from celery.utils.dispatch import Signal
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import InternalError, OperationalError, connection, connections, transaction
from django.db.models import TextField, Value
from django.db.models.functions import Cast, Now, TruncSecond
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from psycopg import errors
from rebac import actor_context, system_context
from rebac.models import PermissionAuditEvent

from angee.agents import keeper as lease_keeper
from angee.agents import models, protocol, sessions, signals
from angee.agents.models import TurnStatus
from angee.agents.runners import TurnStopped
from angee.agents.testing import drivers
from angee.agents.testing.drivers import runner as runner  # noqa: F401
from angee.agents.testing.drivers import wait_until
from angee.base import transactions
from angee.base.testing.queries import statement_body
from angee.graphql import publishing
from angee.jobs.testing import run_worker

pytestmark = pytest.mark.django_db(transaction=True)
AgentTurn = apps.get_model("agents", "AgentTurn")
AgentSession = apps.get_model("agents", "AgentSession")
LOGGER = "angee.agents.lease"


@pytest.mark.parametrize("capture_tasks", [None])  # Let session.post reach Celery's router.
def test_turn_routes_to_agents(session, settings, routed_tasks):
    settings.ANGEE_AGENT_QUEUE = "agents"
    session.post("Routed")
    assert ("agents.run_session", "agents") in routed_tasks


@pytest.fixture
def claim(session):
    session.post("Hold the slot")
    return drivers.claim(session)


def renew(*claims):
    with system_context(reason="agents.turn.lease"):
        return AgentTurn.renew_claims(claims)


def deadline(claim):
    return AgentTurn._base_manager.values_list("deadline_at", flat=True).get(pk=claim.turn_id)


@pytest.mark.parametrize("governed", [False, True])
@pytest.mark.parametrize("cap", [20, 930])
def test_claim_grants_one_lease_within_the_cap(session, governed, cap):
    binding = models.AdmissionBinding(session.agent, 1, timezone.now() + timedelta(minutes=1)) if governed else None
    session.post("Start", admission=binding)
    with drivers.governor(True), drivers.short_lease(cap):
        turn = drivers.claim(session).turn
    assert turn.deadline_at - turn.started_at == min(models.TURN_LEASE, timedelta(seconds=cap))
    assert models.TURN_LEASE == timedelta(seconds=60)


@pytest.mark.parametrize("digits", [3, 6, 0])
def test_live_and_expired_agree_at_equality(claim, digits):
    rows = AgentTurn._base_manager.filter(pk=claim.turn_id)
    stamp = {3: Now(), 6: Now() + timedelta(microseconds=123456), 0: TruncSecond(Now()) + timedelta(seconds=1)}
    with system_context(reason="fixtures.load"):
        rows.owner_update(deadline_at=stamp[digits])
    instant, text = rows.values_list("deadline_at", Cast("deadline_at", TextField())).get()
    if connection.vendor == "sqlite":
        assert len(text.partition(".")[2]) == digits
    # A Now() stamp is .SSS, its Python value is .SSS000. Compare both directions.
    for ms in (-1, 0, 1):
        now = Value(instant + timedelta(milliseconds=ms))
        assert rows.filter(AgentTurn.live_q(now=now)).exists() == (ms < 0)
        assert rows.filter(AgentTurn.expired_q(now=now)).exists() == (ms >= 0)
    if connection.vendor == "sqlite":
        other = Value(text[:19] + f".{round(instant.microsecond / 1000):03d}")
        assert rows.filter(AgentTurn.expired_q(now=other)).exists()
        assert not rows.filter(AgentTurn.live_q(now=other)).exists()


def test_renewal_classifies_every_exact_claim(session, claim):
    def another():
        other = AgentSession.objects.start(session.agent, user=session.user, context={})
        other.post("Other")
        return drivers.claim(other)

    stopped, expired, ended, stale = (another() for _ in range(4))
    stopped.turn.session.cancel_turn(stopped.turn)
    drivers.expire(stopped.turn)
    drivers.expire(expired.turn)
    ended.turn.session.settle_turn(ended)
    before = {c.turn_id: deadline(c) for c in (claim, stopped, expired, ended, stale)}
    missing = replace(claim, turn_id=-1)
    wrong_attempt = replace(claim, attempt=2, token=stale.token)
    # The right token on the wrong row must never satisfy a cartesian IN filter.
    wrong_token = replace(stale, token=claim.token)
    batch = (claim, stopped, expired, ended, missing, wrong_attempt, wrong_token)
    sleep(0.005)
    results = renew(*batch)
    assert len(results) == len(batch)
    for item, expected in zip(
        batch, ("renewed", "stop_requested", "expired", "ended", "deleted", "superseded", "superseded"), strict=True
    ):
        result, remaining = results[item.turn_id, item.attempt]
        assert result.value == expected
        if item == claim:
            assert timedelta() < remaining <= models.TURN_LEASE
            assert deadline(item) > before[item.turn_id]
        else:
            assert remaining is None
    for item in (stopped, expired, ended, stale):
        assert deadline(item) == before[item.turn_id]


def test_renewal_rejects_duplicates_and_oversized_batches(claim, django_assert_num_queries):
    with system_context(reason="agents.turn.lease"), django_assert_num_queries(0):
        for batch in ([claim, replace(claim, token=uuid4())], [replace(claim, turn_id=n) for n in range(101)]):
            with pytest.raises(ValueError):
                AgentTurn.renew_claims(batch)
        assert AgentTurn.renew_claims([]) == {}


def test_renewal_requires_autocommit_and_its_own_transaction(claim, django_assert_num_queries):
    with system_context(reason="agents.turn.lease"):
        with transaction.atomic(), django_assert_num_queries(0), pytest.raises(RuntimeError, match="autocommit"):
            AgentTurn.renew_claims([claim])
        transaction.set_autocommit(False)
        try:
            with django_assert_num_queries(0), pytest.raises(RuntimeError, match="autocommit"):
                AgentTurn.renew_claims([claim])
        finally:
            transaction.rollback()
            transaction.set_autocommit(True)
        sleep(0.005)
        AgentTurn.renew_claims([claim])

    def read():
        try:
            return deadline(claim)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(read).result(timeout=2) == deadline(claim) > claim.turn.deadline_at


def test_renewal_requires_the_lease_scope(claim, django_assert_num_queries):
    with django_assert_num_queries(0), pytest.raises(PermissionDenied):
        AgentTurn.renew_claims([claim])
    with system_context(reason="agents.session.claim"), django_assert_num_queries(0), pytest.raises(PermissionDenied):
        AgentTurn.renew_claims([claim])


def execution_clock(start, monkeypatch, *, local=0):
    """Step database time independently of the task and keeper's monotonic clock."""
    ticks = drivers.database_clock(start, monkeypatch)
    ticks["local"] = local
    for owner in (sessions, lease_keeper):
        monkeypatch.setattr(owner, "monotonic", lambda: ticks["local"])
    return ticks


@pytest.fixture
def clock(claim, monkeypatch):
    return execution_clock(claim.turn.started_at, monkeypatch)


def serve_until(keeper, clock, end):
    """Advance to each requested wakeup, including work due exactly at end."""

    def wait(delay):
        assert delay > 0
        when = clock["local"] + delay
        if when > end:
            keeper.close()
        else:
            clock.update(local=when, db=when)

    with system_context(reason=models.LEASE_REASON), patch.object(keeper.doorbell, "wait", wait):
        keeper._serve()


def test_stop_poll_interrupts_a_silent_runner(session, claim, clock):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=0)
    entered = Event()

    async def silent():
        async with sink.runner(30) as work, work:
            entered.set()
            await asyncio.Future()

    with drivers.registered(keeper, sink), ThreadPoolExecutor(1) as pool:
        task = pool.submit(asyncio.run, silent())
        try:
            assert entered.wait(2)
            session.cancel_turn(claim.turn)
            serve_until(keeper, clock, 1)
            assert clock["local"] == 1
            with pytest.raises(TurnStopped, match="stop"):
                task.result(timeout=2)
        finally:
            sink.interrupt("shutdown")


def test_stop_poll_is_one_turn_select(session, claim, django_assert_num_queries):
    with django_assert_num_queries(0), pytest.raises(PermissionDenied):
        AgentTurn.stop_requests([claim])
    session.cancel_turn(claim.turn)
    before = deadline(claim)
    with system_context(reason=models.LEASE_REASON):
        with transaction.atomic(), django_assert_num_queries(0), pytest.raises(RuntimeError, match="autocommit"):
            AgentTurn.stop_requests([claim])
        with CaptureQueriesContext(connection) as queries:
            assert AgentTurn.stop_requests([claim, replace(claim, turn_id=-1)]) == {claim.key}
    (read,) = [statement_body(q["sql"]) for q in queries if AgentTurn._meta.db_table in q["sql"]]
    assert read.startswith("SELECT") and " FOR " not in read and '"updates"' not in read
    assert not any(statement_body(q["sql"]).startswith("UPDATE") for q in queries)
    if connection.vendor == "sqlite":
        assert [statement_body(q["sql"]) for q in queries] == [read]
    assert deadline(claim) == before


@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL transaction-local timeouts")
def test_stop_poll_timeout_is_transaction_local(claim):
    with system_context(reason=models.LEASE_REASON), CaptureQueriesContext(connection) as queries:
        assert AgentTurn.stop_requests([claim]) == set()
    begin, idle, limit, read, commit = [q["sql"] for q in queries]
    assert begin == "BEGIN" and commit == "COMMIT"
    assert "idle_in_transaction_session_timeout" in idle and "2000" in idle
    assert "statement_timeout" in limit and "500" in limit
    assert all("set_config" in sql and "true" in sql.lower() for sql in (idle, limit))
    assert AgentTurn._meta.db_table in read


def test_stop_poll_ignores_a_superseded_attempt(session, claim):
    with system_context(reason=models.LEASE_REASON):
        assert AgentTurn.stop_requests([claim]) == set()
    session.cancel_turn(claim.turn)
    stale = [replace(claim, attempt=claim.attempt + 1), replace(claim, token=uuid4())]
    with system_context(reason=models.LEASE_REASON):
        assert AgentTurn.stop_requests(stale) == set()


def spend_poll_timeout(clock):
    when = clock["local"] + models.TURN_STOP_POLL_TIMEOUT.total_seconds()
    clock.update(local=when, db=when)


def test_due_renewal_runs_before_a_due_poll(claim, clock):
    keeper = lease_keeper.TurnKeeper()
    events = []
    original = AgentTurn.renew_claims

    def renew_batch(claims):
        events.append(("renew", clock["local"]))
        return original(claims)

    def poll(claims):
        events.append(("poll", clock["local"]))
        spend_poll_timeout(clock)
        return set()

    with (
        drivers.registered(keeper, sessions.TurnExecution(claim, started=0)),
        patch.object(AgentTurn, "renew_claims", renew_batch),
        patch.object(AgentTurn, "stop_requests", poll),
    ):
        serve_until(keeper, clock, 5)
    assert events == [("poll", n) for n in range(1, 5)] + [("renew", 5)]


@pytest.mark.parametrize("renew_at", [2.25, 2.5, 2.75])
def test_poll_is_skipped_inside_the_renewal_budget(claim, clock, renew_at):
    keeper = lease_keeper.TurnKeeper(renew=renew_at)
    polls = []

    def poll(claims):
        polls.append(clock["local"])
        spend_poll_timeout(clock)
        return set()

    with (
        drivers.registered(keeper, sessions.TurnExecution(claim, started=0)),
        patch.object(AgentTurn, "stop_requests", poll),
    ):
        serve_until(keeper, clock, renew_at)
    assert polls == [1]
    assert deadline(claim) == claim.turn.started_at + models.TURN_LEASE + timedelta(seconds=renew_at)


def test_wake_and_busy_retry_still_renew(claim, clock):
    keeper = lease_keeper.TurnKeeper(busy_retry=0.25)
    times = []

    def renew_batch(claims):
        times.append(clock["local"])
        if len(times) == 1:
            return {claim.key: (models.Renewal.BUSY, None)}
        return {}

    def poll(claims):
        keeper.wake()
        spend_poll_timeout(clock)
        return set()

    with (
        drivers.registered(keeper, sessions.TurnExecution(claim, started=0)),
        patch.object(AgentTurn, "renew_claims", renew_batch),
        patch.object(AgentTurn, "stop_requests", poll),
    ):
        serve_until(keeper, clock, 1.75)
    assert times == [1.5, 1.75]


def test_stop_poll_only_interrupts_the_sampled_registration(claim, clock):
    keeper = lease_keeper.TurnKeeper()
    sampled = sessions.TurnExecution(claim, started=0)
    replacement = sessions.TurnExecution(claim, started=0)

    def poll(claims):
        keeper.unregister(sampled)
        keeper.register(replacement)
        return {claim.key}

    keeper.register(sampled)
    with patch.object(AgentTurn, "stop_requests", poll), patch.object(sampled, "interrupt") as interrupt:
        serve_until(keeper, clock, 1)
        interrupt.assert_called_once_with("stop")
        replacement.require_live()
    keeper.unregister(replacement)


def test_interrupt_failure_is_isolated_per_execution(claim, clock, caplog):
    keeper = lease_keeper.TurnKeeper()
    seen = []

    class Observed(sessions.TurnExecution):
        def interrupt(self, reason):
            seen.append((self.claim.key, reason, keeper.lock.locked()))
            if self is first:
                raise RuntimeError("Broken runner")
            super().interrupt(reason)

    first = Observed(claim, started=0)
    second = Observed(replace(claim, turn_id=-1), started=0)

    def poll(claims):
        assert not keeper.lock.locked()
        return {item.key for item in claims}

    with (
        drivers.registered(keeper, first),
        drivers.registered(keeper, second),
        patch.object(AgentTurn, "stop_requests", poll),
    ):
        serve_until(keeper, clock, 1)
        with pytest.raises(TurnStopped, match="stop"):
            second.require_live()
    assert seen == [(claim.key, "stop", False), (second.claim.key, "stop", False)]
    assert "Broken runner" in caplog.text


def test_stop_poll_failure_leaves_renewal_running(claim, clock, caplog):
    keeper = lease_keeper.TurnKeeper()
    error = OperationalError("Stop read failed")
    error.__cause__ = errors.ConnectionFailure()
    original = connection.connection
    with (
        drivers.registered(keeper, sessions.TurnExecution(claim, started=0)),
        patch.object(AgentTurn, "stop_requests", side_effect=error),
    ):
        serve_until(keeper, clock, 5)
    assert "Stop read failed" in caplog.text
    assert connection.connection is not original
    assert deadline(claim) == claim.turn.started_at + models.TURN_LEASE + timedelta(seconds=5)


def test_stop_poll_failure_logs_once_then_summarizes_until_recovery(claim, clock, caplog):
    keeper = lease_keeper.TurnKeeper()

    def poll(claims):
        if clock["local"] == 12:
            return set()
        raise OperationalError("Unavailable")

    with (
        drivers.registered(keeper, sessions.TurnExecution(claim, started=0)),
        patch.object(AgentTurn, "stop_requests", poll),
    ):
        serve_until(keeper, clock, 14)
    records = [r for r in caplog.records if r.name == LOGGER]
    assert [bool(r.exc_info) for r in records] == [True, False, False, True]
    assert [r.poll_failures for r in records if not r.exc_info] == [5, 9]


def test_clock_step_after_update_cannot_outlive_the_sweep(claim, clock):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=0)

    def step(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if statement_body(sql).startswith("UPDATE") and AgentTurn._meta.db_table in sql:
            clock["db"] -= 30
        return result

    with drivers.registered(keeper, sink):
        clock.update(db=5, local=5)
        with connection.execute_wrapper(step):
            failed = drivers.lease_round(keeper)
        assert clock["db"] == -25
        first = sink._horizon
        clock.update(db=10, local=10)
        assert drivers.lease_round(keeper).renewed == 1
        assert deadline(claim) == claim.turn.started_at + timedelta(seconds=70)
        clock.update(db=71, local=71)
        assert drivers.sweep()["expired"] == 1
        with pytest.raises(TurnStopped, match="horizon"):
            sink.require_live()
        assert failed.failed_batches == 1 and first == 59


@pytest.mark.parametrize("lost_reply", [False, True], ids=["confirmed", "commit_then_error"])
def test_earlier_database_deadline_shortens_the_horizon(claim, clock, lost_reply):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=0)
    with drivers.registered(keeper, sink):
        clock.update(db=35, local=35)
        assert drivers.lease_round(keeper).renewed == 1
        assert sink._horizon == 94
        clock.update(db=10, local=40)
        if lost_reply:
            with (
                system_context(reason=models.LEASE_REASON),
                drivers.fail_once(transaction.get_connection(), "commit", OperationalError, after=True),
            ):
                assert keeper.round().failed_batches == 1
        else:
            assert drivers.lease_round(keeper).renewed == 1
        assert deadline(claim) == claim.turn.started_at + timedelta(seconds=70)
        clock.update(db=71, local=71)
        assert drivers.sweep()["expired"] == 1
        with pytest.raises(TurnStopped, match="horizon"):
            sink.require_live()
        assert sink._horizon <= 69


@pytest.mark.parametrize("observer", ["checkpoint", "liveness", "settlement"])
def test_expiry_before_clock_correction_prevents_renewal(session, claim, clock, observer):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=0)
    with drivers.registered(keeper, sink):
        clock.update(db=60.1, local=1)
        if observer == "checkpoint":
            with pytest.raises(TurnStopped, match="lost"):
                sink.checkpoint()
        elif observer == "liveness":
            assert not AgentTurn.claim_is_live(claim)
        else:
            assert session.settle_turn(claim) == models.SettleResult.REFUSED
        clock.update(db=58.1, local=2)
        assert drivers.lease_round(keeper).renewed == 0
        assert deadline(claim) == claim.turn.deadline_at
        assert session.settle_turn(claim) == models.SettleResult.REFUSED
        clock.update(db=61, local=3)
        assert drivers.sweep()["expired"] == 1


def test_settlement_retry_cannot_publish_after_keeper_confirms_expiry(session, runner, monkeypatch):
    turn = session.post("Frozen answer")

    def expire_during_backoff(delay):
        (sink,) = sessions.keeper.executions.values()
        frozen = sink.finish(wait=0)
        ticks = drivers.database_clock(sink.claim.turn.started_at, monkeypatch)
        ticks["db"] = 60.1
        assert drivers.lease_round(sessions.keeper).lost == 1
        assert sink.finish(wait=0) is frozen and frozen.stopped is None
        ticks["db"] = 58.1

    with (
        drivers.fail_once(AgentSession, "settle_turn", OperationalError, after=False),
        patch.object(sessions, "time") as backoff,
    ):
        backoff.sleep.side_effect = expire_during_backoff
        sessions.run_next_turn(session.pk)
    backoff.sleep.assert_called_once()
    turn.refresh_from_db()
    assert turn.status == TurnStatus.RUNNING
    assert not turn.text and not turn.updates and not turn.usage


@pytest.mark.parametrize("local_loss", [False, True])
def test_confirmed_expiry_retires_only_that_registration(claim, clock, local_loss):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=0)
    with drivers.registered(keeper, sink):
        if local_loss:
            sink._lose("uncertain")
            clock.update(db=0.05, local=0.05)
            assert drivers.lease_round(keeper).renewed == 1
        clock.update(db=60.1, local=1)
        assert drivers.lease_round(keeper).lost == 1
        before = deadline(claim)
        clock.update(db=58.1, local=2)
        assert drivers.lease_round(keeper).renewed == 0
        assert deadline(claim) == before
        with pytest.raises(TurnStopped, match="uncertain" if local_loss else "lost"):
            sink.require_live()


def test_rollback_only_renewal_does_not_advance_the_horizon(claim, clock):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=0)
    clock.update(db=55, local=55)

    def rollback(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if statement_body(sql).startswith("SELECT") and '"claim_token"' in sql.partition(" FROM ")[0]:
            assert connection.savepoint_ids
            transaction.set_rollback(True)
        return result

    with drivers.registered(keeper, sink):
        with connection.execute_wrapper(rollback):
            record = drivers.lease_round(keeper)
        assert deadline(claim) == claim.turn.deadline_at
        assert record.failed_batches == 1 and record.renewed == 0
        assert sink._horizon == 59
        clock.update(db=61, local=61)
        assert drivers.sweep()["expired"] == 1
        with pytest.raises(TurnStopped, match="horizon"):
            sink.require_live()


def test_renewal_leaves_all_local_limits_to_commit(claim):
    with patch.object(models, "database_timeout", wraps=transactions.database_timeout) as limit:
        renew(claim)
    assert len(limit.call_args_list) == 3
    assert all(call.kwargs.get("restore") is False for call in limit.call_args_list)


def test_expired_rows_are_excluded_from_the_lock_read(claim):
    drivers.expire(claim.turn)
    with CaptureQueriesContext(connection) as captured:
        assert renew(claim)[claim.key] == (models.Renewal.EXPIRED, None)
    # An empty lock set skips the update entirely, even on SQLite.
    assert not any(
        statement_body(q["sql"]).startswith("UPDATE") and AgentTurn._meta.db_table in q["sql"] for q in captured
    )


@pytest.mark.parametrize("kind", ["expired", "cap", "stopping"])
def test_renewal_never_revives_never_passes_the_cap_never_extends_stopping(session, claim, kind):
    if kind == "expired":
        drivers.expire(claim.turn)
    elif kind == "stopping":
        session.cancel_turn(claim.turn)
    before = deadline(claim)
    with drivers.short_lease(25):
        result, _ = renew(claim)[claim.turn_id, claim.attempt]
    if kind == "cap":
        assert result == models.Renewal.RENEWED
        assert deadline(claim) == claim.turn.started_at + timedelta(seconds=25)
    else:
        assert result == (models.Renewal.EXPIRED if kind == "expired" else models.Renewal.STOP_REQUESTED)
        assert deadline(claim) == before


def test_renewal_reads_no_transcript_and_publishes_nothing(claim):
    with system_context(reason="fixtures.load"):
        AgentTurn._base_manager.filter(pk=claim.turn_id).owner_update(updates=["x" * (8 * 1024**2)])
    publishing.connect_change_publishers()
    with (
        system_context(reason="agents.turn.lease"),
        CaptureQueriesContext(connection) as queries,
        patch.object(publishing, "broadcast_group") as broadcast,
    ):
        AgentTurn.renew_claims([claim])
    broadcast.assert_not_called()
    statements = [statement_body(q["sql"]) for q in queries if AgentTurn._meta.db_table in q["sql"]]
    assert all('"updates"' not in sql and " JOIN " not in sql for sql in statements)
    reads = [sql for sql in statements if sql.startswith("SELECT")]
    assert len(reads) == 2 and all('"prompt"' not in sql for sql in reads)
    (write,) = [sql for sql in statements if sql.startswith("UPDATE")]
    assert 'SET "deadline_at" =' in write and '"updated_at"' not in write
    assert AgentTurn._base_manager.values_list("updated_at", flat=True).get(pk=claim.turn_id) == claim.turn.updated_at


def test_validation_narrowing_keeps_creation_and_extension_rules(session, claim):
    with pytest.raises((PermissionDenied, ValidationError)):
        AgentTurn(session=session, index=99, prompt="Bypass").save()
    assert not AgentTurn.has_persistence_validation(reason="agents.turn.lease")
    original = AgentTurn.validate_persistence
    seen = []

    def extended(self, previous, **kwargs):
        seen.append(previous.pk)
        original(self, previous, **kwargs)

    with patch.object(AgentTurn, "validate_persistence", extended):
        assert AgentTurn.has_persistence_validation(reason="agents.turn.lease")
        renew(claim)
    assert seen == [claim.turn_id]


@pytest.mark.parametrize("rounds", [1, 7])
def test_renewal_extends_across_several_lease_periods(session, runner, monkeypatch, rounds):
    turn = session.post("Quiet")
    started = monotonic()
    ticks = execution_clock(timezone.now(), monkeypatch, local=started)
    step = models.TURN_LEASE / 2

    def renew_during_turn(active, running, emit):
        for index in range(1, rounds + 1):
            elapsed = (step * index).total_seconds()
            ticks.update(db=elapsed, local=started + elapsed)
            emit.require_live()
            assert drivers.lease_round(sessions.keeper).renewed == 1

    runner.during_turn = renew_during_turn
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == TurnStatus.COMPLETED
    assert turn.deadline_at - turn.started_at == step * rounds + models.TURN_LEASE


def test_liveness_reports_both_facts(claim, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    execution = sessions.TurnExecution(claim, started=monotonic() - 61)
    with pytest.raises(TurnStopped, match="horizon") as error:
        execution.require_live()
    with execution._lock:
        facts = execution._liveness_locked()
    assert facts.cause is error.value and not facts.first
    assert [record.message for record in caplog.records if record.name == LOGGER] == [
        f"Agent turn {claim.turn_id} attempt {claim.attempt} ended locally (horizon)."
    ]
    other = sessions.TurnExecution(claim, started=monotonic() - 61)
    with other._lock:
        facts = other._liveness_locked()
        assert facts.first and facts.cause.reason == "horizon"
        assert not other._liveness_locked().first


@pytest.mark.parametrize("phase", ["admission", "dispatch", "guard", "checkpoint"])
def test_transition_check_and_state_change_share_one_acquisition(claim, phase):
    sink = sessions.TurnExecution(claim, started=monotonic())
    with actor_context(claim.principal):
        if phase in ("dispatch", "guard"):
            handle = sink.open_call("id", title="write", raw_input={})
            if phase == "guard":
                sink.dispatch(handle, call_id="id", tool="write", args={})
        injected = Event()
        read = AgentTurn.live_claim_status

        def lose(current):
            result = read(current)
            # Admission checks again after committing the opening. Interrupt that decision, not the append.
            if phase != "admission" or not connection.in_atomic_block:
                assert result == TurnStatus.RUNNING
                injected.set()
                with ThreadPoolExecutor(1) as pool:
                    pool.submit(sink.apply_renewal, models.Renewal.EXPIRED, None, began=monotonic()).result(timeout=1)
            return result

        with patch.object(AgentTurn, "live_claim_status", lose), pytest.raises(TurnStopped, match="lost"):
            if phase == "admission":
                sink.open_call("id", title="write", raw_input={})
            elif phase == "dispatch":
                sink.dispatch(handle, call_id="id", tool="write", args={})
            elif phase == "guard":
                with transaction.atomic():
                    sink.guard_mutation(admission=handle)
            else:
                sink.checkpoint()
    assert injected.is_set()
    if phase != "checkpoint":
        assert sink._calls["id"].state.name == ("WITHDRAWN" if phase == "guard" else "PROPOSED")


def test_final_entry_check_follows_the_agent_lookup(session, runner, monkeypatch):
    turn = session.post("Lookup")
    now = monotonic()
    monkeypatch.setattr(sessions, "monotonic", lambda: now)
    backend = session.agent.runtime_backend
    original = type(backend).session_runner

    def lookup(self):
        nonlocal now
        now += 60
        return original(self)

    with patch.object(drivers.PydanticAIRuntime, "session_runner", lookup):
        sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert not runner.prompts
    assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_LOST_MESSAGE)


def test_horizon_seed_late_renewal_and_busy_through_expiry(claim, monkeypatch):
    now = monotonic()
    monkeypatch.setattr(sessions, "monotonic", lambda: now)
    sink = sessions.TurnExecution(claim, started=now - 2)
    assert sink._horizon == now + 57
    sink.apply_renewal(models.Renewal.RENEWED, timedelta(seconds=60), began=now)
    assert sink._horizon == now + 59
    sink.apply_renewal(models.Renewal.RENEWED, timedelta(seconds=15), began=now)
    assert sink._horizon == now + 14
    now += 13
    sink.apply_renewal(models.Renewal.BUSY, None, began=now)
    sink.apply_renewal(None, None, began=now)
    sink.require_live()
    now += 1
    sink.apply_renewal(models.Renewal.RENEWED, timedelta(seconds=60), began=now)
    with pytest.raises(TurnStopped, match="horizon"):
        sink.require_live()


def test_silent_completion_across_the_horizon_does_not_settle_completed(session, runner, monkeypatch):
    turn = session.post("Silent")
    now = monotonic()
    monkeypatch.setattr(sessions, "monotonic", lambda: now)

    def silent(*args):
        nonlocal now
        now += 60

    runner.during_turn = silent
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_LOST_MESSAGE)


def test_finish_appends_closings_before_building_the_batch(claim):
    sink = sessions.TurnExecution(claim, started=monotonic())
    with actor_context(claim.principal):
        handle = sink.open_call("sent", title="write", raw_input={})
        sink.dispatch(handle, call_id="sent", tool="write", args={})
        sink(drivers.tool_call_updates("proposal", "other")[0])
        sink.apply_renewal(models.Renewal.STOP_REQUESTED, None, began=monotonic())
        with pytest.raises(TurnStopped, match="stop"), transaction.atomic():
            sink.guard_mutation(admission=handle)
    first = sink.finish(wait=0)
    assert first is sink.finish(wait=0)
    tail = [json.loads(item) for item in first.journal.items[-2:]]
    assert [(item["toolCallId"], item["rawOutput"]) for item in tail] == [
        ("sent", protocol.TOOL_NOT_APPLIED),
        ("other", protocol.TOOL_NOT_APPLIED),
    ]
    with pytest.raises(RuntimeError, match="closed"):
        sink({"late": True})


@pytest.mark.parametrize("reason", ["stop", "lost", "horizon", "uncertain"])
def test_first_recorded_cause_wins_at_settlement(session, runner, reason):
    turn = session.post("First cause")

    def end(active, running, emit):
        if reason == "stop":
            active.stop_turns([running.pk], actor=session.user)
            emit.apply_renewal(models.Renewal.STOP_REQUESTED, None, began=monotonic())
        elif reason == "lost":
            emit.apply_renewal(models.Renewal.SUPERSEDED, None, began=monotonic())
        else:
            emit._lose(reason)
        raise TurnStopped("invalid")

    runner.during_turn = end
    with patch.object(AgentSession, "settle_turn", autospec=True, side_effect=AgentSession.settle_turn) as settle:
        sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    if reason == "lost":
        settle.assert_not_called()
        assert turn.status == TurnStatus.RUNNING
    else:
        assert settle.call_args.kwargs["stopped"].reason == reason
        if reason == "stop":
            assert turn.status == TurnStatus.CANCELED
        else:
            assert turn.status == TurnStatus.FAILED
            assert turn.error == (
                protocol.TURN_LOST_MESSAGE if reason == "horizon" else protocol.TURN_PROGRESS_UNSAVED_MESSAGE
            )


def test_loss_during_settlement_changes_nothing(session, runner, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    turn = session.post("Persist")
    confirmed = runner.outcome.usage.copy()
    settle = AgentSession.settle_turn

    def race(active, claim, *args, **kwargs):
        (sink,) = sessions.keeper.executions.values()
        frozen = sink.finish(wait=0)
        sink.apply_renewal(models.Renewal.ENDED, None, began=monotonic())
        assert frozen is sink.finish(wait=0) and frozen.stopped is None
        runner.outcome.usage.clear()
        assert kwargs["usage"] is frozen.usage and frozen.usage == confirmed
        return settle(active, claim, *args, **kwargs)

    with patch.object(AgentSession, "settle_turn", race):
        sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == TurnStatus.COMPLETED
    assert turn.usage == confirmed
    assert not any("ended locally" in record.message for record in caplog.records)


def test_registration_failure_then_success(session, runner):
    first = session.post("Fail startup")
    second = session.post("Recover")
    with drivers.live_keeper() as keeper:
        with drivers.failing_thread_start():
            sessions.run_next_turn(session.pk)
        first.refresh_from_db()
        assert first.status == TurnStatus.FAILED and not keeper.executions
        assert first.error == protocol.TURN_RUNTIME_FAILURE_MESSAGE
        runner.during_turn = lambda active, running, emit: wait_until(
            lambda: deadline(emit.claim) > running.deadline_at
        )
        sessions.run_next_turn(session.pk)
    second.refresh_from_db()
    assert second.status == TurnStatus.COMPLETED
    assert second.deadline_at - second.started_at > models.TURN_LEASE


@pytest.mark.parametrize("mode", ["success", "stop", "timeout", "cancel", "error", "lost", "attached", "settle"])
def test_unregister_runs_on_every_exit_after_register(session, runner, mode):
    session.post("Always detach")
    errors_by_mode = {"timeout": TimeoutError(), "cancel": asyncio.CancelledError(), "error": ValueError()}
    runner.error = errors_by_mode.get(mode)
    registered = []

    def capture(active, running, emit):
        assert emit in sessions.keeper.executions.values()
        registered.append(emit)
        if mode in ("lost", "stop"):
            raise TurnStopped(mode)

    runner.during_turn = capture
    if mode == "attached":
        with patch.object(sessions.TurnExecution, "finish", return_value=None):
            sessions.run_next_turn(session.pk)
    elif mode == "settle":
        with drivers.fail_once(AgentSession, "settle_turn", RuntimeError, after=False), pytest.raises(RuntimeError):
            sessions.run_next_turn(session.pk)
    else:
        sessions.run_next_turn(session.pk)
    assert len(registered) == 1 and not sessions.keeper.executions
    with pytest.raises(TurnStopped):
        registered[0].require_live()


@pytest.mark.slow
@pytest.mark.parametrize(
    "pool,method,delay", [("threads", "fork", 10), ("prefork", "fork", 10), ("prefork", "spawn", 0)]
)
def test_warm_shutdown_keeps_renewing(session, pool, method, delay, tmp_path, monkeypatch):
    monkeypatch.setenv("ANGEE_AGENT_QUEUE", "agents")
    turn = session.post("Drain")
    module = f"""
import os, signal
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from celery import shared_task
from celery.signals import worker_ready
from django.conf import settings
from angee.agents import sessions
from angee.agents.testing import drivers
from angee.jobs.drain import on_shutdown_requested

marker = Path("warm")
on_shutdown_requested(marker.touch, dispatch_uid="test.warm")

def during_turn(active, running, emit):
    os.kill(int(os.environ["PROBE_PARENT"]), signal.SIGTERM)
    drivers.wait_until(marker.exists)
    running.refresh_from_db(fields=["deadline_at"])
    target = running.deadline_at + timedelta(seconds=0.6)

    def renewed():
        running.refresh_from_db(fields=["deadline_at"])
        return running.deadline_at > target

    drivers.wait_until(renewed)
    Path("renewed").touch()
    emit.require_live()

@shared_task
def trial():
    sessions.keeper.renew = 0.1
    runner = drivers.FakeRunner()
    runner.during_turn = during_turn
    with patch.object(drivers.PydanticAIRuntime, "session_runner", return_value=runner):
        sessions.run_next_turn({session.pk})

@worker_ready.connect
def ready(**kwargs):
    trial.apply_async(queue=settings.ANGEE_AGENT_QUEUE)
"""
    output = run_worker(tmp_path, module, pool=pool, method=method, delay=delay, queues=["agents"])
    assert (tmp_path / "warm").exists() and "WorkerLostError" not in output, output
    assert (tmp_path / "renewed").exists(), output
    turn.refresh_from_db()
    if delay:
        assert turn.status == TurnStatus.COMPLETED, output
    else:
        assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_SHUTDOWN_MESSAGE), output
    assert turn.deadline_at - turn.started_at > models.TURN_LEASE + timedelta(seconds=0.6)


def test_drain_interrupts_outside_lock_and_renews_through_settlement(claim):
    keeper = lease_keeper.TurnKeeper()
    interrupted = []

    class Observed(sessions.TurnExecution):
        def interrupt(self, reason):
            assert not keeper.lock.locked()
            interrupted.append(self)
            super().interrupt(reason)

    first = Observed(claim, started=monotonic())
    late = Observed(replace(claim, turn_id=claim.turn_id + 1), started=monotonic())
    with drivers.registered(keeper, first):
        keeper.drain()
        assert interrupted == [first]
        with drivers.registered(keeper, late), pytest.raises(TurnStopped, match="shutdown"):
            late.require_live()
        assert interrupted == [first, late]
        assert first.finish().stopped.reason == "shutdown"
        assert drivers.lease_round(keeper).renewed == 1
        assert deadline(claim) > claim.turn.deadline_at
    assert drivers.lease_round(keeper).claims == 0


def test_registration_between_drain_flag_and_snapshot_interrupts(claim, monkeypatch):
    keeper = lease_keeper.TurnKeeper()
    monkeypatch.setattr("angee.jobs.drain.draining", lambda: True)
    sink = sessions.TurnExecution(claim, started=monotonic())
    with drivers.registered(keeper, sink), pytest.raises(TurnStopped, match="shutdown"):
        sink.require_live()


@pytest.mark.parametrize("stopping", [False, True])
def test_shutdown_settles_journal_usage_and_dispatches_only_the_next_turn(session, runner, stopping, capture_tasks):
    first = session.post("Interrupted")
    second = session.post("Next")
    capture_tasks.clear()
    update = drivers.update_chunk("Saved")
    interrupted = []

    def interrupt(active, running, emit):
        emit(update)
        if stopping:
            active.stop_turns([running.pk], actor=session.user)
        sessions.keeper.drain()
        interrupted.append(running.pk)
        emit.require_live()

    runner.during_turn = interrupt
    with drivers.live_keeper(renew=5):
        sessions.run_next_turn(session.pk)
    first.refresh_from_db()
    session.refresh_from_db()
    assert interrupted == [first.pk]
    if stopping:
        assert first.status == TurnStatus.CANCELED and not first.error
    else:
        assert first.status == TurnStatus.FAILED and first.error == protocol.TURN_SHUTDOWN_MESSAGE
        assert "server restarted" in first.error and "Check the conversation" in first.error
        assert "send your message again if" in first.error
    assert first.updates == [update] and first.usage == session.usage == runner.outcome.usage
    assert not first.text and not session.replay_state
    assert [options["kwargs"]["turn_id"] for _, options in capture_tasks] == [second.pk]


@pytest.mark.parametrize("cause", ["shutdown", "horizon", "expiry"])
def test_governed_turn_points_to_workflow_step(session, cause):
    binding = models.AdmissionBinding(session.agent, 1, timezone.now() + timedelta(minutes=1))
    turn = session.post("Workflow prompt", admission=binding)
    with drivers.governor(True):
        claim = drivers.claim(session)
    if cause == "expiry":
        drivers.expire(turn)
        assert drivers.sweep()["expired"] == 1
    else:
        session.settle_turn(claim, stopped=TurnStopped(cause))
    turn.refresh_from_db()
    assert turn.status == TurnStatus.FAILED
    assert ("server restarted" in turn.error) == (cause == "shutdown")
    assert ("stopped responding" in turn.error) == (cause != "shutdown")
    assert "workflow step" in turn.error and "send your message again" not in turn.error


@pytest.mark.parametrize("signal", ["worker_init", "worker_process_init"])
def test_keeper_thread_runs_only_in_workers(claim, signal, monkeypatch):
    keeper = lease_keeper.TurnKeeper(renew=0.05)
    monkeypatch.setattr(signals, "keeper", keeper)
    monkeypatch.setattr(signals, "worker_init", Signal())
    monkeypatch.setattr(signals, "worker_process_init", Signal())
    signals.connect()
    assert not keeper.enabled
    first = sessions.TurnExecution(claim, started=monotonic())
    duplicate = sessions.TurnExecution(claim, started=monotonic())
    with drivers.registered(keeper, first):
        with pytest.raises(RuntimeError, match="registered"):
            keeper.register(duplicate)
        keeper.unregister(duplicate)
        assert list(keeper.executions.values()) == [first]
        assert keeper.thread is None
    with patch("angee.jobs.drain.on_drain") as register:
        getattr(signals, signal).send(sender=None)
    assert register.call_args.args == (keeper.drain,)
    assert keeper.enabled and keeper.thread is None
    try:
        with drivers.registered(keeper, sessions.TurnExecution(claim, started=monotonic())):
            wait_until(lambda: deadline(claim) > claim.turn.deadline_at)
    finally:
        keeper.close()


@pytest.mark.parametrize("delayed", [True, False], ids=["before_bootstrap", "already_started"])
def test_soft_limit_during_start_never_leaves_two_keepers(claim, delayed):
    keeper = lease_keeper.TurnKeeper(renew=0.05)
    keeper.enable()
    release = Event()
    launched = []
    before = PermissionAuditEvent.objects.filter(reason=models.LEASE_REASON).count()

    class StartingThread(threading.Thread):
        """Interrupt start after native launch, on either side of bootstrap readiness."""

        def start(self):
            launched.append(self)
            super().start()
            release.wait(1)

        def is_alive(self):
            return (not delayed or release.is_set()) and super().is_alive()

        def run(self):
            if delayed:
                release.wait(1)
            super().run()

    try:
        with (
            patch.object(threading, "Thread", StartingThread),
            pytest.raises(SoftTimeLimitExceeded),
            drivers.soft_limit_after(0.08),
        ):
            keeper.register(sessions.TurnExecution(claim, started=monotonic()))
        assert not keeper.executions and len(launched) == 1
        with drivers.registered(keeper, sessions.TurnExecution(claim, started=monotonic())):
            release.set()
            wait_until(lambda: deadline(claim) > claim.turn.deadline_at)
            first = launched[0]
            if first is not keeper.thread:
                first.join(timeout=0.3)
                assert not first.is_alive()
            assert PermissionAuditEvent.objects.filter(reason=models.LEASE_REASON).count() == before + 1
    finally:
        release.set()
        keeper.close()
        for thread in launched:
            if thread.is_alive():
                thread.join(timeout=1)


def test_soft_limit_waiting_for_unregister_does_not_renew_abandoned_work(claim):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=monotonic())
    keeper.register(sink)
    locked = Event()

    def hold_lock():
        with keeper.lock:
            locked.set()
            sleep(0.15)

    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(hold_lock)
        assert locked.wait(1)
        with pytest.raises(SoftTimeLimitExceeded), drivers.soft_limit_after(0.05):
            keeper.unregister(sink)
        held.result(timeout=1)
    assert drivers.lease_round(keeper).claims == 0
    assert deadline(claim) == claim.turn.deadline_at
    with pytest.raises(TurnStopped):
        sink.require_live()


@pytest.mark.parametrize("phase", ["wake", "abandon"])
def test_soft_limit_after_removal_still_wakes_and_abandons(claim, phase):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=monotonic())
    keeper.register(sink)
    keeper.doorbell.clear()
    target, method = (keeper.doorbell, "set") if phase == "wake" else (sink, "abandon")
    with drivers.fail_once(target, method, SoftTimeLimitExceeded, after=False), pytest.raises(SoftTimeLimitExceeded):
        keeper.unregister(sink)
    assert not keeper.executions and keeper.doorbell.is_set()
    with pytest.raises(TurnStopped):
        sink.require_live()


def test_keeper_logs_the_renewal_error(claim, caplog):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=monotonic())
    with drivers.registered(keeper, sink), drivers.failing_renewal(PermissionDenied("lease scope missing")):
        drivers.lease_round(keeper)
    assert "lease scope missing" in caplog.text


def test_keeper_logs_unexpected_thread_death(claim, caplog):
    def crash():
        raise RuntimeError("keeper crashed")

    with drivers.live_keeper() as keeper, patch.object(keeper, "round", crash), patch.object(threading, "excepthook"):
        with drivers.registered(keeper, sessions.TurnExecution(claim, started=monotonic())):
            keeper.thread.join(timeout=1)
            assert not keeper.thread.is_alive()
    assert any(r.name == LOGGER and r.exc_info and str(r.exc_info[1]) == "keeper crashed" for r in caplog.records)


def test_keeper_audits_startup_even_for_short_turns_and_retries_a_failed_entry(claim):
    attempts = []
    before = PermissionAuditEvent.objects.filter(reason=models.LEASE_REASON).count()

    def enter(*, reason):
        attempts.append(monotonic())
        if len(attempts) == 1:
            raise OperationalError("scope unavailable")
        return system_context(reason=reason)

    sink = sessions.TurnExecution(claim, started=monotonic())
    with patch.object(lease_keeper, "system_context", enter), drivers.live_keeper(renew=0.35) as keeper:
        with drivers.registered(keeper, sink):
            wait_until(lambda: len(attempts) == 1, timeout=0.2)
            wait_until(lambda: PermissionAuditEvent.objects.filter(reason=models.LEASE_REASON).count() > before)
            assert len(attempts) == 2 and attempts[1] - attempts[0] >= 0.34
    assert PermissionAuditEvent.objects.filter(reason=models.LEASE_REASON).count() == before + 1


def test_first_round_after_one_interval_and_idle_closes_at_once(claim):
    keeper_connections = []
    renew_claims = AgentTurn.renew_claims
    times = []

    def observe(claims):
        times.append(monotonic())
        keeper_connections.append(transaction.get_connection())
        return renew_claims(claims)

    before = PermissionAuditEvent.objects.filter(reason="agents.turn.lease").count()
    with patch.object(AgentTurn, "renew_claims", observe), drivers.live_keeper(renew=0.25) as keeper:
        for _ in range(2):
            sink = sessions.TurnExecution(claim, started=monotonic())
            began = monotonic()
            with drivers.registered(keeper, sink):
                count = len(times)
                wait_until(lambda: len(times) > count)
                assert times[count] - began >= 0.23
                wait_until(lambda: sink._horizon > began + 59.1)
                assert keeper_connections[-1].connection is not None
            wait_until(lambda: keeper_connections[-1].connection is None, timeout=0.18)
    assert PermissionAuditEvent.objects.filter(reason="agents.turn.lease").count() == before + 1


def test_keeper_reset_after_fork(claim):
    keeper = sessions.keeper
    sink = sessions.TurnExecution(claim, started=monotonic())
    with drivers.registered(keeper, sink):
        lock, bell = keeper.lock, keeper.doorbell
        keeper.enabled = True
        try:
            with lock:
                pid = os.fork()
                if not pid:
                    clean = (
                        keeper.enabled
                        and keeper.lock is not lock
                        and keeper.doorbell is not bell
                        and keeper.thread is None
                        and not keeper.executions
                    )
                    os._exit(0 if clean else 1)
                assert os.waitpid(pid, 0)[1] == 0
            assert list(keeper.executions.values()) == [sink]
        finally:
            keeper.enabled = False


def test_dead_keeper_is_restarted_by_the_next_register(claim):
    sink = sessions.TurnExecution(claim, started=monotonic())
    second = sessions.TurnExecution(replace(claim, turn_id=-1), started=monotonic())
    with drivers.live_keeper() as keeper, drivers.registered(keeper, sink):
        first = keeper.thread
        drivers.kill_keeper(keeper)
        with drivers.registered(keeper, second):
            assert keeper.thread is not first
            wait_until(lambda: deadline(claim) > claim.turn.deadline_at)
            with pytest.raises(TurnStopped, match="lost"):
                second.require_live()


def test_previously_renewing_worker_disappears(claim, clock):
    sink = sessions.TurnExecution(claim, started=0)
    with drivers.live_keeper() as keeper, drivers.registered(keeper, sink):
        clock.update(db=5, local=5)
        keeper.wake()
        wait_until(lambda: deadline(claim) > claim.turn.deadline_at)
        drivers.kill_keeper(keeper)
        clock.update(db=60, local=60)
        sink.require_live()
        assert drivers.sweep()["expired"] == 0
        clock.update(db=65, local=65)
        with pytest.raises(TurnStopped, match="horizon"):
            sink.require_live()
        assert drivers.sweep()["expired"] == 1
    claim.turn.refresh_from_db()
    assert claim.turn.status == TurnStatus.FAILED


def test_failed_batch_and_callback_do_not_block_other_claims(claim):
    keeper = lease_keeper.TurnKeeper()
    sinks = [sessions.TurnExecution(replace(claim, turn_id=pk), started=monotonic()) for pk in range(101)]
    for sink in sinks:
        keeper.register(sink)
    results = {sinks[-1].claim.key: (models.Renewal.STOP_REQUESTED, None)}
    try:
        with (
            patch.object(AgentTurn, "renew_claims", side_effect=[OperationalError(), results]),
            patch.object(sinks[0], "apply_renewal", side_effect=RuntimeError()),
            patch.object(sinks[1], "apply_renewal") as received,
        ):
            record = drivers.lease_round(keeper)
        assert received.call_count == 1 and received.call_args.args == (None, None)
        assert record.failed_batches == 1 and record.lost == 1
        with pytest.raises(TurnStopped, match="stop"):
            sinks[-1].require_live()
    finally:
        for sink in sinks:
            keeper.unregister(sink)


def test_round_measurements_are_aggregated(claim, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger=LOGGER)
    now = monotonic()
    monkeypatch.setattr(lease_keeper, "monotonic", lambda: now)
    keeper = lease_keeper.TurnKeeper()
    sinks = [sessions.TurnExecution(replace(claim, turn_id=pk), started=now) for pk in range(150)]
    for sink in sinks:
        keeper.register(sink)
    sizes = []

    def renew_batch(batch):
        nonlocal now
        sizes.append(len(batch))
        now += 0.6
        return {
            (c.turn_id, c.attempt): (
                (models.Renewal.BUSY, None)
                if c.turn_id % 2
                else (models.Renewal.DELETED, None)
                if c.turn_id == 0
                else (models.Renewal.RENEWED, timedelta(seconds=60))
            )
            for c in batch
        }

    try:
        with patch.object(AgentTurn, "renew_claims", renew_batch):
            drivers.lease_round(keeper)
            now += 60
            drivers.lease_round(keeper)
    finally:
        for sink in sinks:
            keeper.unregister(sink)
    assert sizes == [100, 50, 100, 50]
    rounds = [r for r in caplog.records if hasattr(r, "failed_batches") and not hasattr(r, "rounds")]
    assert len(rounds) == 2
    for record in rounds:
        assert (record.claims, record.renewed, record.busy, record.lost, record.failed_batches) == (150, 74, 75, 1, 0)
        assert record.duration_ms == pytest.approx(1200)
    (summary,) = [r for r in caplog.records if hasattr(r, "rounds")]
    assert summary.rounds == 2 and summary.max_busy_streak == 2 and summary.losses == {"deleted": 2}
    assert summary.max_round_ms == pytest.approx(1200) and summary.mean_round_ms == pytest.approx(1200)


@pytest.mark.parametrize(
    "native,discard",
    [
        (errors.IdleInTransactionSessionTimeout, True),
        (errors.AdminShutdown, True),
        (errors.CrashShutdown, True),
        (errors.CannotConnectNow, True),
        (errors.DatabaseDropped, True),
        (errors.IdleSessionTimeout, True),
        (errors.ConnectionFailure, True),
        (errors.LockNotAvailable, False),
        (errors.QueryCanceled, False),
    ],
)
def test_failed_round_discards_only_terminated_connections(claim, native, discard, caplog):
    sink = sessions.TurnExecution(claim, started=monotonic())
    horizon = sink._horizon
    error = InternalError() if native is errors.IdleInTransactionSessionTimeout else OperationalError()
    error.__cause__ = native()
    assert transactions.is_connection_lost(error) is discard
    caplog.set_level(logging.INFO, logger=LOGGER)
    with drivers.registered(sessions.keeper, sink), drivers.failing_renewal(error):
        drivers.lease_round(sessions.keeper)
        assert (connection.connection is None) is discard
        assert sink._horizon == horizon
        sink.require_live()
    assert sum(getattr(record, "failed_batches", 0) for record in caplog.records) == 1


def test_keeper_recovers_from_savepoint_timeout(session, claim):
    keeper = lease_keeper.TurnKeeper()
    sink = sessions.TurnExecution(claim, started=monotonic())
    timeout = InternalError("terminating connection due to idle-in-transaction timeout")
    original = connection.connection

    def disconnect(execute, sql, params, many, context):
        # The renewal already has a savepoint when the write guard opens its own.
        if sql.startswith("SAVEPOINT") and connection.savepoint_ids:
            connection.connection.close()
            raise timeout from errors.IdleInTransactionSessionTimeout()
        return execute(sql, params, many, context)

    with drivers.registered(keeper, sink), drivers.capture_renewal_failures() as failures:
        with connection.execute_wrapper(disconnect):
            assert drivers.lease_round(keeper).failed_batches == 1
        assert failures == [(timeout, original)]
        assert connection.connection is not original
        sink.require_live()
        session.stop_turns([claim.turn_id])
        assert drivers.lease_round(keeper).lost == 1
        assert connection.connection is not None and connection.connection is not original
        assert sink.finish(wait=0).stopped.reason == "stop"


def test_sweep_stops_on_internal_idle_timeout(session):
    drivers.age_dispatch(session.post("Never repair under an abandoned task lock"))
    error = InternalError()
    error.__cause__ = errors.IdleInTransactionSessionTimeout()

    def fail(execute, sql, params, many, context):
        if "MAX(" in sql and AgentTurn._meta.db_table in sql:
            raise error
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fail):
        assert AgentSession.objects.sweep_turns() == {}
    assert connection.connection is None
    assert drivers.sweep()["sent"] == 1
