"""Admission, dispatch, settlement and effective outcomes on a real turn."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_compose.serving import artifact_path
from fastmcp.exceptions import ToolError
from psycopg.errors import LockNotAvailable
from rebac import actor_context

from angee.agents import models, protocol, sessions
from angee.agents.models import JournalBatch, JournalResult, TurnStatus
from angee.agents.runners import ToolAdmission, TurnOutcome, TurnStopped
from angee.agents.testing import drivers
from angee.agents.testing.drivers import runner as runner  # noqa: F401
from angee.agents.testing.schemas import console_schema
from angee.base.serialization import canonical_json
from angee.base.testing.locks import submit
from angee.base.testing.queries import statement_body
from angee.graphql import publishing
from angee.graphql.events import ChangePayload
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_user

pytestmark = pytest.mark.django_db(transaction=True)
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
PROPOSAL, OPENING, RESULT = drivers.tool_call_updates("probe", "c1")
ARGS = PROPOSAL["rawInput"]


def admit(sink, ident="c1", args=ARGS):
    return sink.open_call(ident, title="probe", raw_input=args)


def send(sink, handle, ident="c1", args=ARGS):
    sink.dispatch(handle, call_id=ident, tool="probe", args=args)


def journal(turn):
    return AgentTurn._base_manager.values_list("updates", flat=True).get(pk=turn.pk)


@pytest.fixture
def execution(session):
    session.post("One attempt")
    claim = drivers.claim(session)
    with actor_context(claim.principal):
        yield sessions.TurnExecution(claim, started=monotonic())


def test_open_call_commits_the_opening_before_returning(execution):
    handle = admit(execution)
    assert isinstance(handle, ToolAdmission) and not handle.dispatched
    if connection.vendor == "postgresql":
        with ThreadPoolExecutor(1) as pool:
            stored = submit(pool, lambda: journal(execution.claim.turn))[0].result(timeout=5)
    else:
        stored = journal(execution.claim.turn)
    assert stored == [PROPOSAL, OPENING]


@contextmanager
def manual_transaction():
    transaction.set_autocommit(False)
    try:
        yield
    finally:
        transaction.rollback()
        transaction.set_autocommit(True)


@pytest.mark.parametrize("boundary", [transaction.atomic, manual_transaction])
def test_admission_requires_an_owned_autocommit_transaction(execution, boundary):
    with boundary():
        with pytest.raises(TurnStopped, match="invalid"):
            admit(execution)
        with pytest.raises(transaction.TransactionManagementError):
            AgentTurn.append_journal(execution.claim, JournalBatch(0, ()), opening="c1")
    assert not journal(execution.claim.turn)


def test_admission_needs_commit_evidence(execution):
    with patch.object(sessions, "close_old_connections") as close, drivers.drop_commit_callbacks():
        with pytest.raises(TurnStopped, match="uncertain"):
            admit(execution)
        close.assert_not_called()
    assert json.loads(execution.finish().journal.items[-1])["rawOutput"] == protocol.TOOL_NOT_APPLIED


@pytest.mark.parametrize("bad", ["c\x001", "c\ud8001", "", 12])
@pytest.mark.parametrize("field", ["toolCallId", "title"])
@pytest.mark.parametrize("opening", [False, True])
def test_original_identifiers_are_validated(execution, bad, field, opening):
    execution(PROPOSAL)
    update = {**PROPOSAL, field: bad}
    with pytest.raises(TurnStopped, match="invalid"):
        if opening:
            execution.open_call(update["toolCallId"], title=update["title"], raw_input=ARGS)
        else:
            execution(update)
    assert list(execution._calls) == ["c1"]
    assert not journal(execution.claim.turn)


@pytest.mark.parametrize(
    "items",
    [
        (),
        (OPENING,),
        ({**PROPOSAL, "title": "renamed"}, OPENING),
        (PROPOSAL, OPENING, RESULT),
        (PROPOSAL, {**OPENING, "kind": "read"}),
        (PROPOSAL, RESULT, OPENING),
        (PROPOSAL, OPENING, OPENING),
        ({**PROPOSAL, "status": "completed"}, OPENING),
    ],
)
def test_append_requires_a_matching_pending_proposal(execution, items):
    def append(*values):
        batch = JournalBatch(0, tuple(map(canonical_json, values)))
        return AgentTurn.append_journal(execution.claim, batch, opening="c1")

    assert append(*items) is JournalResult.INVALID
    assert not journal(execution.claim.turn)
    assert append(PROPOSAL, OPENING) is JournalResult.RUNNING
    assert append(PROPOSAL, OPENING) is JournalResult.INVALID
    assert journal(execution.claim.turn) == [PROPOSAL, OPENING]


@pytest.mark.parametrize(("before", "after"), [(1, True), (1, 1.0), ("ab", "a\0b")])
def test_arguments_are_compared_with_types(execution, before, after):
    handle = admit(execution, args={"x": before})
    with pytest.raises(TurnStopped, match="invalid"):
        send(execution, handle, args={"x": after})
    assert not handle.dispatched and execution.finish().journal is None


@pytest.mark.parametrize("cross", [None, "c1", "c2"])
def test_two_admitted_calls_with_identical_arguments_stay_distinct(execution, cross):
    first, second = admit(execution), admit(execution, "c2")
    if cross:
        with pytest.raises(TurnStopped, match="invalid"):
            send(execution, second if cross == "c1" else first, cross)
        assert not first.dispatched and not second.dispatched
    else:
        send(execution, second, "c2")
        send(execution, first)
        assert first.dispatched and second.dispatched


def test_dispatch_is_single_use(execution):
    handle = admit(execution)
    send(execution, handle)
    with pytest.raises(TurnStopped, match="invalid"):
        send(execution, handle)
    assert handle.dispatched and execution.finish().journal is None


@pytest.mark.parametrize("patches", [{"title": "other"}, {"rawInput": {}}, {"kind": "read"}, {"_meta": {"bad": 1}}])
def test_results_are_restricted(execution, patches):
    admit(execution)
    with pytest.raises(TurnStopped, match="invalid"):
        execution({**RESULT, **patches})


def test_sink_refuses_openings_through_emit(execution):
    execution(PROPOSAL)
    with pytest.raises(TurnStopped, match="invalid"):
        execution(OPENING)


@pytest.mark.parametrize(
    ("path", "state"),
    [
        ("proposal", "PROPOSED"),
        ("refused_open", "PROPOSED"),
        ("admit", "ADMITTED"),
        ("refused_dispatch", "PROPOSED"),
        ("foreign", "ADMITTED"),
        ("wrong_tool", "ADMITTED"),
        ("dispatch", "DISPATCHED"),
        ("busy", "SETTLED"),
        ("stop", "WITHDRAWN"),
        ("validation", "SETTLED"),
        ("internal", "SETTLED"),
        ("completion", "SETTLED"),
        ("proposed_success", "PROPOSED"),
        ("late", "SETTLED"),
        ("rejected", None),
    ],
)
def test_transition_table(execution, path, state):
    execution(PROPOSAL)
    execution(PROPOSAL)
    if path in ("refused_open", "rejected"):
        result = JournalResult.STOPPED if path == "refused_open" else JournalResult.DENIED
        with patch.object(AgentTurn, "append_journal", return_value=result), pytest.raises(TurnStopped):
            admit(execution)
    elif path == "validation":
        execution({**RESULT, "status": "failed"})
    elif path == "proposed_success":
        with pytest.raises(TurnStopped, match="invalid"):
            execution(RESULT)
    elif path != "proposal":
        handle = execution.open_call("c1", title="probe", raw_input=ARGS, internal=path == "internal")
        assert journal(execution.claim.turn) == [PROPOSAL, OPENING]
        if path == "refused_dispatch":
            execution._lose("stop")
            with pytest.raises(TurnStopped, match="stop"):
                send(execution, handle)
        elif path in ("foreign", "wrong_tool"):
            with pytest.raises(TurnStopped, match="invalid"):
                execution.dispatch(
                    handle if path == "wrong_tool" else None,
                    call_id="c1",
                    tool="other" if path == "wrong_tool" else "probe",
                    args=ARGS,
                )
        elif path == "internal":
            execution(RESULT)
        elif path != "admit":
            send(execution, handle)
            if path == "busy":
                error = OperationalError()
                error.__cause__ = LockNotAvailable()
                with (
                    patch("django.db.models.QuerySet.select_for_update", side_effect=error),
                    pytest.raises(ToolError, match="busy"),
                ):
                    execution.guard_mutation(admission=handle)
                assert execution._calls["c1"].state.name == "DISPATCHED"
                execution({**RESULT, "status": "failed", "rawOutput": protocol.TOOL_BUSY})
            elif path == "stop":
                execution._lose("stop")
                with pytest.raises(TurnStopped, match="stop"):
                    execution.guard_mutation(admission=handle)
            elif path in ("completion", "late"):
                execution(RESULT)
                if path == "late":
                    with pytest.raises(TurnStopped, match="invalid"):
                        execution(PROPOSAL)
    if state is None:
        assert not execution._calls
    else:
        assert execution._calls["c1"].state.name == state


@pytest.mark.parametrize("phase", ["open", "checkpoint", "dispatch", "guard"])
def test_loss_between_decision_and_transition_is_seen(execution, phase):
    def stop():
        with execution._lock:
            assert execution._lose_locked("stop")

    def decide(*_args):
        with ThreadPoolExecutor(1) as pool:
            pool.submit(stop).result(timeout=3)
        return True if phase == "guard" else None

    if phase in ("dispatch", "guard"):
        handle = admit(execution)
        if phase == "guard":
            send(execution, handle)
    target = (AgentTurn, "claim_is_live") if phase == "guard" else (execution, "_decide_fresh")
    with patch.object(*target, side_effect=decide), pytest.raises(TurnStopped, match="stop"):
        if phase == "open":
            admit(execution)
        elif phase == "checkpoint":
            execution.checkpoint()
        elif phase == "dispatch":
            send(execution, handle)
        else:
            with transaction.atomic():
                execution.guard_mutation(admission=handle)
    if phase != "checkpoint":
        assert execution._calls["c1"].state.name == ("WITHDRAWN" if phase == "guard" else "PROPOSED")


@pytest.mark.parametrize("after", [False, True])
def test_admission_flush_failure_keeps_a_recoverable_final_batch(execution, after):
    with (
        drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=after),
        pytest.raises(TurnStopped, match="uncertain"),
    ):
        admit(execution)
    finish = execution.finish()
    claim = execution.claim
    claim.turn.session.settle_turn(claim, stopped=finish.stopped, journal=finish.journal)
    assert journal(claim.turn) == [
        PROPOSAL,
        OPENING,
        {**RESULT, "status": "failed", "rawOutput": protocol.TOOL_NOT_APPLIED},
    ]


@pytest.mark.parametrize("action", ["open", "dispatch", "checkpoint", "guard"])
@pytest.mark.parametrize("ending", ["stop", "expired", "superseded"])
def test_fresh_decisions_refuse_stale_claims(session, action, ending):
    session.post("Fence")
    claim = drivers.claim(session)
    sink = sessions.TurnExecution(claim, started=monotonic())
    with actor_context(claim.principal):
        if action in ("dispatch", "guard"):
            handle = admit(sink)
            if action == "guard":
                send(sink, handle)
    if ending == "stop":
        session.stop_turns([claim.turn_id])
    elif ending == "expired":
        drivers.expire(claim.turn)
    else:
        drivers._stamp(claim.turn, claim_token=uuid4())
    with actor_context(claim.principal), pytest.raises(TurnStopped, match="stop" if ending == "stop" else "lost"):
        if action == "open":
            admit(sink)
        elif action == "dispatch":
            send(sink, handle)
        elif action == "guard":
            with transaction.atomic():
                sink.guard_mutation(admission=handle)
        else:
            sink.checkpoint()


@pytest.mark.parametrize("answer", [False, None, 1, ValueError("receiver failed"), True])
def test_governor_precedes_the_last_claim_read(session, answer):
    session.post("Bound", admission=models.AdmissionBinding(session.agent, 7, timezone.now() + timedelta(minutes=1)))
    with drivers.governor(True):
        claim = drivers.claim(session)
    sink = sessions.TurnExecution(claim, started=monotonic())

    def expire():
        drivers.expire(claim.turn)
        return True

    with (
        drivers.governor(expire if answer is True else answer) as calls,
        actor_context(claim.principal),
        pytest.raises(TurnStopped) as caught,
    ):
        sink.checkpoint()
    assert [call["lock"] for call in calls] == [False]
    assert caught.value.reason == (
        "lost" if answer is True else "uncertain" if isinstance(answer, Exception) else "revoked"
    )
    with pytest.raises(TurnStopped) as latched:
        sink.require_live()
    assert latched.value is caught.value


def test_live_q_is_shared(execution):
    with patch.object(AgentTurn, "live_q", wraps=AgentTurn.live_q) as predicate, drivers.governor(False) as calls:
        assert AgentTurn.claim_is_live(execution.claim)
        execution.checkpoint()
        assert predicate.call_count == 2 and not calls


def test_interrupted_bridge_is_left_to_expiry(session, runner, monkeypatch):
    monkeypatch.setattr(sessions, "RUNNER_EXIT_SECONDS", 0.05)
    turn = session.post("Worker interrupted")
    loop = asyncio.new_event_loop()
    release = asyncio.Event()

    def interrupted(active, running, emit):
        handle = admit(emit)
        send(emit, handle)
        second = admit(emit, "c2")

        async def attached():
            async with emit.runner(monotonic() + 30):
                entered.set()
                await release.wait()

        entered = asyncio.Event()
        task = loop.create_task(attached())
        loop.run_until_complete(asyncio.wait_for(entered.wait(), timeout=1))
        orphan.extend([emit, task, handle, second])
        raise TimeoutError

    orphan = []
    runner.during_turn = interrupted
    try:
        sessions.run_next_turn(session.pk)
        emit, task, handle, second = orphan
        turn.refresh_from_db()
        assert turn.status == TurnStatus.RUNNING
        for attempt in (
            lambda: admit(emit, "new"),
            lambda: send(emit, second, "c2"),
            lambda: emit.guard_mutation(admission=handle),
            emit.checkpoint,
            lambda: emit(RESULT),
        ):
            with pytest.raises(TurnStopped, match="lost"):
                attempt()
        release.set()
        loop.run_until_complete(task)
    finally:
        loop.close()
    drivers.expire(turn)
    assert drivers.sweep()["expired"] == 1
    turn.refresh_from_db()
    assert turn.status == TurnStatus.FAILED


def test_first_latched_cause_wins_at_settlement(session, runner):
    turn = session.post("Stop")

    def stop(active, running, emit):
        active.stop_turns([running.pk], actor=session.user)
        with pytest.raises(TurnStopped, match="stop"):
            admit(emit)
        raise TurnStopped("invalid")

    runner.during_turn = stop
    with patch.object(AgentSession, "settle_turn", autospec=True, side_effect=AgentSession.settle_turn) as settle:
        sessions.run_next_turn(session.pk)
    assert settle.call_args.kwargs["stopped"].reason == "stop"
    turn.refresh_from_db()
    assert turn.status == TurnStatus.CANCELED


def test_finalize_appends_closings_before_the_batch(execution, session):
    handle = admit(execution)
    send(execution, handle)
    execution({**PROPOSAL, "toolCallId": "c2"})
    session.stop_turns([execution.claim.turn_id], actor=session.user)
    with pytest.raises(TurnStopped, match="stop"), transaction.atomic():
        execution.guard_mutation(admission=handle)
    final = execution.finish()
    with pytest.raises(TurnStopped, match="lost"):
        execution.checkpoint()
    closings = list(map(json.loads, final.journal.items))[-2:]
    assert [item["toolCallId"] for item in closings] == ["c1", "c2"]
    assert all(item["rawOutput"] == protocol.TOOL_NOT_APPLIED for item in closings)


@pytest.mark.parametrize("latched", [False, True])
def test_finish_during_opening_flush_keeps_first_cause(execution, monkeypatch, latched):
    append = AgentTurn.append_journal

    def persist(claim, batch, *, opening=None):
        if latched:
            with pytest.raises(TurnStopped, match="invalid"):
                execution(OPENING)
        with pytest.raises(RuntimeError, match="race"):
            execution.finish(wait=0)
        final = execution.finish(wait=0)
        assert final.journal is None
        assert final.stopped.reason == ("invalid" if latched else "unsaved")
        return append(claim, batch, opening=opening)

    monkeypatch.setattr(AgentTurn, "append_journal", persist)
    with pytest.raises(TurnStopped, match="lost"):
        admit(execution)


def test_end_fences_new_work_before_freezing(execution):
    handle = admit(execution)
    execution.end()
    with pytest.raises(TurnStopped, match="lost"):
        send(execution, handle)
    with pytest.raises(TurnStopped, match="lost"):
        execution.checkpoint()
    assert execution.finish().stopped is None


def test_admitted_application_tool_cannot_complete_without_dispatch(execution):
    admit(execution)
    with pytest.raises(TurnStopped, match="invalid"):
        execution(RESULT)


@pytest.mark.parametrize(
    "event",
    [
        {"sessionUpdate": "tool_call\x00", "toolCallId\x00": "c", "title": "fetch_url", "status": "pending"},
        {"sessionUpdate": "tool_call_update\x00", "toolCallId\x00": "c", "status": "completed"},
        {"sessionUpdate\x00": "tool_call", "toolCallId\x00": "c", "status": "pending"},
        {"sessionUpdate": "agent_message_chunk\x00", "content": {}},
        {"sessionUpdate": "agent_message_chunk", "sessionUpdate\x00": "tool_call"},
        {"sessionUpdate": "agent_message_chunk", "status": "pending\x00"},
        {"sessionUpdate": "agent_message_chunk", "toolCallId\ud800": "c"},
        {1: "unstable"},
    ],
)
def test_storage_cannot_change_an_event_identity(execution, event):
    with pytest.raises(TurnStopped, match="invalid"):
        execution(event)
    assert execution.finish().journal is None
    assert not journal(execution.claim.turn)


@pytest.mark.parametrize("ending", ["failed", "canceled", "expired", "stopping", "legacy", "parked", "completed"])
def test_ended_turns_project_open_calls(session, ending):
    turn = session.post("Unconfirmed")
    raw = [PROPOSAL, OPENING, {**PROPOSAL, "toolCallId": "c2"}, {**RESULT, "status": None}]
    if ending in ("legacy", "parked"):
        drivers._stamp(
            turn, updates=raw, status=TurnStatus.FAILED if ending == "legacy" else TurnStatus.AWAITING_APPROVAL
        )
        if ending == "parked":
            session.cancel_turn(turn)
    else:
        claim = drivers.claim(session)
        drivers.append(claim, *raw)
        if ending in ("canceled", "stopping"):
            session.cancel_turn(turn)
        if ending in ("expired", "stopping"):
            drivers.expire(turn)
            drivers.sweep()
        else:
            session.settle_turn(claim, TurnOutcome(kind="completed" if ending == "completed" else "failed"))
    turn.refresh_from_db()
    assert journal(turn) == raw
    tail = turn.effective_updates()[len(raw) :]
    assert [item["toolCallId"] for item in tail] == ["c1", "c2"]
    assert all(item["status"] == "failed" for item in tail)
    assert tail[0]["_meta"] == {"angee/outcome": "unknown"}
    assert tail[1]["rawOutput"] == (
        protocol.TOOL_NOT_APPLIED if ending == "completed" else protocol.TOOL_RESULT_UNKNOWN
    )


@pytest.fixture
def unanswered(session):
    turn = session.post("Two calls")
    claim = drivers.claim(session)
    drivers.append(claim, *[item for name in ("c1", "c2") for item in drivers.tool_call_updates("probe", name)[:2]])
    session.settle_turn(claim, TurnOutcome(kind="completed", text="Answer"))
    turn.refresh_from_db()
    return turn


def test_tail_offsets_are_distinct_and_resumable(session, unanswered):
    updates = list(unanswered.public_updates(session.user))
    assert [pos for pos, _ in updates] == list(range(7))
    for start in range(8):
        assert list(unanswered.public_updates(session.user, after=start)) == updates[start:]
    for index in (0, 2):
        tail = updates[4 + index // 2][1]
        assert updates[index][1]["toolCallId"] == tail["toolCallId"]
        assert tail["_meta"] == {"angee/outcome": "unknown"} and "rawOutput" not in tail


@pytest.mark.parametrize("ending", ["failed", "completed", "canceled"])
@pytest.mark.parametrize("unknown", [True, False])
def test_advice_for_every_ending(session, ending, unknown):
    turn = session.post("Advice")
    drivers._stamp(turn, status=ending, updates=[PROPOSAL, OPENING] if unknown else [PROPOSAL, OPENING, RESULT])
    _, _, failure, notice = turn.acp_projection(session.user)
    assert (protocol.TURN_EFFECT_UNKNOWN_NOTE in (failure or "")) == (unknown and ending == "failed")
    assert notice == (protocol.TURN_EFFECT_UNKNOWN_NOTE if unknown and ending != "failed" else None)


def test_tool_calls_and_progress_are_effective(session, unanswered):
    assert unanswered.has_unknown_effects(unanswered.effective_updates(unanswered.updates))
    assert unanswered.tool_calls("probe")[0].field_meta == {"angee/outcome": "unknown"}
    assert unanswered.tool_progress(actor=session.user) == (("probe", "unknown"),) * 2


@pytest.mark.parametrize("deferred", [False, True])
def test_tool_calls_cannot_open_a_redacted_journal(unanswered, deferred):
    if deferred:
        unanswered = AgentTurn._base_manager.only("status").get(pk=unanswered.pk)
    else:
        unanswered.updates = None
    with CaptureQueriesContext(connection) as queries:
        assert unanswered.tool_calls() == ()
        assert unanswered.effective_updates() == []
        with pytest.raises(TypeError):
            unanswered.has_unknown_effects()
    assert not queries


@pytest.mark.parametrize("title", ["probe", None])
def test_historical_opening_counts_but_unsolicited_result_does_not(session, title):
    turn = session.post("Legacy")
    raw = [{**OPENING, "title": title}, {**RESULT, "toolCallId": "unsolicited"}]
    drivers._stamp(turn, status="completed", updates=raw)
    assert turn.tool_progress(actor=session.user) == ((title, "unknown"),)
    assert turn.has_unknown_effects(turn.effective_updates())
    if title:
        assert turn.tool_calls()[0].field_meta == {"angee/outcome": "unknown"}
    else:
        assert turn.tool_calls() == turn.tool_calls("Tool") == ()
    assert turn.acp_projection(session.user)[3] == protocol.TURN_EFFECT_UNKNOWN_NOTE
    assert journal(turn) == raw


def test_specialist_result_carries_the_notice(session, unanswered):
    page = unanswered.public_result(session.user, offset=0, reference_offset=0)
    assert page.notice == protocol.TURN_EFFECT_UNKNOWN_NOTE and page.text == "Answer"


@pytest.fixture
def published_fields():
    metadata = json.loads(artifact_path(publishing.PUBLISHERS_ARTIFACT).read_text())
    return metadata["agents.agentturn"]


def test_publishers_manifest_omits_updates(published_fields):
    assert "updates" not in published_fields


@pytest.fixture
def changes(monkeypatch, published_fields):
    installed = publishing.change_feed(AgentTurn) is AgentTurn
    if not installed:
        publishing.connect_publishers(AgentTurn, readable_fields=published_fields)
    events = []

    def capture(group, message, *, deadline=None):
        if message["model"] == AgentTurn._meta.label:
            events.append(ChangePayload.from_mapping(message))

    monkeypatch.setattr(publishing, "broadcast_group", capture)
    try:
        yield events
    finally:
        if not installed:
            publishing.disconnect_publishers(AgentTurn)


def test_change_payload_carries_no_journal(session, changes):
    session.post("Flush")
    drivers.append(drivers.claim(session), PROPOSAL, OPENING)
    assert "updates" in changes[-1].changed_fields
    assert "updates" not in changes[-1].changed_values


def test_status_only_expiry_prompts_a_refetch_that_sees_the_tail(session, changes):
    viewer = create_user("viewer")
    session.grant_record_access("viewer", viewer)
    turn = session.post("Expiry")
    drivers.append(drivers.claim(session), PROPOSAL, OPENING)
    drivers.expire(turn)
    drivers.sweep()
    assert "status" in changes[-1].changed_fields
    assert "updates" not in changes[-1].changed_fields and "updates" not in changes[-1].changed_values
    schema = console_schema()
    query = "{ agent_turns { updates } }"
    with CaptureQueriesContext(connection) as queries:
        row = result_data(execute_schema(schema, query, user=session.user))["agent_turns"][0]
    assert row["updates"][-1]["_meta"] == {"angee/outcome": "unknown"}
    reads = [q["sql"] for q in queries if f'FROM "{AgentTurn._meta.db_table}"' in q["sql"] and '"updates"' in q["sql"]]
    assert len(reads) == 1 and '"status"' in statement_body(reads[0]).split(" FROM ")[0]
    assert result_data(execute_schema(schema, query, user=viewer))["agent_turns"][0]["updates"] in (None, [])
