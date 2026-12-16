"""Turn journal accounting, evidence under pressure and the boundaries of each flush."""

import gc
import json
import logging
import os
import signal
import sys
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, perf_counter, process_time
from unittest.mock import patch

import pytest
from billiard.pool import SIG_SOFT_TIMEOUT, soft_timeout_sighandler
from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.db import DataError, OperationalError, connection, transaction
from django.db.models import TextField
from django.db.models.functions import Cast
from rebac import actor_context, system_context

from angee.agents import models, protocol, sessions
from angee.agents.models import TurnStatus
from angee.agents.runners import TurnOutcome, TurnStopped
from angee.agents.testing import drivers
from angee.agents.testing.drivers import dispatch_tool, emit_all, tool_call_updates, update_chunk
from angee.agents.testing.drivers import runner as runner  # noqa: F401
from angee.base import serialization
from angee.graphql import publishing

pytestmark = pytest.mark.django_db(transaction=True)
AgentTurn = apps.get_model("agents", "AgentTurn")
Agent = apps.get_model("agents", "Agent")
# Two fit in a batch, four in progress. Neither has room for one more ordinary event.
CHUNK = update_chunk("p" * 1940, thought=True)
NUMBERS = {"values": [1e16, 1e300, -0.0, 1.0, True, 1, False, 0, "é\n\u0001"]}


@pytest.fixture(autouse=True)
def small_limits(monkeypatch, caplog, request):
    caplog.set_level(logging.INFO, logger=models.journal_logger.name)
    if request.node.get_closest_marker("slow"):
        return
    monkeypatch.setattr(sessions, "TURN_JOURNAL_MAX_BYTES", 16384)
    monkeypatch.setattr(sessions, "TURN_PROGRESS_MAX_BYTES", 8192)
    monkeypatch.setattr(sessions, "TURN_EVENT_MAX_BYTES", 2048)
    monkeypatch.setattr(sessions, "TURN_BATCH_MAX_BYTES", 4096)
    monkeypatch.setattr(sessions, "TURN_IDENTIFIER_MAX_BYTES", 256)
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 3600)


@pytest.fixture
def execution(session):
    session.post("Bound the journal")
    claim = drivers.claim(session)
    with actor_context(claim.principal):
        yield sessions.TurnExecution(claim, started=monotonic())


def stored_size(turn):
    if connection.vendor == "postgresql":
        text = AgentTurn._base_manager.values_list(Cast("updates", TextField()), flat=True).get(pk=turn.pk)
        return len(text.encode())
    return serialization.jsonb_text_size(turn.updates)


def batch_size(batch):
    return sum(serialization.jsonb_text_size(json.loads(item)) + 2 for item in batch.items)


def run_turn(session, runner, stream):
    turn = session.post("Execute")
    runner.during_turn = stream
    sessions.run_next_turn(session.pk)
    turn.refresh_from_db()
    return turn


def bounds(caplog):
    (record,) = [r for r in caplog.records if r.message == "Agent turn journal bounds"]
    return record


def test_acknowledged_and_frozen_bytes_match_the_stored_text(execution, session, runner, monkeypatch, caplog):
    turn = execution.claim.turn
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    execution(NUMBERS)
    turn.refresh_from_db()
    acknowledged = execution._stored_bytes
    assert acknowledged == stored_size(turn)
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 3600)
    execution({"again": NUMBERS})
    finish = execution.finish()
    assert finish is execution.finish() and finish.journal.start == 1
    assert session.settle_turn(execution.claim, runner.outcome, journal=finish.journal) is models.SettleResult.SETTLED
    turn.refresh_from_db()
    assert stored_size(turn) == acknowledged + batch_size(finish.journal)
    assert bounds(caplog).frozen_bytes == batch_size(finish.journal)


def test_cap_holds_after_a_lost_acknowledgement(session, runner, monkeypatch, caplog):
    def stream(active, turn, emit):
        monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
        with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=True):
            emit(NUMBERS)
        for _ in range(5):
            emit(CHUNK)
        for index in range(4):
            emit_all(emit, tool_call_updates("probe", str(index), output="r" * 1920))

    turn = run_turn(session, runner, stream)
    assert turn.status == TurnStatus.COMPLETED
    assert len(turn.updates) == 1 + 3 + 4 * 3
    assert turn.updates[0]["values"][4] is True and turn.updates[0]["values"][6] is False
    measured = bounds(caplog)
    assert measured.frozen_bytes == 0
    assert stored_size(turn) == measured.acknowledged_bytes <= sessions.TURN_JOURNAL_MAX_BYTES
    (settled,) = [r for r in caplog.records if r.message == "Agent turn settlement"]
    assert settled.bytes == measured.acknowledged_bytes


def test_progress_past_its_budget_is_dropped_and_the_turn_completes(session, runner, caplog):
    oversized = update_chunk("a" * 2100)
    turn = run_turn(session, runner, lambda active, running, emit: emit_all(emit, [oversized] + [CHUNK] * 7))
    assert turn.status == TurnStatus.COMPLETED and turn.updates == [CHUNK] * 4
    record = bounds(caplog)
    assert record.dropped_items == 4 and record.reduced_items == 0
    assert record.dropped_bytes == serialization.jsonb_text_size([oversized, CHUNK, CHUNK, CHUNK])
    assert stored_size(turn) <= sessions.TURN_PROGRESS_MAX_BYTES


def test_tool_records_use_the_capacity_progress_cannot(session, runner):
    call = tool_call_updates("probe", "call", output="found")
    turn = run_turn(session, runner, lambda active, running, emit: emit_all(emit, [CHUNK] * 6 + call))
    assert turn.updates == [CHUNK] * 4 + call
    assert turn.tool_calls("probe")[0].status == "completed"
    assert sessions.TURN_PROGRESS_MAX_BYTES < stored_size(turn) <= sessions.TURN_JOURNAL_MAX_BYTES


def test_oversized_payloads_are_reduced_with_exact_identity(session, runner, caplog):
    ids = ["x" * 253, "x" * 254]
    title = "é" * 127
    payload = "z" * 3000
    unknown = {protocol.TOOL_OUTCOME_META: protocol.TOOL_OUTCOME_UNKNOWN}

    def stream(active, turn, emit):
        for ident in ids:
            proposal, opening, result = tool_call_updates(title, ident, output=payload, failed=True)
            proposal["rawInput"] = opening["rawInput"] = {"arg": payload}
            result["_meta"] = {**unknown, protocol.PUBLIC_SOURCES_META: [payload]}
            emit_all(emit, [proposal, opening, result])

    turn = run_turn(session, runner, stream)
    assert turn.status == TurnStatus.COMPLETED
    assert [call.tool_call_id for call in turn.tool_calls()] == ids
    for ident in ids:
        records = [u for u in turn.updates if u["toolCallId"] == ident]
        assert [u["status"] for u in records] == ["pending", "in_progress", "failed"]
        assert all(u["title"] == title and u["rawInput"] == protocol.TOOL_PAYLOAD_OMITTED for u in records[:2])
        assert records[-1]["rawOutput"] == protocol.TOOL_PAYLOAD_OMITTED and records[-1]["_meta"] == unknown
        assert all(serialization.jsonb_text_size(u) + 2 <= sessions.TURN_EVENT_MAX_BYTES for u in records)
    assert bounds(caplog).reduced_items == 6


def test_reduction_is_measured_in_encoded_bytes(session, runner):
    updates = tool_call_updates("look", "abc", output="\u0001" * 400)
    updates[-1]["_meta"] = {protocol.PUBLIC_SOURCES_META: ["kept"]}
    turn = run_turn(session, runner, lambda active, running, emit: emit_all(emit, updates))
    assert turn.updates[-1] == {**updates[-1], "rawOutput": protocol.TOOL_PAYLOAD_OMITTED}


def test_retained_sources_also_spend_the_payload_budget(execution, monkeypatch):
    dispatch_tool(execution, "a", title="read", raw_input={})
    monkeypatch.setattr(sessions, "TURN_PAYLOAD_MAX_BYTES", execution._stored_bytes + execution._reserved_bytes)
    result = tool_call_updates("read", "a", output="r" * 3000)[-1]
    execution({**result, "_meta": {protocol.PUBLIC_SOURCES_META: ["s" * 900]}})
    execution(tool_call_updates("read", "b")[0])
    execution.claim.turn.refresh_from_db()
    assert execution.claim.turn.updates[-1] == {**result, "rawOutput": protocol.TOOL_PAYLOAD_OMITTED}
    second, _ = map(json.loads, execution.finish().journal.items)
    assert second["rawInput"] == protocol.TOOL_PAYLOAD_OMITTED


def test_new_call_reduces_both_envelopes_when_only_the_proposal_fits(execution, monkeypatch):
    proposal = tool_call_updates("read", "a")[0]
    args = {"q": ""}
    args["q"] = "r" * (sessions.TURN_EVENT_MAX_BYTES - serialization.jsonb_text_size([{**proposal, "rawInput": args}]))
    monkeypatch.setattr(sessions, "TURN_JOURNAL_MAX_BYTES", 1500)
    dispatch_tool(execution, "a", title="read", raw_input=args)
    execution.claim.turn.refresh_from_db()
    assert [record["rawInput"] for record in execution.claim.turn.updates] == [protocol.TOOL_PAYLOAD_OMITTED] * 2
    assert execution._stored_bytes + execution._reserved_bytes <= sessions.TURN_JOURNAL_MAX_BYTES


@pytest.mark.parametrize(
    ("ident", "title"),
    [("é" * 128, "probe"), ("x" * (600 * 1024), "probe"), ("id", "a" * 255)],
    ids=["encoded-id", "huge-id", "title"],
)
@pytest.mark.parametrize("path", ["emit", "open_call", "dispatch"])
def test_over_long_identities_are_refused(session, runner, ident, title, path):
    class UnreadableArgs(dict):
        def items(self):
            pytest.fail("An invalid identity must be refused before reading arguments")

    stopped = []

    def stream(active, turn, emit):
        try:
            if path == "emit":
                emit(tool_call_updates(title, ident)[0])
            elif path == "open_call":
                emit.open_call(ident, title=title, raw_input={})
            else:
                emit.dispatch(None, call_id=ident, tool=title, args=UnreadableArgs())
        except TurnStopped as error:
            stopped.append(error.reason)
            raise

    turn = run_turn(session, runner, stream)
    assert stopped == ["invalid"] and turn.updates == []
    assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_RUNTIME_FAILURE_MESSAGE)


@pytest.mark.parametrize("bad", [None, True, "failed", "x" * 10240], ids=["null", "bool", "other", "long"])
def test_only_the_unknown_outcome_is_accepted(execution, bad):
    for ident, meta in [("a", {}), ("b", {protocol.TOOL_OUTCOME_META: "unknown"})]:
        proposal, _, result = tool_call_updates("probe", ident, failed=True)
        execution(proposal)
        execution({**result, "_meta": meta})
    proposal, _, result = tool_call_updates("probe", "bad", failed=True)
    execution(proposal)
    with pytest.raises(TurnStopped, match="invalid"):
        execution({**result, "_meta": {protocol.TOOL_OUTCOME_META: bad}})
    execution.claim.turn.refresh_from_db()
    items = execution.claim.turn.updates
    assert items[1]["_meta"] == {} and items[3]["_meta"] == {protocol.TOOL_OUTCOME_META: "unknown"}
    assert json.loads(execution.finish().journal.items[-1])["rawOutput"] == protocol.TOOL_NOT_APPLIED


def fill_with_calls(emit, *, last=1825):
    # Four dispatched calls leave only 72 bytes beyond their minimal results.
    for i in range(4):
        dispatch_tool(emit, f"k{i}", title="probe", raw_input={"q": "x" * (last if i == 3 else 1825)})


def test_every_recorded_call_keeps_room_for_its_result(session, runner, caplog):
    def stream(active, turn, emit):
        fill_with_calls(emit)
        for i in reversed(range(4)):
            result = tool_call_updates("probe", f"k{i}", output="r" * 1000)[-1]
            emit({**result, "_meta": {protocol.PUBLIC_SOURCES_META: ["source"]}})

    turn = run_turn(session, runner, stream)
    assert turn.status == TurnStatus.COMPLETED and len(turn.updates) == 12
    assert turn.effective_updates() == turn.updates and not turn.has_unknown_effects(turn.updates)
    assert [call.status for call in turn.tool_calls()] == ["completed"] * 4
    assert all(u["rawOutput"] == protocol.TOOL_PAYLOAD_OMITTED and "_meta" not in u for u in turn.updates[-4:])
    assert bounds(caplog).reduced_items == 4
    assert stored_size(turn) <= sessions.TURN_JOURNAL_MAX_BYTES


@pytest.mark.parametrize("path", ["proposal", "new", "proposed"])
def test_a_call_that_cannot_be_recorded_ends_the_attempt_unsaved(session, runner, path):
    effects = []
    proposal = tool_call_updates("probe", "new")[0]

    def stream(active, turn, emit):
        fill_with_calls(emit, last=1680 if path == "proposed" else 1825)
        if path != "new":
            emit(proposal)
        dispatch_tool(emit, "new", title="probe", raw_input=proposal["rawInput"])
        effects.append("new")

    turn = run_turn(session, runner, stream)
    assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_PROGRESS_UNSAVED_MESSAGE)
    assert not effects
    records = [u for u in turn.updates if u["toolCallId"] == "new"]
    if path == "proposed":
        assert len(records) == 2 and records[0] == proposal
        assert records[1]["rawOutput"] == protocol.TOOL_NOT_APPLIED
    else:
        assert not records
    assert stored_size(turn) <= sessions.TURN_JOURNAL_MAX_BYTES


@pytest.mark.parametrize("after", [False, True], ids=["before-commit", "lost-ack"])
def test_failed_pre_flush_keeps_the_confirmed_result(session, runner, after):
    first = tool_call_updates("write", "a", output="confirmed")
    second = tool_call_updates("write", "b", output="sibling")
    prefix = [*first[:2], *second[:2], CHUNK, CHUNK]

    def stream(active, turn, emit):
        emit_all(emit, prefix)
        with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=after):
            emit(first[-1])
        emit(second[-1])

    turn = run_turn(session, runner, stream)
    assert turn.status == TurnStatus.COMPLETED
    assert turn.updates == [*prefix, first[-1], second[-1]]
    assert turn.effective_updates() == turn.updates
    assert stored_size(turn) <= sessions.TURN_JOURNAL_MAX_BYTES


@pytest.mark.parametrize("kind", ["progress", "proposal"])
def test_transient_capacity_flush_retries_without_stopping(execution, kind):
    waiting = CHUNK if kind == "progress" else tool_call_updates("read", "a")[0]
    emit_all(execution, [CHUNK, CHUNK])
    with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=False):
        execution(waiting)
    assert execution._stored == 0
    dispatch_tool(execution, "b", title="read", raw_input={})
    execution.claim.turn.refresh_from_db()
    assert execution.claim.turn.updates[:3] == [CHUNK, CHUNK, waiting]


@pytest.mark.parametrize("phase", ["timed", "capacity"])
def test_unconfirmed_flush_blocks_outstanding_dispatch(execution, phase, monkeypatch):
    handle = execution.open_call("later", title="read", raw_input={})
    if phase == "timed":
        monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    else:
        emit_all(execution, [CHUNK, CHUNK])
    with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=True):
        execution(CHUNK)
    with pytest.raises(TurnStopped, match="uncertain"):
        execution.dispatch(handle, call_id="later", tool="read", args={})
    assert not handle.dispatched


@pytest.mark.parametrize("phase", ["pre-flush", "admission", "unconfirmed"])
def test_strict_failure_is_latched_with_the_release(execution, phase):
    proposal, opening, _ = tool_call_updates("write", "c")
    if phase == "pre-flush":
        emit_all(execution, [CHUNK, CHUNK])

    lock = execution._lock
    releases = []
    observed = []

    class RecordingLock:
        def __enter__(self):
            lock.acquire()

        def __exit__(self, *args):
            if append.called and not execution._flushing:
                releases.append(execution._stopped)
            lock.release()
            if len(releases) == 1 and not observed:
                observed.append(None)
                with ThreadPoolExecutor(1) as pool:
                    observed[0] = pool.submit(execution, {"other": True}).exception(timeout=5)

    failure = models.OpeningCommitUnconfirmed if phase == "unconfirmed" else OperationalError
    with patch.object(AgentTurn, "append_journal", side_effect=failure) as append:
        execution._lock = RecordingLock()
        with pytest.raises(TurnStopped, match="uncertain"):
            execution.open_call("c", title="write", raw_input=proposal["rawInput"])
        execution._lock = lock
    assert append.call_count == 1
    finish = execution.finish()
    assert releases and all(reason is finish.stopped for reason in releases)
    assert observed == [finish.stopped] and finish.stopped.reason == "uncertain"
    tail = [json.loads(item) for item in finish.journal.items]
    if phase == "pre-flush":
        assert tail == [CHUNK, CHUNK]
    else:
        assert tail[:2] == [proposal, opening] and tail[2]["rawOutput"] == protocol.TOOL_NOT_APPLIED


def test_waiting_proposal_holds_capacity_during_concurrent_proposals(execution, monkeypatch):
    append = AgentTurn.append_journal
    waiting = tool_call_updates("read", "a")[0] | {"rawInput": {"x": "z" * 1800}}

    def compete():
        with pytest.raises(TurnStopped, match="unsaved"):
            for index in range(200):
                execution(tool_call_updates("read", f"q{index}")[0] | {"rawInput": {"x": "y" * 1200}})

    def persist(claim, batch, *, opening=None):
        with ThreadPoolExecutor(1) as pool:
            pool.submit(compete).result(timeout=5)
        return append(claim, batch, opening=opening)

    emit_all(execution, [CHUNK, CHUNK])
    monkeypatch.setattr(AgentTurn, "append_journal", persist)
    with pytest.raises(TurnStopped, match="unsaved"):
        execution(waiting)
    assert "a" in execution._calls
    assert (
        execution._stored_bytes + execution._pending_bytes + execution._reserved_bytes
        <= sessions.TURN_JOURNAL_MAX_BYTES
    )
    finish = execution.finish()
    assert execution._stored_bytes + batch_size(finish.journal) <= sessions.TURN_JOURNAL_MAX_BYTES


def test_every_ordinary_batch_respects_the_batch_limit(execution, session, runner, monkeypatch, caplog):
    append = AgentTurn.append_journal
    batches = []
    proposals = [tool_call_updates("read", f"p{i}")[0] for i in range(34)]

    def persist(claim, batch, *, opening=None):
        batches.append(batch)
        if len(batches) == 1:
            with ThreadPoolExecutor(1) as pool:
                pool.submit(emit_all, execution, [CHUNK, CHUNK, *proposals]).result(timeout=5)
        return append(claim, batch, opening=opening)

    monkeypatch.setattr(AgentTurn, "append_journal", persist)
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    execution(CHUNK)
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 3600)
    result = tool_call_updates("read", "p0", failed=True)[-1]
    execution(result)
    finish = execution.finish()
    assert len(batches) >= 2
    assert all(0 < batch_size(batch) <= sessions.TURN_BATCH_MAX_BYTES for batch in batches)
    assert bounds(caplog).dropped_items == 1
    assert session.settle_turn(execution.claim, runner.outcome, journal=finish.journal) is models.SettleResult.SETTLED
    turn = execution.claim.turn
    turn.refresh_from_db()
    expected = [CHUNK, CHUNK, *proposals, result]
    assert turn.updates[: len(expected)] == expected
    assert len(turn.tool_calls()) == len(proposals)
    assert stored_size(turn) <= sessions.TURN_JOURNAL_MAX_BYTES


def test_admission_batch_fits_after_its_pre_flush(execution):
    emit_all(execution, [CHUNK, CHUNK])
    with patch.object(AgentTurn, "append_journal", wraps=AgentTurn.append_journal) as append:
        dispatch_tool(execution, "next", title="probe", raw_input={"arg": "x" * 1700})
    first, strict = append.call_args_list
    assert first.kwargs["opening"] is None and strict.kwargs["opening"] == "next"
    assert all(batch_size(call.args[1]) <= sessions.TURN_BATCH_MAX_BYTES for call in (first, strict))
    assert json.loads(strict.args[1].items[-1])["status"] == "in_progress"


def test_transient_admission_pre_flush_preserves_only_the_proposal(execution):
    proposal = tool_call_updates("read", "next")[0]
    emit_all(execution, [proposal, CHUNK, update_chunk("p" * 1650)])
    with (
        drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=True),
        pytest.raises(TurnStopped, match="uncertain"),
    ):
        execution.open_call("next", title="read", raw_input={"arg": "x" * 400})
    items = [json.loads(item) for item in execution.finish().journal.items]
    assert [u.get("status") for u in items] == ["pending", None, None, "failed"]
    assert items[-1]["rawOutput"] == protocol.TOOL_NOT_APPLIED


def test_frozen_settlement_batch_is_bounded_by_the_remaining_budget(execution, session, runner):
    proposals = [tool_call_updates("read", f"p{i}")[0] for i in range(46)]
    emit_all(execution, proposals)
    finish = execution.finish()
    assert execution._stored_bytes > 0 and execution._reserved_bytes == 0
    remaining = sessions.TURN_JOURNAL_MAX_BYTES - execution._stored_bytes
    assert sessions.TURN_BATCH_MAX_BYTES < batch_size(finish.journal) <= remaining
    assert session.settle_turn(execution.claim, runner.outcome, journal=finish.journal) is models.SettleResult.SETTLED
    turn = execution.claim.turn
    turn.refresh_from_db()
    assert len(turn.updates) == len(proposals) * 2 and turn.effective_updates() == turn.updates
    assert all(u["rawOutput"] == protocol.TOOL_NOT_APPLIED for u in turn.updates[len(proposals) :])
    assert stored_size(turn) <= sessions.TURN_JOURNAL_MAX_BYTES


@pytest.mark.parametrize("other", [True, 1.0])
def test_argument_digests_are_released_at_dispatch(execution, other):
    args = {"arg": "x" * 3000, "number": 1}
    handle = execution.open_call("one", title="read", raw_input=args)
    call = execution._calls["one"]
    assert len(call.key) == 64
    execution.dispatch(handle, call_id="one", tool="read", args=args)
    assert call.key is None
    handle = execution.open_call("two", title="read", raw_input=args)
    with pytest.raises(TurnStopped, match="invalid"):
        execution.dispatch(handle, call_id="two", tool="read", args={**args, "number": other})
    assert not handle.dispatched


@pytest.mark.parametrize("path", ["keeper", "checkpoint", "close"])
def test_stop_is_observed_while_progress_is_dropped(session, runner, caplog, path):
    observed = []

    def stream(active, turn, emit):
        emit_all(emit, [CHUNK] * 6)
        if path == "close":
            active.close(actor=session.user)
        else:
            active.stop_turns([turn.pk], actor=session.user)
        if path == "checkpoint":
            with pytest.raises(TurnStopped, match="stop"):
                emit.checkpoint()
        else:
            drivers.lease_round(sessions.keeper)
        try:
            emit(CHUNK)
        except TurnStopped as error:
            observed.append(error.reason)
            raise

    with drivers.live_keeper(renew=30):
        turn = run_turn(session, runner, stream)
    assert observed == ["stop"] and turn.status == TurnStatus.CANCELED
    assert turn.updates == [CHUNK] * 4
    assert bounds(caplog).dropped_items == 2 and bounds(caplog).frozen_bytes > 0


def test_revoked_principal_cannot_admit_after_progress_is_dropped(session, runner, caplog):
    effects = []

    def stream(active, turn, emit):
        emit_all(emit, [CHUNK] * 6)
        with system_context(reason="fixtures.load"):
            Agent.objects.filter(pk=active.agent_id).update(user=None)
        dispatch_tool(emit, "write", title="write", raw_input={})
        effects.append(1)

    turn = run_turn(session, runner, stream)
    assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_ACCESS_LOST_MESSAGE)
    assert not effects and turn.updates == [CHUNK, CHUNK]
    assert bounds(caplog).dropped_items == 2 and bounds(caplog).frozen_bytes == 0
    assert any(r.message == "Agent turn journal flush" and r.result == "denied" for r in caplog.records)


@pytest.mark.parametrize("phase", ["admission", "capacity", "settlement"])
def test_rollback_only_journal_savepoint_never_acknowledges_missing_evidence(session, runner, caplog, phase):
    armed = phase != "settlement"
    rolled_back = []
    dispatched = []
    offsets = []
    call = tool_call_updates("read", "a", output="confirmed")

    def rollback(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if (
            armed
            and not rolled_back
            and sql.startswith("UPDATE")
            and AgentTurn._meta.db_table in sql
            and '"updates"' in sql
        ):
            rolled_back.append(True)
            transaction.set_rollback(True)
        return result

    def stream(active, turn, emit):
        nonlocal armed
        if phase == "admission":
            with connection.execute_wrapper(rollback):
                emit_all(emit, call)
                dispatched.append(True)
        elif phase == "capacity":
            emit_all(emit, [*call, CHUNK, CHUNK])
            with connection.execute_wrapper(rollback):
                emit(CHUNK)
            offsets.append(emit._stored)
        else:
            emit_all(emit, call[:2])
            with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=False):
                emit(call[-1])
            armed = True

    if phase == "settlement":
        with connection.execute_wrapper(rollback):
            turn = run_turn(session, runner, stream)
    else:
        turn = run_turn(session, runner, stream)
    assert rolled_back and not dispatched
    if phase == "admission":
        assert turn.status == TurnStatus.FAILED and turn.error == protocol.TURN_PROGRESS_UNSAVED_MESSAGE
        assert turn.updates[-1]["rawOutput"] == protocol.TOOL_NOT_APPLIED
    else:
        assert turn.status == TurnStatus.COMPLETED
        assert turn.updates == call + ([CHUNK] * 3 if phase == "capacity" else [])
        assert offsets == ([len(call)] if phase == "capacity" else [])
    (settled,) = [r for r in caplog.records if r.message == "Agent turn settlement"]
    assert settled.bytes == stored_size(turn)


@pytest.mark.parametrize("overlap", [False, True], ids=["no-journal", "full-overlap"])
@pytest.mark.parametrize("kind", ["completed", "failed"])
def test_settlement_verifies_content_after_savepoint_rollback(session, runner, monkeypatch, overlap, kind):
    writes = []
    outcome = runner.outcome = TurnOutcome(
        kind=kind, text="answer", output={"ok": True, "n": 1e16}, error="refused", usage={"requests": 2}
    )

    def rollback(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith("UPDATE") and AgentTurn._meta.db_table in sql and '"usage"' in sql:
            writes.append(sql)
            if len(writes) == 1:
                transaction.set_rollback(True)
        return result

    def stream(active, turn, emit):
        if overlap:
            monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
            with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=True):
                emit(NUMBERS)

    with connection.execute_wrapper(rollback):
        turn = run_turn(session, runner, stream)
    session.refresh_from_db()
    assert turn.status == kind and runner.prompts == ["Execute"]
    assert serialization.json_equal(turn.updates, [NUMBERS] if overlap else [])
    assert turn.usage == session.usage == outcome.usage
    if kind == "completed":
        assert (turn.text, turn.output, turn.error) == (outcome.text, outcome.output, "")
    else:
        assert (turn.text, turn.output, turn.error) == ("", None, outcome.error)
    assert len(writes) == 2


@contextmanager
def soft_limit_at(method, step):
    """Send Billiard's real signal on a selected executed line, independent of source line numbers."""
    if SIG_SOFT_TIMEOUT is None:
        pytest.skip("Billiard soft limits require SIGUSR1")
    target = method.__qualname__
    steps = 0
    delivered = []

    def interrupt(frame, event, arg):
        nonlocal steps
        if not frame.f_code.co_qualname.startswith(target):
            return None
        if event == "line":
            steps += 1
            if steps == step:
                signal.raise_signal(SIG_SOFT_TIMEOUT)
                delivered.append(True)
        return interrupt

    handler = signal.signal(SIG_SOFT_TIMEOUT, soft_timeout_sighandler)
    previous = sys.gettrace()
    try:
        sys.settrace(interrupt)
        yield delivered
    finally:
        sys.settrace(previous)
        signal.signal(SIG_SOFT_TIMEOUT, handler)


@pytest.mark.parametrize("stage", ["proposal", "result", "closing", "prefix", "flush"])
def test_soft_limit_at_each_append_step_consumes_reservation_once(execution, monkeypatch, stage):
    proposal, _, result = tool_call_updates("missing", "c", output="unknown tool", failed=True)
    flushing = stage in ("prefix", "flush")
    prefix = [CHUNK, CHUNK] if flushing else []
    cap = serialization.jsonb_text_size([*prefix, proposal]) + sessions._reserve("c")
    monkeypatch.setattr(sessions, "TURN_JOURNAL_MAX_BYTES", cap)
    sent = []

    def append(claim, batch, *, opening):
        sent.append(batch)
        return models.JournalResult.RUNNING

    monkeypatch.setattr(AgentTurn, "append_journal", append)
    target = {"prefix": execution._prefix_locked, "flush": execution._flush}.get(stage, execution._append_locked)
    for stop_at in range(1, 100):
        sent.clear()
        sink = sessions.TurnExecution(execution.claim, started=monotonic())
        emit_all(sink, prefix)
        if stage in ("result", "closing"):
            sink(proposal)
        try:
            with soft_limit_at(target, stop_at) as delivered:
                if stage == "closing":
                    sink.finish()
                else:
                    sink(result if stage == "result" else proposal)
        except SoftTimeLimitExceeded:
            assert delivered, (stage, stop_at)
        else:
            assert not delivered
            break
        assert not sink._flushing and sink._waiting is None
        expected = [proposal, result] if stage == "result" else prefix
        assert sink._stored == len(expected) and sink._stored_bytes == sum(map(batch_size, sent))
        assert [json.loads(item) for batch in sent for item in batch.items] == expected
        assert sink._reserved_bytes == sum(call.reserve for call in sink._calls.values())
        finish = sink._frozen if stage == "closing" else sink.finish()
        frozen = finish.journal
        if stage == "result":
            assert frozen is None and sink._reserved_bytes == sink._pending_bytes == 0
            assert sink._stored_bytes <= cap
            continue
        assert frozen.start == len(prefix) and len(frozen.items) == 2
        first, last = map(json.loads, frozen.items)
        assert first == proposal and last["status"] == "failed"
        assert last["rawOutput"] == protocol.TOOL_NOT_APPLIED
        assert batch_size(frozen) == sink._pending_bytes <= cap - sink._stored_bytes
        assert sink._reserved_bytes == 0
    assert 1 < stop_at < 99


@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize(
    ("method", "step"),
    [(sessions.TurnExecution._end_locked, 3), (sessions.TurnExecution._finalize_locked, 2)],
)
def test_soft_limit_during_finalization_settles_confirmed_write(session, runner, stopped, method, step):
    confirmed = tool_call_updates("write", "a", output="saved")
    proposal = tool_call_updates("later", "b")[0]

    def stream(active, turn, emit):
        emit_all(emit, [*confirmed, proposal])
        if stopped:
            with pytest.raises(TurnStopped, match="invalid"):
                emit({"toolCallId": "unknown"})

    # The runner fences once on return. The second fence belongs to finish().
    with soft_limit_at(method, step) as delivered:
        turn = run_turn(session, runner, stream)
    assert delivered and turn.status == TurnStatus.FAILED
    expected = protocol.TURN_RUNTIME_FAILURE_MESSAGE if stopped else "The agent turn exceeded its time limit."
    assert turn.error == expected
    assert turn.updates[:-1] == [*confirmed, proposal] and turn.updates[-1]["rawOutput"] == protocol.TOOL_NOT_APPLIED
    assert turn.usage == runner.outcome.usage


def test_flush_delivers_changes_after_ownership_release(execution, monkeypatch):
    seen = []

    def send(group, message, *, deadline=None):
        if message["model"] == AgentTurn._meta.label:
            seen.append((execution._flushing, execution._stored, deadline.until))

    publishing.connect_change_publishers()
    monkeypatch.setattr(publishing, "broadcast_group", send)
    monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
    execution(CHUNK)
    assert seen == [(False, 1, float("inf"))]


@pytest.mark.parametrize("depth", [475, 550])
def test_deep_tool_payloads_keep_prior_evidence_and_outcome(session, runner, depth):
    nested = "value"
    for _ in range(depth):
        nested = [nested]
    prior = tool_call_updates("read", "first", output="confirmed")
    proposal, opening, result = tool_call_updates("write", "deep", failed=True, output=nested)
    proposal["rawInput"] = opening["rawInput"] = {"arg": nested}
    outcome = {protocol.TOOL_OUTCOME_META: protocol.TOOL_OUTCOME_UNKNOWN}
    result["_meta"] = {**outcome, protocol.PUBLIC_SOURCES_META: nested}

    def stream(active, turn, emit):
        emit_all(emit, [*prior, proposal, opening, result])

    turn = run_turn(session, runner, stream)
    assert turn.status == TurnStatus.COMPLETED and turn.text == runner.outcome.text
    assert turn.updates == [
        *prior,
        {**proposal, "rawInput": protocol.TOOL_PAYLOAD_OMITTED},
        {**opening, "rawInput": protocol.TOOL_PAYLOAD_OMITTED},
        {**result, "rawOutput": protocol.TOOL_PAYLOAD_OMITTED, "_meta": outcome},
    ]


@pytest.mark.parametrize("where", ["flush", "settlement"])
@pytest.mark.parametrize("tool", [False, True])
def test_permanently_rejected_record_cannot_erase_confirmed_result(session, runner, monkeypatch, where, tool):
    prior = tool_call_updates("read", "first", output="confirmed")
    sibling = tool_call_updates("read", "second", output="rejected")
    rejected = sibling[-1] if tool else update_chunk("rejected")
    if tool:
        prior[2:2] = sibling[:2]
    save = AgentTurn.save

    def reject(turn, *args, **kwargs):
        if "updates" in (kwargs.get("update_fields") or ()) and rejected in turn.updates:
            raise DataError("unstorable record")
        return save(turn, *args, **kwargs)

    def stream(active, turn, emit):
        emit_all(emit, prior)
        if where == "flush":
            monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
            emit(rejected)
        elif tool:
            with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=False):
                emit(rejected)
        else:
            emit(rejected)

    monkeypatch.setattr(AgentTurn, "save", reject)
    turn = run_turn(session, runner, stream)
    assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_PROGRESS_UNSAVED_MESSAGE)
    assert turn.updates[: len(prior)] == prior
    assert turn.tool_calls()[0].status == "completed" and rejected not in turn.updates


@pytest.mark.parametrize("overlap", [0, 2])
def test_first_rejected_payload_keeps_ten_results_and_verified_overlap(session, runner, monkeypatch, overlap):
    calls = [tool_call_updates("write", str(i), output=f"confirmed {i}") for i in range(10 + overlap)]
    results = [call[-1] for call in calls]
    rejected = results[overlap]
    save = AgentTurn.save

    def reject(turn, *args, **kwargs):
        if "updates" in (kwargs.get("update_fields") or ()) and rejected in turn.updates:
            raise DataError("unstorable result")
        return save(turn, *args, **kwargs)

    def stream(active, turn, emit):
        for call in calls:
            emit_all(emit, call[:2])
        # Lose each acknowledgement in the committed prefix, then keep the suffix for settlement.
        now = monotonic()
        monkeypatch.setattr(sessions, "monotonic", lambda: now)
        monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 1)
        for result in results[:overlap]:
            with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=True):
                emit(result)
            now += sessions.SESSION_UPDATE_FLUSH_SECONDS
        append = AgentTurn.append_journal

        def persist(claim, batch, *, opening):
            # The other nine results must already be queued when rejection stops the runner.
            emit_all(emit, results[overlap + 1 :])
            return append(claim, batch, opening=opening)

        with patch.object(AgentTurn, "append_journal", persist):
            emit(rejected)

    monkeypatch.setattr(AgentTurn, "save", reject)
    turn = run_turn(session, runner, stream)
    assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_PROGRESS_UNSAVED_MESSAGE)
    results[overlap] = {**rejected, "rawOutput": protocol.TOOL_PAYLOAD_OMITTED}
    assert turn.updates == [item for call in calls for item in call[:2]] + results
    assert turn.effective_updates() == turn.updates
    assert stored_size(turn) <= sessions.TURN_JOURNAL_MAX_BYTES


def test_settlement_measurement_runs_after_commit_and_cannot_change_the_answer(session, runner, monkeypatch):
    observed = []

    def fail_measurement(value):
        observed.append(connection.in_atomic_block)
        raise ValueError("measurement fault")

    monkeypatch.setattr(models, "jsonb_text_size", fail_measurement)
    turn = run_turn(session, runner, lambda active, turn, emit: emit(CHUNK))
    assert observed == [False]
    assert turn.status == TurnStatus.COMPLETED and turn.updates == [CHUNK]


def test_lone_surrogate_is_replaced_in_storage_but_bound_exactly(execution):
    args = {"q": "\ud800"}
    dispatch_tool(execution, "a", title="read", raw_input=args)
    execution.claim.turn.refresh_from_db()
    assert [item["rawInput"] for item in execution.claim.turn.updates] == [{"q": "?"}] * 2
    handle = execution.open_call("b", title="read", raw_input=args)
    with pytest.raises(TurnStopped, match="invalid"):
        execution.dispatch(handle, call_id="b", tool="read", args={"q": "?"})


@pytest.mark.parametrize("proposed", [False, True])
def test_open_call_measures_a_large_payload_once(execution, monkeypatch, proposed):
    if proposed:
        execution(tool_call_updates("read", "a")[0])
    payload = "z" * 100_000
    measured = []
    dumps = json.dumps

    def encode(value, **kwargs):
        if value == payload:
            measured.append(len(value))
        return dumps(value, **kwargs)

    monkeypatch.setattr(json, "dumps", encode)
    dispatch_tool(execution, "a", title="read", raw_input={"arg": payload})
    assert measured == [len(payload)]


@pytest.mark.parametrize("status", ["failed", "completed"])
@pytest.mark.parametrize("unknown", [False, True])
def test_minimal_result_always_fits_its_reservation(execution, monkeypatch, status, unknown):
    ident = "é" * 127
    dispatch_tool(execution, ident, title="read", raw_input={})
    reserve = execution._reserved_bytes
    monkeypatch.setattr(sessions, "TURN_JOURNAL_MAX_BYTES", execution._stored_bytes + reserve)
    outcome = {protocol.TOOL_OUTCOME_META: protocol.TOOL_OUTCOME_UNKNOWN} if unknown else {}
    result = tool_call_updates("read", ident, output="x" * 900, failed=status == "failed")[-1]
    execution({**result, "_meta": {**outcome, protocol.PUBLIC_SOURCES_META: ["source"]}})
    assert execution.finish().journal is None
    execution.claim.turn.refresh_from_db()
    stored = execution.claim.turn.updates[-1]
    assert serialization.jsonb_text_size([stored]) <= reserve and execution._reserved_bytes == 0
    assert stored == {
        **result,
        "rawOutput": protocol.TOOL_PAYLOAD_OMITTED,
        **({"_meta": outcome} if outcome else {}),
    }


@pytest.mark.parametrize("count", [6, pytest.param(100, marks=pytest.mark.slow)])
def test_tool_heavy_turn_degrades_instead_of_failing(session, runner, count, monkeypatch):
    if count == 6:
        monkeypatch.setattr(sessions, "TURN_PAYLOAD_MAX_BYTES", 12288)

    # The complete result, including its envelope and array separator, reaches the event cap.
    def stream(active, turn, emit):
        if count == 6:
            emit_all(emit, [CHUNK] * 4)
        for i in range(count):
            call = tool_call_updates("fetch", str(i))
            call[-1]["_meta"] = {protocol.PUBLIC_SOURCES_META: ["source"]}
            call[-1]["rawOutput"] = "r" * (sessions.TURN_EVENT_MAX_BYTES - serialization.jsonb_text_size([call[-1]]))
            emit_all(emit, call)

    turn = run_turn(session, runner, stream)
    assert turn.status == TurnStatus.COMPLETED, turn.error
    calls = turn.tool_calls()
    assert [call.tool_call_id for call in calls] == [str(i) for i in range(count)]
    assert all(call.status == "completed" for call in calls)
    assert calls[0].raw_output.startswith("rrr")
    assert calls[-1].raw_output == protocol.TOOL_PAYLOAD_OMITTED
    assert "_meta" not in turn.updates[-1]
    assert all(item["rawInput"] == protocol.TOOL_PAYLOAD_OMITTED for item in turn.updates[-3:-1])
    assert turn.updates == turn.effective_updates()
    assert stored_size(turn) <= sessions.TURN_JOURNAL_MAX_BYTES


def _realistic(target, label):
    """Fill exactly target bytes with thought chunks and tools returning 30 KiB."""
    updates = []
    remaining = target
    while remaining > 32 * 1024:
        ident = f"{label}-{len(updates)}"
        part = [
            update_chunk("Looking up the next group. " * 8, thought=True),
            *tool_call_updates("lookup", ident, output="x" * (30 * 1024)),
        ]
        updates.extend(part)
        remaining -= serialization.jsonb_text_size(part)
    blank = serialization.jsonb_text_size([update_chunk("", thought=True)])
    updates.append(update_chunk("t" * (remaining - blank), thought=True))
    assert serialization.jsonb_text_size(updates) == target
    return updates


def benchmark_journal(session, caplog, record_property, rss):
    """Measure the three synthetic workloads on a disposable test database."""
    cap = sessions.TURN_JOURNAL_MAX_BYTES

    def report(label, **metrics):
        line = json.dumps({"workload": label, **metrics})
        print(line)
        record_property("journal_benchmark", line)

    def measure(label, operation):
        gc.collect()
        before = rss()
        tracemalloc.start()
        try:
            start = perf_counter()
            result = operation()
            elapsed = perf_counter() - start
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        report(label, ms=elapsed * 1000, traced_peak=peak, rss_delta=rss() - before)
        return result

    def settle(claim, sink=None):
        journal = sink.finish().journal if sink else None
        result = session.settle_turn(claim, TurnOutcome(kind="completed", text="ok"), journal=journal)
        assert result is models.SettleResult.SETTLED
        claim.turn.refresh_from_db()
        assert claim.turn.status == TurnStatus.COMPLETED
        size = stored_size(claim.turn)
        assert size == serialization.jsonb_text_size(claim.turn.updates) <= cap
        return size

    session.post("cap")
    claim = drivers.claim(session)
    batch_bytes = 64 * 1024
    prefix = _realistic(cap - batch_bytes, "prefix")
    for start in range(0, len(prefix), 60):
        group = prefix[start : start + 60]
        assert serialization.jsonb_text_size(group) <= sessions.TURN_BATCH_MAX_BYTES
        assert drivers.append(claim, *group) is models.JournalResult.RUNNING
    suffix = _realistic(batch_bytes, "suffix")
    batch = models.JournalBatch(len(prefix), tuple(map(serialization.canonical_json, suffix)))
    with actor_context(claim.principal):
        assert measure("append", lambda: AgentTurn.append_journal(claim, batch)) is models.JournalResult.RUNNING
    assert settle(claim) == cap

    session.post("large")
    claim = drivers.claim(session)
    sink = sessions.TurnExecution(claim, started=monotonic())
    payload = "x" * (10 * 1024 * 1024)
    proposal, _, result = tool_call_updates("lookup", "large", output=payload)
    proposal["rawInput"] = {"arg": payload}
    with actor_context(claim.principal):
        measure("proposal", lambda: sink(proposal))
        handle = measure("admit", lambda: sink.open_call("large", title="lookup", raw_input=proposal["rawInput"]))
        measure("dispatch", lambda: sink.dispatch(handle, call_id="large", tool="lookup", args=proposal["rawInput"]))
        with patch.object(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0):
            measure("result", lambda: sink(result))
    assert sink._calls["large"].key is None
    settle(claim, sink)
    assert [u.get("rawInput", u.get("rawOutput")) for u in claim.turn.updates] == [protocol.TOOL_PAYLOAD_OMITTED] * 3

    session.post("small")
    claim = drivers.claim(session)
    sink = sessions.TurnExecution(claim, started=monotonic())
    chunk = update_chunk("x", thought=True)
    count = 50_000
    with actor_context(claim.principal):
        start, cpu = perf_counter(), process_time()
        for _ in range(count):
            sink(chunk)
        seconds, cpu_seconds = perf_counter() - start, process_time() - cpu
    flushes = [r for r in caplog.records if r.message == "Agent turn journal flush" and r.turn == claim.turn_id]
    item_bytes = serialization.jsonb_text_size([chunk])
    report(
        "small",
        count=count,
        item_bytes=item_bytes,
        cpu_us=cpu_seconds * 1e6 / count,
        wall_seconds=seconds,
        appends=len(flushes),
        sent=[r.bytes for r in flushes],
        frozen=sink._pending_bytes,
        dropped=sink._dropped_items,
    )
    assert 0 <= sessions.TURN_PROGRESS_MAX_BYTES - settle(claim, sink) < item_bytes


@pytest.mark.slow
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Measure the PostgreSQL journal in CI")
def test_postgres_journal_benchmark(session, caplog, record_property):
    def rss():
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")

    benchmark_journal(session, caplog, record_property, rss)
