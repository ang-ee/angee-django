"""Stop, dispatch and bounded recovery through the real session and task boundaries."""

import asyncio
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, InterfaceError, OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import actor_context, system_context

from angee.agents import models, protocol, sessions, tasks
from angee.agents.models import JournalBatch, JournalResult, SessionStatus, SettleResult, TurnStatus
from angee.agents.testing import drivers
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.base import transactions
from angee.base.exceptions import TransitionNotAllowed
from angee.base.testing.queries import statement_startswith
from angee.graphql import publishing
from angee.jobs.enqueue import celery_app
from angee.jobs.timeouts import task_claim_lease

AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
pytestmark = pytest.mark.django_db(transaction=True)


def _deliveries(sent):
    assert all(name == "agents.run_session" for name, _ in sent)
    return [item["kwargs"]["turn_id"] for _, item in sent]


def _backlog(session, count=5):
    for _ in range(count):
        conversation = AgentSession.objects.start(session.agent, user=session.user, context={})
        conversation.post("No reply")
        turn = drivers.dead_worker(conversation)
        drivers.expire(turn)
        yield turn, conversation.post("Next")


def test_turn_graph_has_stopping_and_no_running_cancel(session):
    session.post("Stop")
    turn = drivers.dead_worker(session)
    with system_context(reason="fixtures.load"), pytest.raises(TransitionNotAllowed):
        turn.mark_canceled()
    assert models.CLAIMED_TURN_STATUSES == (TurnStatus.RUNNING, TurnStatus.STOPPING)


@pytest.mark.parametrize("operation", ["claim", "governed", "revoked", "deadline", "stop", "expire"])
def test_turn_transition_writes_its_companion_fields_once(session, operation):
    """A second version of the turn forces PostgreSQL to recheck the creator FK at commit."""
    admission = None
    if operation in ("governed", "revoked", "deadline"):
        deadline = timezone.now() + timedelta(minutes=-1 if operation == "deadline" else 1)
        admission = models.AdmissionBinding(session.agent, 0, deadline)
    turn = session.post("Retain attribution until the creator is deleted", admission=admission)
    if operation in ("stop", "expire"):
        drivers.claim(session)
    if operation == "expire":
        drivers.expire(turn)

    claimed = None
    with drivers.governor(operation != "revoked"), CaptureQueriesContext(connection) as queries:
        if operation in ("claim", "governed"):
            claimed = drivers.claim(session)
        elif operation in ("revoked", "deadline"):
            assert session.claim_turn() is None
        elif operation == "stop":
            session.cancel_turn(turn)
        else:
            assert drivers.sweep()["expired"] == 1

    # SQLite also reserves its writer with a no-op primary key update.
    writes = sum(
        1
        for query in queries
        if statement_startswith(query["sql"], f'UPDATE "{AgentTurn._meta.db_table}" ')
        and not (connection.vendor == "sqlite" and 'SET "id" =' in query["sql"])
    )
    assert writes == 1
    turn.refresh_from_db()
    if claimed is not None:
        assert claimed.turn.started_at == turn.started_at
        assert claimed.turn.deadline_at == turn.deadline_at
        assert turn.deadline_at - turn.started_at == min(models.TURN_LEASE, task_claim_lease())
        assert turn.admission_deadline is None or turn.started_at < turn.admission_deadline
    elif operation in ("revoked", "deadline"):
        assert (turn.status, turn.admission_refusal, turn.attempt) == (TurnStatus.CANCELED, operation, 0)
        assert turn.started_at is turn.deadline_at is turn.claim_token is None
    assert turn.created_by_id == session.user_id


@pytest.mark.parametrize("status", ["running", "stopping"])
def test_unstamped_claim_is_refused_by_the_database(session, status):
    turn = session.post("Malformed claim")
    with (
        system_context(reason="fixtures.load"),
        pytest.raises(IntegrityError, match="agents_turn_claim_columns"),
        transaction.atomic(),
    ):
        AgentTurn.objects.filter(pk=turn.pk).owner_update(status=status)


def test_stopping_occupies_the_slot_for_every_reader(session):
    turn = session.post("Wait")
    drivers.claim(session)
    session.cancel_turn(turn)
    assert session.turns.active().get().status == TurnStatus.STOPPING
    with pytest.raises(ValidationError, match="open turns"):
        session.select_model(None, actor=session.user)
    pending = session.post("Queued")
    assert session.claim_turn() is None
    assert set(session.turns.open()) == {turn, pending}
    with system_context(reason="fixtures.load"):
        for row in (turn, session, session.agent):
            with pytest.raises(ValidationError):
                row.delete()


def test_stop_moves_running_to_stopping_and_holds_the_slot(session, capture_tasks):
    turn = session.post("Stop")
    drivers.claim(session)
    capture_tasks.clear()
    before = timezone.now()
    session.cancel_turn(turn)
    assert turn.status == TurnStatus.STOPPING
    assert (
        before - timedelta(seconds=1)
        <= turn.deadline_at - models.TURN_STOP_GRACE
        <= timezone.now() + timedelta(seconds=1)
    )
    assert session.status == SessionStatus.RUNNING
    session.post("Still waiting")
    assert session.claim_turn() is None and capture_tasks == []


def test_committed_stop_wins_over_late_success(session, runner):
    turn = session.post("Late")
    claim = drivers.claim(session)
    session.cancel_turn(turn)
    assert (
        session.settle_turn(claim, runner.outcome, journal=JournalBatch(0, ('{"n":1}',))) is SettleResult.ACKNOWLEDGED
    )
    turn.refresh_from_db()
    assert turn.status == TurnStatus.CANCELED and turn.text == "" and turn.output is None
    assert turn.updates == [{"n": 1}] and not session.replay_state
    assert turn.usage == runner.outcome.usage == session.usage


def test_terminal_result_wins_over_late_stop(session, runner):
    turn = session.post("Early")
    assert session.settle_turn(drivers.claim(session), runner.outcome) is SettleResult.SETTLED
    session.cancel_turn(turn)
    assert turn.status == TurnStatus.COMPLETED and turn.text == runner.outcome.text


@pytest.mark.parametrize("stop", [True, False])
def test_content_free_fallback_keeps_the_resolved_usage(session, runner, stop):
    turn = session.post("Keep counters")

    def interrupted(active, running, emit):
        emit.record_usage({"tokens": 4, "invalid": True})
        if stop:
            with actor_context(session.user):
                session.cancel_turn(running)
        raise asyncio.CancelledError

    runner.during_turn = interrupted
    with drivers.fail_once(AgentSession, "_finish_turn", ValueError, after=True):
        sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.usage == session.usage == {"tokens": 4}
    assert turn.status == (TurnStatus.CANCELED if stop else TurnStatus.FAILED)


def test_append_after_acknowledgement_is_lost(session):
    turn = session.post("Stop")
    claim = drivers.claim(session)
    session.cancel_turn(turn)
    assert drivers.append(claim, {"n": 1}) is JournalResult.STOPPED
    session.settle_turn(claim)
    assert drivers.append(claim, {"n": 2}) is JournalResult.LOST
    assert session.settle_turn(claim) is SettleResult.REFUSED


@pytest.mark.parametrize("expired", [True, False])
def test_repeated_stop_and_close_never_extend_the_deadline(session, expired):
    turn = session.post("Stop")
    with drivers.short_lease(20):
        claim = drivers.claim(session)
    turn.refresh_from_db()
    if expired:
        drivers.expire(turn)
    deadline = turn.deadline_at
    session.cancel_turn(turn)
    session.cancel_turn(turn)
    session.close()
    session.close()
    turn.refresh_from_db()
    assert turn.status == TurnStatus.STOPPING and turn.deadline_at == deadline and claim.owns(turn)


def test_close_of_running_turn_requests_stop_then_closes(session, capture_tasks):
    turn = session.post("Close")
    claim = drivers.claim(session)
    capture_tasks.clear()
    pending = session.post("Next")
    session.close()
    turn.refresh_from_db()
    pending.refresh_from_db()
    assert turn.status == TurnStatus.STOPPING and pending.status == TurnStatus.CANCELED
    assert pending.dispatched_at is None
    assert session.settle_turn(claim) is SettleResult.ACKNOWLEDGED
    assert session.status == SessionStatus.CLOSED and not capture_tasks


def test_sweep_fails_a_dead_workers_turn_on_control(session, capture_tasks):
    turn = session.post("Lost")
    claim = drivers.claim(session)
    pending = session.post("Next")
    drivers.expire(turn)
    capture_tasks.clear()
    assert drivers.append(claim, {"late": True}) is JournalResult.LOST
    assert session.settle_turn(claim) is SettleResult.REFUSED
    assert tasks.sweep_turns.run() == {"expired": 1, "sent": 0}
    session.cancel_turn(turn)
    assert turn.status == TurnStatus.FAILED and turn.error == protocol.TURN_LOST_MESSAGE
    assert "restarted" not in turn.error
    assert "Check the conversation" in turn.error and "send your message again if" in turn.error
    assert session.status == SessionStatus.ERROR and session.last_error == turn.error
    assert _deliveries(capture_tasks) == [pending.pk]
    assert capture_tasks[0][1]["retry"] is False
    assert session.settle_turn(claim) is SettleResult.REFUSED


@pytest.mark.parametrize("opening", [False, True])
def test_stalled_channel_layer_bounds_a_progress_flush(session, runner, capture_tasks, monkeypatch, opening):
    publishing.connect_change_publishers()
    monkeypatch.setattr(publishing, "CHANNEL_LAYER_SOCKET_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(sessions, "TURN_BATCH_MAX_BYTES", 1024)
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 3600)
    first = session.post("Report progress")
    pending = session.post("Next")
    capture_tasks.clear()
    elapsed = []

    def stream(active, turn, emit):
        call = drivers.tool_call_updates("read", "a", output="r" * 600)
        if not opening:
            drivers.emit_all(emit, call[:2])
        # Force a pre-flush so two committed batches share a broadcast budget.
        emit(drivers.update_chunk("p" * 800))
        with (
            drivers.stalled_channel_layer() as calls,
            patch.object(publishing, "broadcast_group", wraps=publishing.broadcast_group) as broadcasts,
        ):
            start = time.monotonic()
            if opening:
                emit.open_call("a", title="read", raw_input={})
            else:
                emit(call[-1])
            elapsed.append(time.monotonic() - start)
        assert broadcasts.call_count == 2
        assert len(calls) == 1

    runner.during_turn = stream
    sessions.run_next_turn(session.pk)
    first.refresh_from_db()
    assert 0.9 <= elapsed[0] < 2
    assert first.status == TurnStatus.COMPLETED
    assert _deliveries(capture_tasks) == [pending.pk]
    assert "retry" not in capture_tasks[0][1]


def test_stalled_channel_layer_does_not_hold_the_expiry_phase(session, caplog):
    publishing.connect_change_publishers()
    turns = list(_backlog(session))
    start = time.monotonic()
    with drivers.stalled_channel_layer() as calls:
        assert drivers.sweep()["expired"] == len(turns)
    assert time.monotonic() - start < models.TURN_SWEEP_PHASE_SECONDS + 1
    assert len(calls) == 1
    assert len([r for r in caplog.records if r.name == publishing.__name__ and r.levelname == "WARNING"]) == 1
    for turn, _ in turns:
        turn.refresh_from_db()
        assert turn.status == TurnStatus.FAILED and turn.acp_projection(session.user)[2]


def test_stalled_database_is_cut_at_the_phase_deadline(session, capture_tasks, monkeypatch, caplog):
    turn, _ = next(_backlog(session))
    capture_tasks.clear()
    monkeypatch.setattr(models, "TURN_SWEEP_PHASE_SECONDS", 1.3)
    caplog.set_level("INFO", logger="angee.agents.sweep")
    with drivers.slow_statements(0.5):
        assert drivers.sweep() == {"expired": 0, "sent": 0}
    phases = [r for r in caplog.records if getattr(r, "phase", None) in ("expired", "sent")]
    assert [r.phase for r in phases] == ["expired", "sent"]
    # At most one in-flight response beyond each budget, plus scheduling slack.
    for phase in phases:
        assert phase.deadline_hit and phase.duration < models.TURN_SWEEP_PHASE_SECONDS + 0.5 + 0.2
    turn.refresh_from_db()
    assert turn.status == TurnStatus.RUNNING and capture_tasks == []


def test_phase_deadline_after_the_first_write_rolls_back_the_candidate(session, capture_tasks, monkeypatch):
    turn, queued = next(_backlog(session))
    capture_tasks.clear()
    written = False

    def interrupt(execute, sql, params, many, context):
        nonlocal written
        result = execute(sql, params, many, context)
        if sql.startswith("UPDATE") and AgentTurn._meta.db_table in sql:
            written = True
            monkeypatch.setattr(transactions, "monotonic", lambda: float("inf"))
        return result

    with connection.execute_wrapper(interrupt):
        assert drivers.sweep()["expired"] == 0
    turn.refresh_from_db()
    queued.refresh_from_db()
    assert written and turn.status == TurnStatus.RUNNING and turn.error == ""
    assert queued.dispatched_at is None and not capture_tasks


def test_expiry_cancels_a_stopping_turn_after_the_grace(session, capture_tasks):
    turn = session.post("Lost")
    claim = drivers.claim(session)
    next_turn = session.post("Queued")
    session.cancel_turn(turn)
    drivers.expire(turn)
    capture_tasks.clear()
    assert session.settle_turn(claim, usage={"tokens": 7}) is SettleResult.REFUSED
    assert drivers.sweep()["expired"] == 1
    assert drivers.sweep()["expired"] == 0
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.CANCELED and turn.usage == session.usage == {}
    assert session.status == SessionStatus.IDLE and _deliveries(capture_tasks) == [next_turn.pk]


def test_sweep_leaves_live_claims_and_parked_rows_alone(session):
    turn = session.post("Live")
    drivers.claim(session)
    assert drivers.sweep() == {"expired": 0, "sent": 0}
    drivers.make_parked(turn)
    drivers.expire(turn)
    assert drivers.sweep() == {"expired": 0, "sent": 0}
    turn.refresh_from_db()
    assert turn.status == TurnStatus.AWAITING_APPROVAL


def test_failed_expiry_selection_still_runs_repair(session, capture_tasks):
    pending = session.post("Retry")
    drivers.age_dispatch(pending)
    capture_tasks.clear()
    with drivers.fail_once(AgentSession.objects, "_page", OperationalError, after=False):
        assert drivers.sweep()["sent"] == 1
    assert _deliveries(capture_tasks) == [pending.pk]
    assert models._CYCLES["expired"] == (0, None)


def test_lost_connection_ends_the_run(session):
    drivers.age_dispatch(session.post("Wait for the next lock"))
    with drivers.fail_once(AgentSession.objects, "_page", InterfaceError, after=False):
        assert drivers.sweep() == {}
    assert drivers.sweep()["sent"] == 1


def test_repair_progress_is_saved_when_a_page_fails(session, monkeypatch):
    pending = session.post("First")
    drivers.age_dispatch(pending)

    # Fail a real selection only after the reservation and delivery have committed.
    delivered = False

    def publish(*args, **kwargs):
        nonlocal delivered
        delivered = True

    def fail_page(execute, sql, params, many, context):
        if delivered and sql.startswith("SELECT") and AgentTurn._meta.db_table in sql:
            raise OperationalError("Second page unavailable")
        return execute(sql, params, many, context)

    monkeypatch.setattr(celery_app, "send_task", publish)
    with connection.execute_wrapper(fail_page):
        assert "sent" not in drivers.sweep()
    assert models._CYCLES["sent"] == (pending.pk, pending.pk)


def test_cycle_visits_a_skipped_row_under_continuous_arrivals(session, monkeypatch):
    first, _ = next(_backlog(session))
    second, _ = next(_backlog(session))
    monkeypatch.setattr(models, "TURN_SWEEP_PAGE", 1)
    # Force the phase clock past the deadline after visiting exactly one row per tick.
    clock = time.monotonic()
    visited = []
    expire = AgentSession.expire_turn

    def visit(locked, pk):
        nonlocal clock
        visited.append(pk)
        clock += models.TURN_SWEEP_PHASE_SECONDS + 1
        if len(visited) == 1:
            return False
        return expire(locked, pk)

    monkeypatch.setattr(models, "monotonic", lambda: clock)
    monkeypatch.setattr(AgentSession, "expire_turn", visit)
    assert drivers.sweep()["expired"] == 0
    assert models._CYCLES["expired"] == (first.pk, second.pk)
    next(_backlog(session))
    assert AgentSession.objects.sweep_turns()["expired"] == 1
    assert models._CYCLES["expired"] == (second.pk, second.pk)
    next(_backlog(session))
    assert AgentSession.objects.sweep_turns()["expired"] == 0
    assert models._CYCLES["expired"] == (0, None)
    next(_backlog(session))
    assert AgentSession.objects.sweep_turns()["expired"] == 1
    assert visited == [first.pk, second.pk, first.pk]
    first.refresh_from_db()
    assert first.status == TurnStatus.FAILED


def test_cycle_restarts_after_a_process_restart(session):
    pending = session.post("Before restart")
    drivers.age_dispatch(pending)
    models._CYCLES["sent"] = (pending.pk, pending.pk + 1)
    assert drivers.sweep()["sent"] == 1
    assert models._CYCLES["sent"] == (0, None)


def test_repair_bound_allows_one_overrunning_publish(session, capture_tasks):
    heads = []
    for _ in range(3):
        conversation = AgentSession.objects.start(session.agent, user=session.user, context={})
        head = conversation.post("Lost")
        drivers.age_dispatch(head)
        heads.append(head)
    capture_tasks.clear()
    start = time.monotonic()
    with drivers.stalled_producer(3) as send:
        assert drivers.sweep()["sent"] == 1
    assert send.call_count == 1 and send.call_args.kwargs["retry"] is False
    assert time.monotonic() - start < models.TURN_SWEEP_PHASE_SECONDS + 3
    for head in heads[1:]:
        previous = head.dispatched_at
        head.refresh_from_db()
        assert head.dispatched_at == previous
    assert drivers.sweep()["sent"] == 2
    assert _deliveries(capture_tasks) == [head.pk for head in heads[1:]]


def test_head_gets_one_initial_reservation(session, capture_tasks):
    first, second, third = (session.post(text) for text in ("One", "Two", "Three"))
    assert _deliveries(capture_tasks) == [first.pk]
    assert capture_tasks[0][1]["expires"] is None
    assert list(session.turns.filter(dispatched_at=None)) == [second, third]


def test_delayed_copy_cannot_claim_a_later_head(session, capture_tasks):
    first = session.post("Canceled")
    next_turn = session.post("Current")
    session.cancel_turn(first)
    assert session.claim_turn(expected_turn_id=first.pk) is None
    assert _deliveries(capture_tasks) == [first.pk, next_turn.pk]
    assert drivers.claim(session).turn_id == next_turn.pk


def test_duplicate_deliveries_converge(session, runner):
    first = session.post("Once")
    session.post("Later")
    for _ in range(2):
        tasks.run_session.run(session.pk, first.pk)
    assert runner.prompts == ["Once"]


def test_legacy_session_only_message_claims_the_head(session, runner):
    session.post("Legacy")
    tasks.run_session.run(session.pk)
    assert runner.prompts == ["Legacy"]


@pytest.mark.parametrize("blocker", ["active", "parked", "closed"])
def test_repair_skips_active_parked_and_closed_sessions(session, blocker, capture_tasks):
    turn = session.post("Head")
    if blocker in ("active", "parked"):
        drivers.claim(session)
        if blocker == "parked":
            drivers.make_parked(turn)
    session.post("No send")
    if blocker == "closed":
        with system_context(reason="fixtures.load"):
            AgentSession.objects.filter(pk=session.pk).owner_update(status=SessionStatus.CLOSED)
    drivers.age_dispatch(turn)
    capture_tasks.clear()
    assert drivers.sweep()["sent"] == 0 and not capture_tasks


def test_stop_turns_dispatches_only_the_final_head(session, capture_tasks):
    first, second, third = (session.post(text) for text in ("A", "B", "C"))
    capture_tasks.clear()
    session.stop_turns([first.pk, second.pk])
    assert _deliveries(capture_tasks) == [third.pk]
    second.refresh_from_db()
    assert second.dispatched_at is None


def test_close_never_reserves_or_sends(session, capture_tasks):
    first = session.post("Parked")
    pending = session.post("Queued")
    drivers.make_parked(first)
    capture_tasks.clear()
    session.close()
    pending.refresh_from_db()
    assert pending.dispatched_at is None and not capture_tasks


@pytest.mark.parametrize("expired", [False, True])
def test_stopping_turn_blocks_deletion_until_it_ends(session, expired):
    turn = session.post("Keep until settled")
    claim = drivers.claim(session)
    session.cancel_turn(turn)
    with pytest.raises(ValidationError, match="stopping"):
        session.turns.filter(pk=turn.pk).delete()
    if expired:
        drivers.expire(turn)
        drivers.sweep()
    else:
        session.settle_turn(claim)
    turn.delete()
    assert not session.turns.exists()
