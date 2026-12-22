"""Real turn writes, commit boundaries and delivery under execution faults."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, copy_context
from threading import Event
from time import monotonic
from uuid import uuid4

import msgpack
import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import DataError, InterfaceError, OperationalError, connection, transaction
from django.db.migrations.state import ProjectState
from rebac import actor_context, system_context

from angee.agents import models, protocol, runners, sessions
from angee.agents.models import SessionStatus, TurnStatus
from angee.agents.runners import TurnOutcome
from angee.agents.testing import drivers
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.agents.testing.drivers import update_chunk
from angee.base import serialization
from angee.base.models.rules import lock_binding_targets
from angee.base.serialization import canonical_json
from angee.graphql import publishing
from angee.graphql.events import ChangePayload

AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
Agent = apps.get_model("agents", "Agent")
JOURNAL = "angee.agents.journal"


def batch(*items, start=0):
    return models.JournalBatch(start, tuple(map(canonical_json, items)))


@pytest.fixture
def queued(session, capture_tasks, caplog):
    first = session.post("First")
    second = session.post("Next")
    capture_tasks.clear()
    caplog.set_level(logging.INFO, logger=JOURNAL)
    return first, second


def check_once(session, queued, runner, capture_tasks, caplog, *, result, sends=1):
    first, second = queued
    first.refresh_from_db()
    second.refresh_from_db()
    session.refresh_from_db()
    assert first.status == TurnStatus.COMPLETED
    assert first.text == runner.outcome.text
    assert first.updates == [update_chunk("Reply")]
    assert first.usage == session.usage == runner.outcome.usage
    assert session.replay_state == runner.outcome.replay_state
    assert session.status == SessionStatus.IDLE
    assert runner.prompts == ["First"]
    assert second.status == TurnStatus.PENDING
    assert [(name, payload["kwargs"]) for name, payload in capture_tasks] == [
        ("agents.run_session", {"session_id": session.pk, "turn_id": second.pk}),
    ] * sends
    settlements = [record for record in caplog.records if record.name == JOURNAL and hasattr(record, "content")]
    assert settlements[-1].result == result


@pytest.mark.django_db(transaction=True)
def test_settlement_rollback_is_retried_and_applied_once(session, queued, runner, capture_tasks, caplog):
    with drivers.fail_once(AgentSession, "_finish_turn", OperationalError, after=True):
        sessions.run_next_turn(session.pk)
    check_once(session, queued, runner, capture_tasks, caplog, result="settled")


@pytest.mark.django_db(transaction=True)
def test_failure_after_commit_is_not_applied_twice(session, queued, runner, capture_tasks, caplog):
    with drivers.fail_once(sessions, "_settle_once", OperationalError, after=True):
        sessions.run_next_turn(session.pk)
    check_once(session, queued, runner, capture_tasks, caplog, result="refused")


@pytest.mark.django_db(transaction=True)
def test_ambiguous_commit_is_repaired_by_the_sweep(session, queued, runner, capture_tasks, caplog):
    with (
        drivers.drop_commit_callbacks() as callbacks,
        drivers.fail_once(sessions, "_settle_once", OperationalError, after=True),
    ):
        sessions.run_next_turn(session.pk)
    assert callbacks.called
    check_once(session, queued, runner, capture_tasks, caplog, result="refused", sends=0)
    _, second = queued
    drivers.age_dispatch(second)
    assert drivers.sweep()["sent"] == 1
    assert len(capture_tasks) == 1
    sessions.run_next_turn(**capture_tasks[0][1]["kwargs"])
    second.refresh_from_db()
    assert second.status == TurnStatus.COMPLETED and runner.prompts == ["First", "Next"]


@pytest.mark.django_db(transaction=True)
def test_successful_answer_survives_failed_settlement_attempts(session, queued, runner, capture_tasks, caplog):
    with (
        drivers.fail_once(AgentSession, "settle_turn", OperationalError, after=False),
        drivers.fail_once(AgentSession, "settle_turn", OperationalError, after=False),
    ):
        sessions.run_next_turn(session.pk)
    check_once(session, queued, runner, capture_tasks, caplog, result="settled")


@pytest.mark.django_db(transaction=True)
def test_settlement_attempts_once_after_the_local_budget(session):
    session.post("Out of time")
    claim = drivers.claim(session)
    with drivers.fail_once(AgentSession, "settle_turn", OperationalError, after=False):
        sessions._settle(
            session,
            claim,
            outcome=TurnOutcome(kind="completed"),
            stopped=None,
            journal=None,
            usage={},
            until=monotonic() - 1,
        )
    claim.turn.refresh_from_db()
    assert claim.turn.status == TurnStatus.RUNNING


def check_unsaved(session, queued, runner, capture_tasks, *, usage):
    first, second = queued
    first.refresh_from_db()
    second.refresh_from_db()
    session.refresh_from_db()
    assert first.status == TurnStatus.FAILED
    assert first.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE
    assert first.text == "" and first.updates == [] and first.output is None
    assert session.replay_state == [] and session.status == SessionStatus.ERROR
    assert session.usage == first.usage == usage
    assert second.status == TurnStatus.PENDING
    assert [name for name, _ in capture_tasks] == ["agents.run_session"]
    assert runner.prompts == ["First"]


@pytest.mark.django_db(transaction=True)
def test_permanent_error_in_settlement_falls_back_to_content_free_failure(session, queued, runner, capture_tasks):
    with drivers.fail_once(AgentSession, "_finish_turn", DataError, after=False):
        sessions.run_next_turn(session.pk)
    check_unsaved(session, queued, runner, capture_tasks, usage=runner.outcome.usage)


@pytest.mark.django_db(transaction=True)
def test_denied_append_outranks_shutdown_even_on_settlement_recovery(session, queued, runner, monkeypatch):
    def deny(claim, pending, *, opening=None):
        sessions.keeper.drain()
        return models.JournalResult.DENIED

    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    monkeypatch.setattr(AgentTurn, "append_journal", deny)
    with drivers.live_keeper(renew=5), drivers.fail_once(AgentSession, "_finish_turn", DataError, after=False):
        sessions.run_next_turn(session.pk)
    first, _ = queued
    first.refresh_from_db()
    assert first.error == protocol.TURN_ACCESS_LOST_MESSAGE


@pytest.mark.django_db(transaction=True)
def test_invalid_usage_releases_the_slot_and_keeps_valid_counters(session, queued, runner, capture_tasks):
    runner.outcome = TurnOutcome(
        kind="completed",
        text="Reply",
        usage={"requests": 2, "tokens": "3", "details": {}, "flag": True, "bad\x00key": 4, 1: 5},
    )
    sessions.run_next_turn(session.pk)
    check_unsaved(session, queued, runner, capture_tasks, usage={"requests": 2})


@pytest.mark.django_db(transaction=True)
def test_swallowed_flush_rejection_still_fails_the_turn(session, queued, runner, capture_tasks, monkeypatch):
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    caught = []

    def swallow_rejection(active, running, emit):
        with drivers.fail_once(AgentTurn, "save", DataError, after=True):
            try:
                emit(update_chunk("Refused"))
            except runners.TurnStopped as error:
                caught.append(error.reason)

    runner.during_turn = swallow_rejection
    sessions.run_next_turn(session.pk)
    assert caught == ["unsaved"]
    check_unsaved(session, queued, runner, capture_tasks, usage=runner.outcome.usage)


@pytest.mark.django_db(transaction=True)
def test_unstorable_emission_stops_the_turn(session, runner):
    turn = session.post("Invalid update")
    stopped = []

    def emit_bad_update(active, running, emit):
        try:
            emit({"bad": "event"})
        except runners.TurnStopped as error:
            stopped.append(error.reason)
            raise

    runner.during_turn = emit_bad_update
    with drivers.fail_once(sessions, "storable_json", RecursionError, after=False):
        sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert stopped == ["unsaved"]
    assert turn.status == TurnStatus.FAILED and turn.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE
    assert turn.updates == []


@pytest.mark.django_db(transaction=True)
def test_unstorable_emission_preserves_pending_tool_call(session, runner):
    turn = session.post("Keep the completed call")
    updates = drivers.tool_call_updates("lookup", "one", output="Done")

    def emit_then_fail(active, running, emit):
        drivers.emit_all(emit, updates[:2])
        with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=False):
            emit(updates[-1])
        with drivers.fail_once(sessions, "storable_json", RecursionError, after=False):
            emit({"bad": "event"})

    runner.during_turn = emit_then_fail
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == TurnStatus.FAILED and turn.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE
    assert turn.updates == updates


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("final_batch", [False, True], ids=["flush", "final_batch"])
def test_deep_tool_output_preserves_the_answer(session, runner, final_batch):
    turn = session.post("Nested tool response")
    output = "leaf"
    for _ in range(200):
        output = [output]
    updates = drivers.tool_call_updates("lookup", "deep", output=output)

    def emit_tool_call(active, running, emit):
        drivers.emit_all(emit, updates[:2])
        if final_batch:
            with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=False):
                emit(updates[-1])
        else:
            emit(updates[-1])

    runner.during_turn = emit_tool_call
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == TurnStatus.COMPLETED
    assert turn.text == runner.outcome.text and turn.updates == updates


@pytest.mark.django_db(transaction=True)
def test_nul_in_progress_is_stored_without_it(session, runner, monkeypatch):
    turn = session.post("NUL in progress")
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    runner.during_turn = lambda active, running, emit: emit({"k\x00ey": ["a\x00b", {1: float("inf")}]})
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == TurnStatus.COMPLETED
    assert turn.updates == [{"key": ["ab", {"1": None}]}]


@pytest.mark.django_db(transaction=True)
def test_nul_in_final_answer_settles_without_stranding(session, runner):
    turn = session.post("NUL in terminal content")
    runner.outcome = TurnOutcome(kind="completed", text="a\x00b", output={"k\x00": "v\x00"}, replay_state=["c\x00d"])
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.COMPLETED and session.status == SessionStatus.IDLE
    assert (turn.text, turn.output, session.replay_state) == ("ab", {"k": "v"}, ["cd"])


@pytest.mark.django_db(transaction=True)
def test_lone_surrogate_is_stored_as_replacement(session, runner):
    turn = session.post("Invalid UTF-8")
    runner.during_turn = lambda active, running, emit: emit({"\ud800": "\ud800"})
    runner.outcome = TurnOutcome(kind="completed", text="\ud800")
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.updates == [{"?": "?"}]
    assert turn.text == "?" and turn.status == TurnStatus.COMPLETED


def test_database_nul_behavior_before_normalization(session):
    turn = session.post("Raw JSON storage")
    raw = [{"value": "a\x00b"}]
    with system_context(reason="fixtures.load"):
        if connection.vendor == "postgresql":
            with pytest.raises(DataError), transaction.atomic():
                AgentTurn.objects.filter(pk=turn.pk).owner_update(updates=raw)
        else:
            AgentTurn.objects.filter(pk=turn.pk).owner_update(updates=raw)
            turn.refresh_from_db()
            assert turn.updates == raw


@pytest.mark.parametrize("attempt, token", [(0, None), (0, uuid4()), (1, None), (1, "invalid")])
def test_claim_refuses_legacy_identity(session, attempt, token):
    turn = session.post("Legacy")
    with pytest.raises(ValueError, match="positive attempt"):
        models.TurnClaim(turn.pk, session.pk, attempt, token, session.agent.principal_subject(), 0, turn)


def test_attempt_db_default_admits_old_inserts(session):
    """Run historical INSERT against the upgraded table, with no Python defaults for new fields."""
    state = ProjectState.from_apps(apps)
    for name in ("attempt", "claim_token"):
        state.remove_field("agents", "agentturn", name)
    old = state.apps.get_model("agents", "AgentTurn")
    turn = old._base_manager.create(session_id=session.pk, index=1, prompt="Old producer")
    current = AgentTurn.objects.get(pk=turn.pk)
    assert (current.attempt, current.claim_token) == (0, None)
    claim = drivers.claim(session)
    session.cancel_turn(current)
    assert drivers.append(claim, {"n": 1}) is models.JournalResult.STOPPED
    current.refresh_from_db()
    assert claim.owns(current)


@pytest.mark.parametrize("field", ["attempt", "claim_token"])
def test_superseded_claim_cannot_append_or_settle(session, field):
    turn = session.post("New holder")
    claim = drivers.claim(session)
    with system_context(reason="fixtures.load"):
        AgentTurn.objects.filter(pk=turn.pk).owner_update(**{field: 2 if field == "attempt" else uuid4()})
    with lock_binding_targets([claim.turn]) as rows:
        assert rows[0] is not claim.turn and not claim.owns(rows[0])
    with actor_context(claim.principal):
        assert AgentTurn.append_journal(claim, batch({"n": 1})) is models.JournalResult.LOST
    assert session.settle_turn(claim, TurnOutcome(kind="completed", text="stale")) is models.SettleResult.REFUSED
    turn.refresh_from_db()
    assert turn.status == TurnStatus.RUNNING and turn.updates == [] and turn.text == ""


def test_append_without_an_actor_is_refused(session):
    session.post("Missing actor")
    claim = drivers.claim(session)
    with pytest.raises(PermissionDenied, match="executor"):
        Context().run(AgentTurn.append_journal, claim, batch({"n": 1}))


@pytest.mark.parametrize("close", [False, True])
def test_turn_graph_has_no_parking_transition(session, close):
    assert not hasattr(AgentTurn, "mark_awaiting_approval")
    turn = session.post("Already parked")
    drivers.make_parked(drivers.claim(session).turn)
    if close:
        session.close()
    else:
        session.cancel_turn(turn)
    turn.refresh_from_db()
    assert turn.status == TurnStatus.CANCELED


@pytest.fixture
def transport(monkeypatch):
    """Capture real, composed readable-field projections at the channel layer boundary."""
    publishing.connect_change_publishers()
    changes = []

    def send(group, message, *, deadline=None):
        if message["model"] == AgentTurn._meta.label:
            changes.append(ChangePayload.from_mapping(message))

    monkeypatch.setattr(publishing, "broadcast_group", send)
    return changes


@pytest.mark.django_db(transaction=True)
def test_claim_stamps_started_and_deadline_in_database_time(session, transport):
    turn = session.post("Claim")
    claim = drivers.claim(session)
    turn.refresh_from_db()
    assert turn.attempt == claim.attempt == 1 and turn.claim_token == claim.token
    assert turn.deadline_at - turn.started_at == min(models.TURN_LEASE, models.task_claim_lease())
    assert str(claim.token) not in repr(claim)
    change = transport[-1]
    assert set(change.changed_values) == {"status", "error", "started_at", "updated_at"}
    assert str(claim.token) not in repr(change.as_message())


@pytest.mark.django_db(transaction=True)
def test_terminal_notification_is_status_only_and_transportable(session, runner, transport):
    turn = session.post("Large integer")
    runner.outcome = TurnOutcome(kind="completed", text="OK", output={"n": 2**64})
    runner.during_turn = lambda active, running, emit: emit({"rawOutput": 2**64})
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.updates == [{"rawOutput": 2**64}] and turn.output == runner.outcome.output
    terminal = transport[-1]
    assert set(terminal.changed_values) == {"status", "updated_at"}
    assert terminal.changed_values["status"] == TurnStatus.COMPLETED
    msgpack.packb(terminal.as_message())
    assert "updates" not in transport[-2].changed_values
    msgpack.packb(transport[-2].as_message())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("after", [False, True], ids=["rollback", "lost_ack"])
def test_retried_flush_after_lost_acknowledgement_appends_once(session, runner, monkeypatch, after):
    turn = session.post("Retry journal")
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    statuses = []

    def stream(active, running, emit):
        emit({"n": 1})
        running.refresh_from_db()
        statuses.append((running.status, running.updates))
        emit({"n": 2})

    runner.during_turn = stream
    with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=after):
        sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert statuses == [(TurnStatus.RUNNING, [{"n": 1}] if after else [])]
    assert turn.status == TurnStatus.COMPLETED and turn.updates == [{"n": 1}, {"n": 2}]


def test_dedup_matches_jsonb_respelled_numbers(session):
    turn = session.post("Database normalization")
    claim = drivers.claim(session)
    item = {"n": 1e16, "z": -0.0, "b": [False, 0]}
    with actor_context(claim.principal):
        assert AgentTurn.append_journal(claim, batch(item)) is models.JournalResult.RUNNING
        turn.refresh_from_db()
        if connection.vendor == "postgresql":
            assert type(turn.updates[0]["n"]) is int
        assert AgentTurn.append_journal(claim, batch(item)) is models.JournalResult.RUNNING
        respelled = dict(item, n=10**16, z=0.0)
        assert AgentTurn.append_journal(claim, batch(respelled)) is models.JournalResult.RUNNING
        assert AgentTurn.append_journal(claim, batch(dict(item, b=[0, 0]))) is models.JournalResult.CONFLICT
    turn.refresh_from_db()
    assert len(turn.updates) == 1 and turn.updates[0]["b"][0] is False


def test_journal_rejects_gaps_short_overlaps_and_offsets_before_the_claim(session):
    turn = session.post("Prior journal")
    with system_context(reason="fixtures.load"):
        AgentTurn.objects.filter(pk=turn.pk).owner_update(updates=[{"old": 1}])
    claim = drivers.claim(session)
    assert claim.journal_start == 1
    assert drivers.append(claim, {"a": 1}, {"b": 2}) is models.JournalResult.RUNNING
    with actor_context(claim.principal):
        for invalid in (batch(start=4), batch({"a": 1}, start=1), batch({"old": 1}, {"a": 1}, {"b": 2})):
            assert AgentTurn.append_journal(claim, invalid) is models.JournalResult.CONFLICT


def test_conflicting_overlap_is_refused_and_discarded(session, monkeypatch):
    turn = session.post("Conflict")
    claim = drivers.claim(session)
    assert drivers.append(claim, {"n": 1}) is models.JournalResult.RUNNING
    execution = sessions.TurnExecution(claim, started=monotonic())
    with actor_context(claim.principal):
        execution({"n": 2})
        monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
        with pytest.raises(runners.TurnStopped, match="conflict") as stopped:
            execution({"n": 3})
        with pytest.raises(runners.TurnStopped, match="conflict") as latched:
            execution({"n": 4})
        assert latched.value is stopped.value
    assert execution.finish(wait=0).journal is None
    assert session.settle_turn(claim, stopped=stopped.value) is models.SettleResult.SETTLED
    turn.refresh_from_db()
    assert turn.status == TurnStatus.FAILED and turn.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE
    assert turn.updates == [{"n": 1}]


def shutdown_cause(claim):
    execution = sessions.TurnExecution(claim, started=monotonic())
    execution.interrupt("shutdown")
    stopped = execution.finish().stopped
    assert stopped.reason == "shutdown"
    return stopped


@pytest.mark.django_db(transaction=True)
def test_shutdown_during_unconfirmed_opening(session, queued, runner, monkeypatch):
    def unconfirmed(claim, pending, *, opening=None):
        sessions.keeper.drain()
        raise models.OpeningCommitUnconfirmed

    def open_tool(active, running, emit):
        emit.open_call("call", title="test", raw_input={})

    monkeypatch.setattr(AgentTurn, "append_journal", unconfirmed)
    runner.during_turn = open_tool
    with drivers.live_keeper(renew=5):
        sessions.run_next_turn(session.pk)
    first, _ = queued
    first.refresh_from_db()
    assert first.status == TurnStatus.FAILED and first.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE


@pytest.mark.parametrize("shutdown_first", [True, False])
@pytest.mark.parametrize(
    "rejection", [models.JournalResult.CONFLICT, models.JournalResult.UNSAVED, models.JournalResult.DENIED]
)
@pytest.mark.django_db(transaction=True)
def test_shutdown_and_rejected_append(session, queued, runner, monkeypatch, shutdown_first, rejection):
    first, _ = queued
    executions = []

    def reject(claim, pending, *, opening=None):
        if shutdown_first:
            sessions.keeper.drain()
        return rejection

    def write(active, running, emit):
        executions.append(emit)
        try:
            emit(update_chunk("In flight"))
        finally:
            if not shutdown_first:
                sessions.keeper.drain()

    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    monkeypatch.setattr(AgentTurn, "append_journal", reject)
    runner.during_turn = write
    with drivers.live_keeper(renew=5):
        sessions.run_next_turn(session.pk)
    first.refresh_from_db()
    assert first.status == TurnStatus.FAILED
    assert first.error == (
        protocol.TURN_ACCESS_LOST_MESSAGE
        if rejection is models.JournalResult.DENIED
        else protocol.TURN_PROGRESS_UNSAVED_MESSAGE
    )
    assert first.usage == runner.outcome.usage and not first.updates
    finish = executions[0].finish()
    assert finish.stopped.reason == ("shutdown" if shutdown_first else rejection.value)
    assert finish.rejection is rejection


@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.django_db(transaction=True)
def test_final_batch_conflict_fails_and_keeps_usage(session, queued, capture_tasks, runner, shutdown):
    first, _ = queued
    claim = drivers.claim(session)
    assert drivers.append(claim, {"n": 1}) is models.JournalResult.RUNNING
    stopped = shutdown_cause(claim) if shutdown else None
    result = session.settle_turn(claim, runner.outcome, stopped=stopped, journal=batch({"n": 2}, {"n": 3}))
    assert result is models.SettleResult.SETTLED
    first.refresh_from_db()
    assert first.status == TurnStatus.FAILED and first.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE
    assert first.updates == [{"n": 1}] and not first.text and not session.replay_state
    assert first.usage == session.usage == runner.outcome.usage
    assert session.status == SessionStatus.ERROR
    assert [name for name, _ in capture_tasks] == ["agents.run_session"]


@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_principal_change_denies_and_releases(session, runner, missing, shutdown):
    turn = session.post("Grant changed")
    claim = drivers.claim(session)
    with system_context(reason="fixtures.load"):
        Agent.objects.filter(pk=session.agent_id).update(user=None if missing else session.user)
    with actor_context(claim.principal):
        assert AgentTurn.append_journal(claim, batch({"n": 1})) is models.JournalResult.DENIED
    stopped = shutdown_cause(claim) if shutdown else None
    result = session.settle_turn(claim, runner.outcome, stopped=stopped, journal=batch({"n": 2}))
    assert result is models.SettleResult.SETTLED
    turn.refresh_from_db()
    assert turn.status == TurnStatus.FAILED and turn.error == protocol.TURN_ACCESS_LOST_MESSAGE
    assert turn.updates == [] and turn.text == "" and not session.replay_state
    assert session.status == SessionStatus.ERROR and not session.turns.active().exists()


def test_settlement_writer_is_never_rebound(session, runner):
    turn = session.post("Probe a copy")
    claim = drivers.claim(session)
    with system_context(reason="agents.session.settle"):
        writer = AgentTurn.objects.get(pk=turn.pk)
        assert models._executor_may_write(writer, claim)
        assert writer.effective_actor()[1]
    assert session.settle_turn(claim, runner.outcome, journal=batch({"n": 1})) is models.SettleResult.SETTLED
    turn.refresh_from_db()
    assert turn.status == TurnStatus.COMPLETED and turn.updates == [{"n": 1}]


@pytest.mark.django_db(transaction=True)
def test_mutating_an_emitted_dict_changes_nothing(session, runner):
    turn = session.post("Snapshot")

    def mutate(active, running, emit):
        event = update_chunk("Initial")
        emit(event)
        event["content"]["text"] = "Edited"

    runner.during_turn = mutate
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.updates == [update_chunk("Initial")]


@pytest.fixture
def during_flush(session, monkeypatch):
    session.post("Concurrent emits")
    claim = drivers.claim(session)
    execution = sessions.TurnExecution(claim, started=monotonic())
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    with actor_context(claim.principal):
        yield execution


def test_one_flush_owner_and_exact_prefix_acknowledgement(during_flush, monkeypatch):
    execution = during_flush
    append = AgentTurn.append_journal
    calls = []

    def persist(claim, pending, *, opening=None):
        calls.append(pending)
        assert len(calls) == 1
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(execution, {"n": 2}).result(timeout=5)
        return append(claim, pending, opening=opening)

    monkeypatch.setattr(AgentTurn, "append_journal", persist)
    execution({"n": 1})
    assert calls == [batch({"n": 1})]
    final = execution.finish(wait=0).journal
    assert final == batch({"n": 2}, start=1)
    claim = execution.claim
    result = claim.turn.session.settle_turn(claim, TurnOutcome(kind="completed"), journal=final)
    assert result is models.SettleResult.SETTLED
    claim.turn.refresh_from_db()
    assert claim.turn.updates == [{"n": 1}, {"n": 2}]
    with pytest.raises(RuntimeError, match="closed"):
        execution({"n": 3})


def test_final_batch_refuses_to_race_a_flush(during_flush, monkeypatch):
    execution = during_flush
    append = AgentTurn.append_journal

    def persist(claim, pending, *, opening=None):
        with pytest.raises(RuntimeError, match="race"):
            execution.finish(wait=0)
        finish = execution.finish(wait=0)
        assert finish.stopped.reason == "unsaved" and finish.journal is None
        return append(claim, pending, opening=opening)

    monkeypatch.setattr(AgentTurn, "append_journal", persist)
    with pytest.raises(runners.TurnStopped, match="lost"):
        execution({"n": 1})


@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.django_db(transaction=True)
def test_runner_returning_during_flush_releases_the_slot(session, queued, runner, capture_tasks, monkeypatch, shutdown):
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    append = AgentTurn.append_journal
    entered, release = Event(), Event()
    emissions = []

    def delayed_append(claim, pending, *, opening=None):
        entered.set()
        assert release.wait(timeout=10)
        try:
            return append(claim, pending, opening=opening)
        finally:
            connection.close()

    def return_during_flush(active, running, emit):
        emissions.append(pool.submit(copy_context().run, emit, update_chunk("Late")))
        assert entered.wait(timeout=5)
        if shutdown:
            emit.interrupt("shutdown")

    monkeypatch.setattr(AgentTurn, "append_journal", delayed_append)
    runner.during_turn = return_during_flush
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            sessions.run_next_turn(session.pk)
        finally:
            release.set()
        with pytest.raises(runners.TurnStopped, match="lost"):
            emissions[0].result(timeout=5)
    check_unsaved(session, queued, runner, capture_tasks, usage=runner.outcome.usage)


def test_missing_outcome_and_stop_fail_cleanly(session):
    turn = session.post("No answer")
    claim = drivers.claim(session)
    assert session.settle_turn(claim) is models.SettleResult.SETTLED
    turn.refresh_from_db()
    assert turn.status == TurnStatus.FAILED and turn.error == "Agent runtime failed."
    assert session.status == SessionStatus.ERROR and turn.usage == {}


@pytest.mark.django_db(transaction=True)
def test_measurements_are_logged_per_flush_and_settlement(session, runner, monkeypatch, caplog):
    turn = session.post("Metrics")
    caplog.set_level(logging.INFO, logger=JOURNAL)
    items = [{"n": "é"}, {"n": 2}]

    def emit_two(active, running, emit):
        monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
        emit(items[0])
        monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 3600)
        emit(items[1])

    runner.during_turn = emit_two
    sessions.run_next_turn(session.pk)
    flush, bounds, settled = [record for record in caplog.records if record.name == JOURNAL]
    assert flush.turn == bounds.turn == settled.turn == turn.pk
    assert flush.attempt == bounds.attempt == settled.attempt == 1
    assert flush.items == 1 and flush.bytes == bounds.acknowledged_bytes == 13
    assert flush.duration_ms >= 0 and flush.result == "running"
    assert bounds.message == "Agent turn journal bounds"
    assert bounds.frozen_bytes == serialization.jsonb_text_size(items[1]) + 2
    assert settled.result == "settled" and settled.content is True
    assert settled.bytes == serialization.jsonb_text_size(items)


@pytest.mark.django_db(transaction=True)
def test_flush_failure_keeps_items_and_the_turn_running(session, runner, monkeypatch):
    turn = session.post("Transient failure, then final batch")
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    with drivers.fail_once(AgentTurn, "append_journal", InterfaceError, after=False):
        sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    assert turn.status == TurnStatus.COMPLETED
    assert turn.updates == [update_chunk("Reply")] and turn.text == "Reply"


def test_permanent_append_error_discards_the_rejected_batch(during_flush):
    execution = during_flush
    with (
        drivers.fail_once(AgentTurn, "save", DataError, after=True),
        pytest.raises(runners.TurnStopped, match="unsaved"),
    ):
        execution({"n": 1})
    assert execution.finish(wait=0).journal is None
    execution.claim.turn.refresh_from_db()
    assert execution.claim.turn.updates == []


def test_permanent_error_at_the_budget_still_releases_the_slot(session, runner):
    turn = session.post("No reserve")
    claim = drivers.claim(session)
    with drivers.fail_once(AgentSession, "_finish_turn", DataError, after=True):
        sessions._settle(
            session,
            claim,
            outcome=runner.outcome,
            stopped=None,
            journal=batch({"n": 1}),
            usage=runner.outcome.usage,
            until=monotonic() - 1,
        )
    turn.refresh_from_db()
    assert turn.status == TurnStatus.FAILED and turn.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE
    assert turn.usage == runner.outcome.usage and not turn.updates
