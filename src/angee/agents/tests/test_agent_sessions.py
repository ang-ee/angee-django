"""Agent-owned chat execution: one queued turn per task, with explicit Stop."""

from __future__ import annotations

import asyncio
import json
import time
from contextvars import Context
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models.deletion import Collector
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import actor_context, current_actor, system_context
from rebac.models import PermissionAuditEvent

from angee.agents import protocol, provisioning, sessions
from angee.agents.models import (
    ACTIVE_TURN_DELETE_MESSAGE,
    AdmissionBinding,
    JournalBatch,
    JournalResult,
    RuntimeStatus,
    SessionStatus,
    SettleResult,
    TurnClaim,
    TurnStatus,
)
from angee.agents.runners import SessionUpdateSink, TurnOutcome, TurnStopped
from angee.agents.tasks import run_session
from angee.agents.testing import drivers
from angee.agents.testing.drivers import FakeRunner, tool_call_updates
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.agents.testing.drivers import update_chunk as _chunk
from angee.base.exceptions import TransitionNotAllowed
from angee.base.serialization import canonical_json
from angee.base.testing.queries import statement_startswith
from angee.base.testing.signals import observe
from angee.graphql.publishing import connect_publishers, disconnect_publishers
from angee.iam.testing import create_platform_admin
from angee.jobs.testing import capture_task_sends
from angee.provenance.context import changeset_model
from angee.provenance.contrib.angee.exceptions import CreationKeyConflict

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")


def test_deleted_creator_leaves_the_shared_transcript_readable(session: AgentSession) -> None:
    viewer = get_user_model().objects.create_user(username="retained-session-viewer")
    session.grant_record_access("viewer", viewer)
    turn = session.post("A retained prompt")
    creator = session.user
    with actor_context(viewer), system_context(reason="tests.agent_session.delete_creator"):
        creator.delete()
    with actor_context(viewer):
        remaining = AgentSession.objects.get(pk=session.pk)
        assert remaining.user_id is None
        retained_turn = remaining.turns.get(pk=turn.pk)
        assert retained_turn.created_by_id is None
        assert retained_turn.prompt == "A retained prompt"


@pytest.mark.django_db(transaction=True)
def test_turns_drain_in_order_one_per_task(
    session: AgentSession,
    runner: FakeRunner,
    capture_tasks: list[Any],
) -> None:
    first = session.post("First question")
    second = session.post("Second question")
    session.refresh_from_db()
    assert session.title == "First question"
    assert session.context == {"kind": "record", "type": "agents/agent", "sqid": str(session.agent.sqid)}
    assert (first.index, second.index) == (1, 2)
    capture_tasks.clear()

    run_session.run(session.pk)

    first.refresh_from_db()
    second.refresh_from_db()
    session.refresh_from_db()
    assert first.status == TurnStatus.COMPLETED
    assert first.text == "Reply"
    assert first.updates == [_chunk("Reply")]
    assert first.usage == {"requests": 1, "tokens": 3}
    assert second.status == TurnStatus.PENDING
    assert runner.prompts == ["First question"]
    assert session.replay_state == [{"reply": "retained"}]
    assert [name for name, _options in capture_tasks] == ["agents.run_session"]

    run_session.run(session.pk)

    second.refresh_from_db()
    session.refresh_from_db()
    assert second.status == TurnStatus.COMPLETED
    assert session.status == SessionStatus.IDLE
    assert session.usage == {"requests": 2, "tokens": 6}
    assert runner.prompts == ["First question", "Second question"]
    assert runner.history == [[], [{"reply": "retained"}]]


@pytest.mark.django_db(transaction=True)
def test_keyed_post_records_one_turn_and_replays_it(session: AgentSession) -> None:
    view = {"kind": "list", "type": "agents/agent"}
    first = session.post("Once", context=view, idempotency_key=" draft ")
    receipt = changeset_model()._base_manager.get(scope=f"agents.prompt:{session.user_id}:{session.pk}", key=" draft ")
    assert receipt.created_row == first
    with CaptureQueriesContext(connection) as queries, capture_task_sends() as sent:
        replay = session.post("Once", context=view, actor=session.user, idempotency_key=" draft ")
    assert not sent
    # The unique receipt claim attempts an INSERT inside a rolled-back savepoint.
    # REBAC also audits the privileged lookup. Neither writes the session queue.
    claim_inserts = tuple(
        f'INSERT INTO "{model._meta.db_table}" ' for model in (changeset_model(), PermissionAuditEvent)
    )
    writes = [q["sql"] for q in queries if statement_startswith(q["sql"], ("INSERT", "UPDATE", "DELETE"))]
    assert not [sql for sql in writes if not statement_startswith(sql, claim_inserts)]
    assert changeset_model()._base_manager.get(scope=receipt.scope, key=receipt.key) == receipt
    assert replay.pk == first.pk
    assert session.turns.get() == first


@pytest.mark.parametrize("changed", ["text", "context", "output_schema"])
def test_keyed_post_reuse_in_the_same_scope(session: AgentSession, changed: str) -> None:
    first = session.post("Original", idempotency_key="draft")
    with pytest.raises(CreationKeyConflict):
        session.post(
            "Edited" if changed == "text" else "Original",
            context={"kind": "list", "type": "agents/agent"} if changed == "context" else {},
            output_schema={"type": "object"} if changed == "output_schema" else None,
            idempotency_key="draft",
        )
    assert session.turns.get() == first


def test_rolled_back_keyed_post_releases_its_key(session: AgentSession) -> None:
    with transaction.atomic():
        session.close()
        with pytest.raises(ValidationError, match="closed"):
            session.post("Refused", idempotency_key="draft")
        transaction.set_rollback(True)
    session.refresh_from_db()
    with pytest.raises(RuntimeError, match="rollback"), transaction.atomic():
        session.post("Rolled back", idempotency_key="draft")
        raise RuntimeError("rollback")
    assert not session.turns.exists()
    fresh = session.post("Committed", idempotency_key="draft")
    assert session.turns.get() == fresh
    assert fresh.index == 1


def test_keyed_post_scope_is_user_and_session(session: AgentSession) -> None:
    commenter = get_user_model().objects.create_user(username="second-poster")
    session.grant_record_access("commenter", commenter)
    other = AgentSession.objects.start(session.agent, user=session.user, context={})
    first = session.post("Once", idempotency_key="draft")
    second = other.post("Once", idempotency_key="draft")
    third = session.post("Once", actor=commenter, idempotency_key="draft")
    assert len({first.pk, second.pk, third.pk}) == 3
    assert third.created_by_id == commenter.pk
    assert session.post("Once", actor=commenter, idempotency_key="draft") == third


def test_keyed_replay_rechecks_the_author(session: AgentSession) -> None:
    commenter = get_user_model().objects.create_user(username="former-poster")
    session.grant_record_access("commenter", commenter)
    turn = session.post("Private", actor=commenter, idempotency_key="draft")
    session.revoke_record_access("commenter", commenter)
    with pytest.raises(PermissionDenied):
        session.post("Private", actor=commenter, idempotency_key="draft")
    session.grant_record_access("commenter", commenter)
    session.cancel_turn(turn)
    AgentTurn.objects.get(pk=turn.pk).delete()
    with pytest.raises(ValidationError, match="The submitted message is unavailable"):
        session.post("Private", actor=commenter, idempotency_key="draft")
    assert not session.turns.exists()


def test_keyed_post_refuses_workflow_admission_and_non_users(session: AgentSession) -> None:
    admission = AdmissionBinding(governor=session, generation=1, deadline=timezone.now())
    with pytest.raises(ValueError):
        session.post("Bound", admission=admission, idempotency_key="draft")
    with pytest.raises(PermissionDenied):
        session.post("No user", actor=session.agent, idempotency_key="draft")
    assert not session.turns.exists()


def test_post_retains_each_messages_context_without_inheriting_the_session(session: AgentSession) -> None:
    context = {"kind": "list", "type": "agents/agent", "params": {"search": "First view"}}
    first = session.post("First", context=context, actor=session.user)
    second = session.post("Second")
    context["kind"] = "record"
    first.refresh_from_db()
    second.refresh_from_db()
    session.refresh_from_db()
    assert first.context == {"kind": "list", "type": "agents/agent"}
    assert second.context == {}
    assert first.created_by_id == second.created_by_id == session.user_id
    assert session.context == {"kind": "record", "type": "agents/agent", "sqid": str(session.agent.sqid)}
    assert (first.prompt, second.prompt) == ("First", "Second")
    assert session.title == "First"


def test_a_turn_inherits_the_view_its_conversation_last_attached(session: AgentSession) -> None:
    """A prompt without a view takes the latest earlier one; a newer attachment replaces it."""

    agents_view = {"kind": "list", "type": "agents/agent"}
    record_view = {"kind": "record", "type": "agents/agent", "sqid": str(session.agent.sqid)}
    unattached = session.post("Before any view", actor=session.user)
    first = session.post("First", context=agents_view, actor=session.user)
    inherited = session.post("Second", actor=session.user)
    replaced = session.post("Third", context=record_view, actor=session.user)
    latest = session.post("Fourth", actor=session.user)

    assert unattached.view_in_effect() == {}
    assert first.view_in_effect() == inherited.view_in_effect() == agents_view
    assert replaced.view_in_effect() == latest.view_in_effect() == record_view
    assert inherited.context == {}


def test_admin_post_retains_the_poster_instead_of_the_session_user(session: AgentSession) -> None:
    """The post permission's admin arm admits a poster distinct from the session's user."""

    admin = create_platform_admin("session-post-admin")
    turn = session.post("Posted by an admin", actor=admin)
    turn.refresh_from_db()
    assert admin.pk != session.user_id
    assert turn.created_by_id == admin.pk


@pytest.mark.parametrize("context", [None, [], ["pair", "value"], "text", 42, False])
def test_post_refuses_non_object_context_before_insertion(
    session: AgentSession,
    capture_tasks: list[Any],
    context: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    capture_tasks.clear()
    with django_capture_on_commit_callbacks(execute=True), pytest.raises(ValidationError) as refused:
        session.post("Refused", context=context)
    assert refused.value.message_dict == {"context": ["Message context must be an object."]}
    assert not session.turns.exists()
    session.refresh_from_db()
    assert session.title == ""
    assert capture_tasks == []


@pytest.mark.django_db(transaction=True)
def test_post_during_execution_preserves_the_running_turn(session: AgentSession, runner: FakeRunner) -> None:
    first = session.post("First")
    posted: list[Any] = []

    def post_while_running(active: Any, turn: Any, emit: SessionUpdateSink) -> None:
        emit(_chunk("Partial"))
        with actor_context(session.user):
            posted.append(session.post("Arrived while running"))
            run_session.run(session.pk)
            turn.refresh_from_db()
            assert turn.status == TurnStatus.RUNNING
            assert posted[0].status == TurnStatus.PENDING

    runner.during_turn = post_while_running
    run_session.run(session.pk)
    first.refresh_from_db()
    assert first.updates == [_chunk("Partial")]
    assert runner.prompts == ["First"]

    runner.during_turn = None
    run_session.run(session.pk)
    posted[0].refresh_from_db()
    assert posted[0].status == TurnStatus.COMPLETED
    assert runner.prompts == ["First", "Arrived while running"]


@pytest.mark.django_db(transaction=True)
def test_running_turn_is_never_reclaimed(session: AgentSession, runner: FakeRunner) -> None:
    first = session.post("First")
    second = session.post("Second")
    claimed = drivers.claim(session)
    assert claimed.turn_id == first.pk
    assert drivers.append(claimed, _chunk("Retain this")) is JournalResult.RUNNING

    assert session.claim_turn() is None
    run_session.run(session.pk)

    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == TurnStatus.RUNNING
    assert first.updates == [_chunk("Retain this")]
    assert second.status == TurnStatus.PENDING
    assert runner.prompts == []


def test_stale_turn_delete_refuses_a_claim_by_another_session_instance(session: AgentSession) -> None:
    stale = session.post("Claim before deletion")
    claimed = AgentSession.objects.get(pk=session.pk).claim_turn()
    assert claimed is not None and claimed.turn_id == stale.pk
    assert stale.status == TurnStatus.PENDING
    with pytest.raises(ValidationError) as refused:
        stale.delete()
    assert refused.value.messages == [ACTIVE_TURN_DELETE_MESSAGE]
    stale.refresh_from_db()
    assert stale.status == TurnStatus.RUNNING


@pytest.mark.django_db(transaction=True)
def test_session_delete_refuses_a_turn_claimed_after_collection(session: AgentSession) -> None:
    """A collected pending turn may become active before the session delete guard runs."""

    pending = session.post("Claim after collection")
    target = AgentSession.objects.with_action("delete").get(pk=session.pk)
    assert target.turns.filter(pk=pending.pk).exists()
    collector = Collector(using=connection.alias, origin=target)
    collector.collect([target])
    claimed = AgentSession.system_queryset().get(pk=session.pk).claim_turn()
    assert claimed is not None and claimed.turn_id == pending.pk
    with pytest.raises(ValidationError) as refused:
        collector.delete()
    assert refused.value.messages == [ACTIVE_TURN_DELETE_MESSAGE]
    with system_context(reason="test.agents.hidden_claim.verify"):
        assert AgentSession.objects.filter(pk=session.pk).exists()
        assert AgentTurn.objects.filter(pk=pending.pk, status=TurnStatus.RUNNING).exists()


@pytest.mark.django_db(transaction=True)
def test_stopped_runner_acknowledges_with_batch_and_usage(
    session: AgentSession,
    runner: FakeRunner,
    capture_tasks: list[Any],
) -> None:
    first = session.post("Stop me")
    pending = session.post("Next")
    claim = drivers.claim(session)
    capture_tasks.clear()

    session.cancel_turn(first)

    first.refresh_from_db()
    session.refresh_from_db()
    assert first.status == TurnStatus.STOPPING
    assert session.status == SessionStatus.RUNNING and not capture_tasks
    last = _chunk("Before observing Stop")
    result = session.settle_turn(
        claim,
        TurnOutcome(kind="completed", text="Too late", replay_state=["discard"], usage={"tokens": 9}),
        journal=JournalBatch(0, (canonical_json(last),)),
    )
    assert result is SettleResult.ACKNOWLEDGED
    assert len(capture_tasks) == 1
    first.refresh_from_db()
    session.refresh_from_db()
    assert first.status == TurnStatus.CANCELED
    assert first.text == "" and first.updates == [last] and first.usage == {"tokens": 9}
    assert session.replay_state == [] and session.usage == first.usage
    assert capture_tasks[0][1]["kwargs"] == {"session_id": session.pk, "turn_id": pending.pk}

    run_session.run(**capture_tasks[0][1]["kwargs"])
    pending.refresh_from_db()
    assert pending.status == TurnStatus.COMPLETED
    assert runner.prompts == ["Next"]


def test_cancel_pending_turn_leaves_active_turn_running(session: AgentSession) -> None:
    active = session.post("Active")
    pending = session.post("Cancel pending")
    session.claim_turn()
    session.cancel_turn(pending)
    active.refresh_from_db()
    session.refresh_from_db()
    assert active.status == TurnStatus.RUNNING
    assert session.status == SessionStatus.RUNNING


def test_stale_claim_cannot_settle_a_later_running_turn(session: AgentSession) -> None:
    stopped = session.post("Old turn")
    next_turn = session.post("Next turn")
    old_claim = drivers.claim(session)
    session.cancel_turn(stopped)
    assert session.claim_turn() is None
    assert session.settle_turn(old_claim) is SettleResult.ACKNOWLEDGED
    claimed = session.claim_turn()
    assert claimed is not None and claimed.turn_id == next_turn.pk

    failure = TurnOutcome(kind="failed", error="Old provider failure", usage={"tokens": 9})
    assert session.settle_turn(old_claim, failure) is SettleResult.REFUSED

    session.refresh_from_db()
    next_turn.refresh_from_db()
    assert session.status == SessionStatus.RUNNING
    assert next_turn.status == TurnStatus.RUNNING
    assert session.last_error == "" and session.usage == {}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("close", [False, True])
def test_stop_or_close_keeps_emitted_updates_and_ends_the_stream_at_its_next_flush(
    session: AgentSession,
    runner: FakeRunner,
    close: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [time.monotonic()]
    monkeypatch.setattr("angee.agents.sessions.monotonic", lambda: clock[0])
    turn = session.post("Streaming")
    after_stop: list[str] = []

    def stop_while_streaming(active: Any, running: Any, emit: SessionUpdateSink) -> None:
        emit(_chunk("Before stop"))
        with actor_context(session.user):
            if close:
                session.close()
            else:
                session.cancel_turn(running)
        running.refresh_from_db()
        assert running.status == TurnStatus.STOPPING
        clock[0] += 1
        emit(_chunk("Before observing stop"))
        after_stop.append("runner continued")

    runner.during_turn = stop_while_streaming
    run_session.run(session.pk)

    turn.refresh_from_db()
    session.refresh_from_db()
    assert after_stop == []
    assert turn.usage == session.usage == runner.outcome.usage
    assert turn.status == TurnStatus.CANCELED
    assert turn.error == ""
    assert turn.updates == [_chunk("Before stop"), _chunk("Before observing stop")]
    assert session.status == (SessionStatus.CLOSED if close else SessionStatus.IDLE)


@pytest.mark.django_db(transaction=True)
def test_close_cancels_open_turns_and_refuses_future_posts(
    session: AgentSession,
    runner: FakeRunner,
    capture_tasks: list[Any],
) -> None:
    first = session.post("Active")
    pending = session.post("Pending")
    claim = drivers.claim(session)
    capture_tasks.clear()
    session.close()
    session.close()

    first.refresh_from_db()
    pending.refresh_from_db()
    session.refresh_from_db()
    assert session.status == SessionStatus.CLOSED
    assert first.status == TurnStatus.STOPPING and pending.status == TurnStatus.CANCELED
    assert session.settle_turn(claim) is SettleResult.ACKNOWLEDGED
    assert session.status == SessionStatus.CLOSED
    assert capture_tasks == []
    with pytest.raises(ValidationError, match="[Cc]losed"):
        session.post("Refused")
    run_session.run(session.pk)
    assert runner.prompts == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "error",
    [TimeoutError(), SoftTimeLimitExceeded(), RuntimeError("Provider unavailable"), asyncio.CancelledError()],
)
def test_runtime_failure_is_retained_and_session_remains_usable(
    session: AgentSession,
    runner: FakeRunner,
    error: BaseException,
) -> None:
    first = session.post("Fail once")
    runner.error = error
    run_session.run(session.pk)

    first.refresh_from_db()
    session.refresh_from_db()
    assert first.status == TurnStatus.FAILED
    assert first.error
    assert session.status == SessionStatus.ERROR
    assert session.last_error == first.error
    assert first.updates == [_chunk("Reply")]

    runner.error = None
    second = session.post("Try a new message")
    run_session.run(session.pk)
    second.refresh_from_db()
    session.refresh_from_db()
    assert second.status == TurnStatus.COMPLETED
    assert session.status == SessionStatus.IDLE and session.last_error == ""
    assert runner.prompts == ["Fail once", "Try a new message"]


@pytest.mark.django_db(transaction=True)
def test_missing_model_is_a_failed_turn(session: AgentSession) -> None:
    turn = session.post("No configured model")
    run_session.run(session.pk)
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.FAILED
    assert turn.error == "Agent runtime failed."
    assert session.status == SessionStatus.ERROR
    assert session.post("Another message").status == TurnStatus.PENDING


@pytest.mark.django_db(transaction=True)
def test_missing_agent_principal_is_a_failed_turn(session: AgentSession, runner: FakeRunner) -> None:
    turn = session.post("No service user")
    with system_context(reason="test missing service principal"):
        Agent.objects.filter(pk=session.agent_id).update(user=None)

    run_session.run(session.pk)

    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.FAILED
    assert turn.error == "Agent runtime failed."
    assert session.status == SessionStatus.ERROR
    assert runner.prompts == []


@pytest.mark.django_db(transaction=True)
def test_tool_approval_outcome_fails_readably(session: AgentSession, runner: FakeRunner) -> None:
    session.post("Before approval")
    run_session.run(session.pk)
    session.refresh_from_db()
    prior_replay = session.replay_state
    completed = runner.outcome
    turn = session.post("Needs approval")
    runner.outcome = TurnOutcome(
        kind="needs_approval",
        approval_requests=[{"tool_call_id": "call-1", "name": "read_document", "args": {}}],
        replay_state=[{"deferred": "call-1"}],
        usage={"requests": 1},
    )
    run_session.run(session.pk)
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.FAILED
    assert turn.error == "Tool approvals are not available yet."
    assert session.status == SessionStatus.ERROR
    assert session.usage == {"requests": 2, "tokens": 3}
    assert session.replay_state == prior_replay
    runner.outcome = completed
    continued = session.post("Continue")
    run_session.run(session.pk)
    continued.refresh_from_db()
    assert continued.status == TurnStatus.COMPLETED


def test_append_journal_publishes_and_keeps_the_final_stopped_batch(session: AgentSession) -> None:
    turn = session.post("Stream")
    claim = drivers.claim(session)
    already_wired = disconnect_publishers(AgentTurn)
    connect_publishers(AgentTurn, readable_fields=("updates", "status"))
    try:
        with observe(AgentTurn) as published:
            assert drivers.append(claim, _chunk("First"), _chunk(" second")) is JournalResult.RUNNING
        assert len(published) == 1
        turn.refresh_from_db()
        assert turn.updates == [_chunk("First"), _chunk(" second")]
        session.cancel_turn(turn)
        with observe(AgentTurn) as published:
            assert drivers.append(claim, _chunk("Before observing stop")) is JournalResult.STOPPED
        assert len(published) == 1
        turn.refresh_from_db()
        assert turn.status == TurnStatus.STOPPING
        assert turn.updates == [_chunk("First"), _chunk(" second"), _chunk("Before observing stop")]
        assert session.settle_turn(claim) is SettleResult.ACKNOWLEDGED
    finally:
        disconnect_publishers(AgentTurn)
        if already_wired:
            connect_publishers(AgentTurn)


@pytest.mark.django_db(transaction=True)
def test_broker_failure_on_post_keeps_the_turn_and_repair_sends_it(session, runner, capture_tasks) -> None:
    with capture_task_sends(error=RuntimeError("Broker unavailable")):
        session.post("Committed before failed send")
    first = session.turns.get(index=1)
    assert first.status == TurnStatus.PENDING

    session.post("Next message")
    assert capture_tasks == []
    drivers.age_dispatch(first)
    assert drivers.sweep()["sent"] == 1
    run_session.run(**capture_tasks[0][1]["kwargs"])
    first.refresh_from_db()
    assert first.status == TurnStatus.COMPLETED
    assert runner.prompts == ["Committed before failed send"]


@pytest.mark.parametrize("other_status", ["running", "stopping", "awaiting_approval"])
def test_database_allows_only_one_active_turn(session: AgentSession, other_status: str) -> None:
    session.post("Active")
    pending = session.post("Also active")
    session.claim_turn()
    name = "uniq_agents_turn_active_session" if connection.vendor == "postgresql" else "agents_agentturn.session_id"
    with pytest.raises(IntegrityError, match=name), transaction.atomic():
        if other_status == TurnStatus.AWAITING_APPROVAL:
            drivers.make_parked(pending)
        else:
            drivers.make_claimed_row(pending, other_status)


@pytest.mark.parametrize("close", [False, True])
def test_legacy_awaiting_approval_is_released_only_by_stop_or_close(session: AgentSession, close: bool) -> None:
    turn = session.post("Legacy approval")
    drivers.make_parked(drivers.claim(session).turn)
    with system_context(reason="fixtures.load"):
        session.refresh_from_db()
        session.mark_awaiting_approval()
    assert session.claim_turn() is None
    with pytest.raises(ValidationError, match="approval"):
        session.post("Blocked while awaiting")
    if close:
        session.close()
    else:
        session.cancel_turn(turn)
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.CANCELED
    assert session.status == (SessionStatus.CLOSED if close else SessionStatus.IDLE)


def test_start_requires_call_and_post_requires_session_contribution(session: AgentSession) -> None:
    stranger = get_user_model().objects.create_user(username="session-stranger")
    with actor_context(stranger), pytest.raises(PermissionDenied):
        AgentSession.objects.start(session.agent, user=stranger, context={})
    with pytest.raises(PermissionDenied):
        session.post("Forbidden", actor=stranger)
    with system_context(reason="test transferred agent owner"):
        agent = Agent.objects.get(pk=session.agent_id)
        agent.owner = stranger
        agent.save(update_fields=["owner"])
    assert session.post("The session contributor retains participation").created_by_id == session.user_id


def test_stop_and_close_check_the_explicit_actor_for_bound_instances(session: AgentSession) -> None:
    turn = session.post("User's turn")
    session.claim_turn()
    stranger = get_user_model().objects.create_user(username="stop-stranger")

    with pytest.raises(PermissionDenied):
        session.cancel_turn(turn, actor=stranger)
    with pytest.raises(PermissionDenied):
        session.close(actor=stranger)

    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.RUNNING
    assert session.status == SessionStatus.RUNNING


@pytest.mark.parametrize(
    ("runtime_class", "runtime_status"),
    [("none", RuntimeStatus.RUNNING), ("pydantic", RuntimeStatus.STOPPED)],
)
def test_start_requires_an_available_in_process_runtime(
    session: AgentSession,
    runtime_class: str,
    runtime_status: str,
) -> None:
    with system_context(reason="test unavailable agent"):
        agent = Agent.objects.get(pk=session.agent_id)
        agent.runtime_class = runtime_class
        agent.runtime_status = runtime_status
        agent.save(update_fields=["runtime_class", "runtime_status"])
    with pytest.raises(ValidationError):
        AgentSession.objects.start(agent, user=session.user, context={})


def test_deprovision_closes_sessions(session: AgentSession) -> None:
    turn = session.post("Open during deprovision")
    session.claim_turn()
    assert provisioning.deprovision_agent(session.agent) == "Deprovisioned."
    session.refresh_from_db()
    turn.refresh_from_db()
    session.agent.refresh_from_db()
    assert session.status == SessionStatus.CLOSED
    assert turn.status == TurnStatus.STOPPING


def test_start_refuses_an_agent_fetched_before_deprovisioning(session: AgentSession) -> None:
    """A stale ready instance cannot open a session after teardown closed them."""

    stale_agent = Agent.objects.get(pk=session.agent_id)
    assert provisioning.deprovision_agent(stale_agent) == "Deprovisioned."
    assert stale_agent.can_chat

    with pytest.raises(ValidationError, match="Agent is not running"):
        AgentSession.objects.start(stale_agent, user=session.user, context={})

    session.refresh_from_db()
    assert session.status == SessionStatus.CLOSED
    assert AgentSession.objects.filter(agent=stale_agent).count() == 1


def test_provisioning_refuses_an_unsaved_agent() -> None:
    """Verbs take a saved agent; an unsaved row is refused before any lock or daemon call."""

    with pytest.raises(provisioning.ProvisioningError, match="saved agent"):
        provisioning.deprovision_agent(Agent(name="Unsaved agent"))


@pytest.fixture
def journal(session, monkeypatch, transactional_db):
    monkeypatch.setattr(sessions, "monotonic", lambda: 0)
    monkeypatch.setattr(sessions, "TURN_BATCH_MAX_BYTES", 1024)
    session.post("Progress")
    claim = drivers.claim(session)
    with actor_context(claim.principal):
        yield sessions.TurnExecution(claim, started=0)


@pytest.mark.parametrize("failed", [False, True])
def test_results_flush_immediately_but_text_and_thought_wait_one_second(journal, monkeypatch, caplog, failed):
    caplog.set_level("INFO", logger=sessions.journal_logger.name)
    call = tool_call_updates("read", "a", failed=failed)
    drivers.emit_all(journal, call)
    turn = journal.claim.turn
    turn.refresh_from_db()
    assert turn.updates == call
    monkeypatch.setattr(sessions, "monotonic", lambda: 0.99)
    journal(_chunk("thought", thought=True))
    turn.refresh_from_db()
    assert turn.updates == call
    monkeypatch.setattr(sessions, "monotonic", lambda: 1)
    journal(_chunk("answer"))
    turn.refresh_from_db()
    assert turn.updates == [*call, _chunk("thought", thought=True), _chunk("answer")]
    assert [r.items for r in caplog.records if r.message == "Agent turn journal flush"] == [2, 1, 2]


def test_result_joining_a_running_flush_is_saved_by_that_owner(journal, monkeypatch):
    calls = [tool_call_updates("read", str(i), output="x" * 650) for i in range(2)]
    for call in calls:
        drivers.emit_all(journal, call[:2])
    append = AgentTurn.append_journal
    batches = []

    def persist(claim, batch, *, opening):
        batches.append(batch)
        if len(batches) == 1:
            for call in calls:
                journal(call[-1])
        return append(claim, batch, opening=opening)

    monkeypatch.setattr(sessions, "monotonic", lambda: 1)
    with patch.object(AgentTurn, "append_journal", persist):
        journal(_chunk("tick"))
    assert [len(batch.items) for batch in batches] == [1, 1, 1]
    turn = journal.claim.turn
    turn.refresh_from_db()
    assert turn.updates[-3:] == [_chunk("tick"), *(call[-1] for call in calls)]


def test_capacity_deferred_result_is_saved_before_ownership_ends(journal):
    call = tool_call_updates("read", "a", output="x" * 650)
    progress = _chunk("p" * 650)
    drivers.emit_all(journal, [*call[:2], progress])
    with patch.object(AgentTurn, "append_journal", wraps=AgentTurn.append_journal) as append:
        journal(call[-1])
    assert [len(c.args[1].items) for c in append.call_args_list] == [1, 1]
    turn = journal.claim.turn
    turn.refresh_from_db()
    assert turn.updates == [*call[:2], progress, call[-1]]


def test_transient_failure_does_not_loop_and_keeps_the_fence(journal):
    call = tool_call_updates("read", "a")
    drivers.emit_all(journal, call[:2])
    handle = journal.open_call("b", title="read", raw_input={})
    with drivers.fail_once(AgentTurn, "append_journal", OperationalError, after=True):
        journal(call[-1])
    with pytest.raises(TurnStopped, match="uncertain"):
        journal.dispatch(handle, call_id="b", tool="read", args={})
    assert not handle.dispatched
    assert json.loads(journal.finish().journal.items[0]) == call[-1]


@pytest.mark.parametrize("chunk_size", [1, 120])
def test_failed_result_backs_off_until_the_next_interval(journal, monkeypatch, chunk_size):
    monkeypatch.setattr(sessions, "TURN_BATCH_MAX_BYTES", 2048)
    call = tool_call_updates("read", "a", output="confirmed")
    drivers.emit_all(journal, call[:2])
    chunks = [_chunk(str(i) * chunk_size, thought=bool(i % 2)) for i in range(10)]
    with patch.object(AgentTurn, "append_journal", side_effect=OperationalError) as failed:
        journal(call[-1])
        monkeypatch.setattr(sessions, "monotonic", lambda: 0.99)
        drivers.emit_all(journal, chunks)
        assert failed.call_count == 1

    monkeypatch.setattr(sessions, "monotonic", lambda: 1)
    with patch.object(AgentTurn, "append_journal", wraps=AgentTurn.append_journal) as retry:
        journal(_chunk("retry"))
        journal(_chunk("later"))
        assert retry.call_count == 1
    turn = journal.claim.turn
    turn.refresh_from_db()
    assert turn.updates[:3] == call
    tail = journal.finish().journal
    assert turn.updates[3:] + [json.loads(item) for item in tail.items] == [*chunks, _chunk("retry"), _chunk("later")]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("lost_ack", [False, True])
def test_failed_drain_after_opening_refuses_dispatch_and_settles(session, runner, capture_tasks, lost_ack):
    first = tool_call_updates("read", "a", output="confirmed")
    second = tool_call_updates("read", "b", output=protocol.TOOL_NOT_APPLIED, failed=True)
    turn = session.post("Two calls")
    following = session.post("Next")
    capture_tasks.clear()
    append = AgentTurn.append_journal
    refused = []

    def stream(active, running, emit):
        drivers.emit_all(emit, first[:2])

        def persist(claim, batch, *, opening):
            if opening is None:
                if lost_ack:
                    append(claim, batch, opening=opening)
                raise OperationalError("Result write failed")
            emit(first[-1])
            return append(claim, batch, opening=opening)

        args = second[0]["rawInput"]
        with patch.object(AgentTurn, "append_journal", persist):
            handle = emit.open_call("b", title="read", raw_input=args)
        try:
            emit.dispatch(handle, call_id="b", tool="read", args=args)
        except TurnStopped as error:
            refused.append((error.reason, handle.dispatched))
            raise

    runner.during_turn = stream
    run_session.run(session.pk)
    turn.refresh_from_db()
    session.refresh_from_db()
    assert refused == [("uncertain", False)]
    assert (turn.status, turn.error) == (TurnStatus.FAILED, protocol.TURN_PROGRESS_UNSAVED_MESSAGE)
    assert turn.updates == [*first[:2], *second[:2], first[-1], second[-1]]
    assert session.status == SessionStatus.ERROR
    assert [name for name, _options in capture_tasks] == ["agents.run_session"]
    assert drivers.claim(session).turn_id == following.pk


def test_opening_still_ends_its_own_batch(journal):
    call = tool_call_updates("read", "a")
    drivers.emit_all(journal, call[:2])
    append = AgentTurn.append_journal
    batches = []

    def persist(claim, batch, *, opening):
        batches.append((opening, json.loads(batch.items[-1])))
        if opening:
            journal(call[-1])
        return append(claim, batch, opening=opening)

    with patch.object(AgentTurn, "append_journal", persist):
        journal.open_call("b", title="read", raw_input={"query": "b"})
    assert batches == [("b", tool_call_updates("read", "b")[1]), (None, call[-1])]


@pytest.mark.django_db(transaction=True)
def test_stream_updates_do_no_database_work_before_the_flush_interval(
    session: AgentSession,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = time.monotonic()
    monkeypatch.setattr("angee.agents.sessions.monotonic", lambda: clock)
    turn = session.post("A streamed answer")
    stream_queries: list[dict[str, Any]] = []

    def emit_many(active: Any, running: Any, emit: SessionUpdateSink) -> None:
        with CaptureQueriesContext(connection) as queries:
            for index in range(20):
                emit(_chunk(str(index)))
        stream_queries.extend(queries)

    runner.during_turn = emit_many
    run_session.run(session.pk)

    turn.refresh_from_db()
    assert stream_queries == []
    assert turn.status == TurnStatus.COMPLETED
    assert turn.updates == [_chunk(str(index)) for index in range(20)]


@pytest.mark.django_db(transaction=True)
def test_tool_calls_fold_the_saved_transcript_per_call_and_select_by_tool_name(
    session: AgentSession,
    runner: FakeRunner,
) -> None:
    saved = [
        *tool_call_updates("search_catalogue", "call-1", output="Catalogue offline.", failed=True),
        _chunk("Trying again."),
        *tool_call_updates("search_catalogue", "call-2", output={"hits": 2}),
        *tool_call_updates("open_page", "call-3", output="Page text.")[:2],
    ]

    def emit_saved(active: Any, running: Any, emit: SessionUpdateSink) -> None:
        drivers.emit_all(emit, saved)

    runner.during_turn = emit_saved
    turn = session.post("Look it up")
    run_session.run(session.pk)

    turn.refresh_from_db()
    assert turn.updates == saved
    turn.updates.append({"sessionUpdate": "tool_call_update", "toolCallId": "call-never-opened", "status": "completed"})
    assert turn.tool_calls()[-1].field_meta == {"angee/outcome": "unknown"}
    assert [
        (call.tool_call_id, call.title, call.status, call.raw_input, call.raw_output) for call in turn.tool_calls()
    ] == [
        ("call-1", "search_catalogue", "failed", {"query": "call-1"}, "Catalogue offline."),
        ("call-2", "search_catalogue", "completed", {"query": "call-2"}, {"hits": 2}),
        ("call-3", "open_page", "failed", {"query": "call-3"}, protocol.TOOL_RESULT_UNKNOWN),
    ]
    assert [call.tool_call_id for call in turn.tool_calls("open_page", "absent_tool")] == ["call-3"]
    assert turn.tool_calls("absent_tool") == ()


def test_tool_calls_keep_the_tool_key_over_a_null_title_and_never_select_an_untitled_call() -> None:
    turn = AgentTurn(
        updates=[
            *tool_call_updates("search_catalogue", "call-1", output="Two hits."),
            {"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "title": None},
            {"sessionUpdate": "tool_call", "toolCallId": "call-2", "title": None, "status": "pending"},
        ]
    )

    assert [(call.tool_call_id, call.title) for call in turn.tool_calls("search_catalogue")] == [
        ("call-1", "search_catalogue"),
    ]


def test_tool_calls_keep_the_settled_status_over_a_null_status() -> None:
    turn = AgentTurn(
        updates=[
            *tool_call_updates("open_page", "call-1", output="Page text.", failed=True),
            {"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "status": None, "rawOutput": None},
        ]
    )

    assert [(call.status, call.raw_output) for call in turn.tool_calls()] == [("failed", "Page text.")]


@pytest.mark.django_db(transaction=True)
def test_flush_and_final_batch_check_the_agent_principal(
    session: AgentSession,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn = session.post("A final partial chunk")
    append = AgentTurn.append_journal
    actors: list[Any] = []

    def append_as_agent(claim: TurnClaim, batch: JournalBatch, *, opening: str | None = None) -> JournalResult:
        actors.append(current_actor())
        return append(claim, batch, opening=opening)

    def stream(active: Any, running: Any, emit: SessionUpdateSink) -> None:
        monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 0)
        emit(_chunk("Stream"))
        monkeypatch.setattr(sessions, "SESSION_UPDATE_FLUSH_SECONDS", 3600)
        emit(_chunk("Final"))

    runner.during_turn = stream
    monkeypatch.setattr(AgentTurn, "append_journal", append_as_agent)
    with drivers.observe_executor_checks() as checks:
        run_session.run(session.pk)

    principal = session.agent.principal_subject()
    assert actors == [principal]
    assert [(row.pk, claim.principal) for (row, claim), _ in checks.call_args_list] == [(turn.pk, principal)] * 2
    turn.refresh_from_db()
    assert turn.updates == [_chunk("Stream"), _chunk("Final")]


def test_append_audits_runtime_writes_and_retains_committed_updates(session: AgentSession) -> None:
    session.post("A growing transcript")
    claim = drivers.claim(session)
    turn = claim.turn
    with actor_context(claim.principal):
        audits = PermissionAuditEvent.objects.filter(reason="agents.turn.runtime").count()
        assert drivers.append(claim, _chunk("First batch")) is JournalResult.RUNNING
        assert drivers.append(claim, _chunk("Second batch")) is JournalResult.RUNNING
        assert PermissionAuditEvent.objects.filter(reason="agents.turn.runtime").count() > audits
    turn.refresh_from_db()
    assert turn.updates == [_chunk("First batch"), _chunk("Second batch")]


@pytest.mark.django_db(transaction=True)
def test_failed_runner_outcome_keeps_completed_replay_history(session: AgentSession, runner: FakeRunner) -> None:
    session.post("Complete first")
    run_session.run(session.pk)
    session.refresh_from_db()
    history = session.replay_state
    turn = session.post("Fail without replacement history")
    runner.outcome = TurnOutcome(kind="failed", error="Agent runtime failed.")

    run_session.run(session.pk)

    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.FAILED
    assert session.replay_state == history


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["failed", "needs_approval"])
def test_failed_settlement_does_not_rewrite_replay_state(
    session: AgentSession,
    runner: FakeRunner,
    kind: Any,
) -> None:
    session.post("Retain a completed answer")
    run_session.run(session.pk)
    session.refresh_from_db()
    history = session.replay_state
    session.post("A turn without replacement history")
    claim = drivers.claim(session)

    with CaptureQueriesContext(connection) as queries:
        session.settle_turn(claim, TurnOutcome(kind=kind, replay_state=["Discard"], usage={"tokens": 1}))

    session_updates = [
        query["sql"] for query in queries
        if statement_startswith(query["sql"], f'UPDATE "{AgentSession._meta.db_table}" ')
    ]
    assert session_updates
    assert all('"replay_state" =' not in query for query in session_updates)
    session.refresh_from_db()
    assert session.replay_state == history


@pytest.mark.django_db(transaction=True)
def test_stray_delivery_preserves_the_last_failed_turn_error(session: AgentSession, runner: FakeRunner) -> None:
    session.post("Complete first")
    second = session.post("Fail second")
    run_session.run(session.pk)
    runner.error = RuntimeError("Provider failure detail")
    run_session.run(session.pk)
    second.refresh_from_db()
    assert second.status == TurnStatus.FAILED

    run_session.run(session.pk)

    session.refresh_from_db()
    assert session.status == SessionStatus.ERROR
    assert session.last_error == second.error
    assert runner.prompts == ["Complete first", "Fail second"]


@pytest.mark.parametrize("awaiting_approval", [False, True])
def test_claim_transition_only_accepts_pending_turns(session: AgentSession, awaiting_approval: bool) -> None:
    session.post("Already claimed")
    turn = drivers.claim(session).turn
    if awaiting_approval:
        drivers.make_parked(turn)
    with system_context(reason="fixtures.load"), pytest.raises(TransitionNotAllowed):
        turn.mark_running(token=uuid4())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stop", [False, True])
def test_stop_and_settle_keep_their_result_when_the_next_wakeup_fails(
    session: AgentSession,
    runner: FakeRunner,
    stop: bool,
) -> None:
    first = session.post("Current turn")
    pending = session.post("Pending turn")
    claim = drivers.claim(session)
    with capture_task_sends(error=RuntimeError("Broker unavailable")):
        if stop:
            session.cancel_turn(first)
            assert first.status == TurnStatus.STOPPING
            session.settle_turn(claim)
        else:
            session.settle_turn(claim, runner.outcome)
    first.refresh_from_db()
    pending.refresh_from_db()
    assert first.status == (TurnStatus.CANCELED if stop else TurnStatus.COMPLETED)
    assert pending.status == TurnStatus.PENDING

    drivers.age_dispatch(pending)
    assert drivers.sweep()["sent"] == 1
    run_session.run(session.pk)
    pending.refresh_from_db()
    assert pending.status == TurnStatus.COMPLETED
    assert runner.prompts == ["Pending turn"]


@pytest.mark.django_db(transaction=True)
def test_dropped_connection_before_final_flush_still_settles_the_turn(
    session: AgentSession,
    runner: FakeRunner,
) -> None:
    turn = session.post("Keep the completed answer")

    def drop_connection(active: Any, running: Any, emit: SessionUpdateSink) -> None:
        emit(_chunk("Before connection loss"))
        connection.connection.close()

    runner.during_turn = drop_connection
    try:
        run_session.run(session.pk)
    finally:
        connection.close()
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.COMPLETED
    assert turn.updates == [_chunk("Before connection loss")]
    assert session.status == SessionStatus.IDLE


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("runtime_class", "runtime_status"),
    [("none", RuntimeStatus.RUNNING), ("pydantic", RuntimeStatus.STOPPED)],
)
def test_claim_rechecks_the_agent_runtime_before_running(
    session: AgentSession,
    runner: FakeRunner,
    runtime_class: str,
    runtime_status: str,
) -> None:
    turn = session.post("Queued while available")
    with system_context(reason="test changed runtime availability"):
        Agent.objects.filter(pk=session.agent_id).update(runtime_class=runtime_class, runtime_status=runtime_status)

    run_session.run(session.pk)

    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.FAILED
    assert turn.error == session.agent.chat_blocker()
    assert session.status == SessionStatus.ERROR
    assert runner.prompts == []


def test_transcript_collection_writes_cannot_change_identity(session: AgentSession) -> None:
    turn = session.post("Original prompt")
    other = get_user_model().objects.create_user(username="transcript-transfer-refused")
    with system_context(reason="test transcript closed collection writes"):
        for row, field, new in ((session, "user", other), (turn, "prompt", "Rewritten prompt")):
            cls = type(row)
            original = getattr(row, field)
            for manager in (cls.objects, cls._base_manager):
                rows = manager.filter(pk=row.pk)
                with pytest.raises(ValidationError, match="cannot be edited"):
                    rows.update(**{field: new})
                setattr(row, field, new)
                with pytest.raises(ValidationError, match="cannot be edited"):
                    manager.bulk_update([row], [field])
                with pytest.raises(ValidationError, match="cannot be edited"):
                    manager.bulk_create([row], update_conflicts=True, update_fields=[field], unique_fields=["id"])
                row.refresh_from_db()
                assert getattr(row, field) == original


def test_start_cannot_assign_another_session_user(session: AgentSession) -> None:
    stranger = get_user_model().objects.create_user(username="other-session-user")
    with pytest.raises(PermissionDenied):
        AgentSession.objects.start(session.agent, user=stranger, context={}, actor=session.user)


def test_deprovision_closes_sessions_of_another_person(session: AgentSession) -> None:
    turn = session.post("A historical session of another person")
    drivers.claim(session)
    other = get_user_model().objects.create_user(username="historical-session-user")
    with system_context(reason="test historical session user"):
        session.user = other
        session.allow_immutable_save("user_id")
        session.save(update_fields=["user"])

    assert provisioning.deprovision_agent(session.agent) == "Deprovisioned."
    with system_context(reason="test deprovisioned session"):
        session.refresh_from_db()
        turn.refresh_from_db()
    assert turn.status == TurnStatus.STOPPING
    assert session.status == SessionStatus.CLOSED


def test_selected_session_close_keeps_sessions_outside_the_selection_open(session: AgentSession) -> None:
    """A selected-set close cancels its open turns and leaves every other session open."""

    turn = session.post("Close with the selection")
    drivers.claim(session)
    other = AgentSession.objects.start(session.agent, user=session.user, context={})

    AgentSession.objects.release(close=[session.pk])

    session.refresh_from_db()
    other.refresh_from_db()
    turn.refresh_from_db()
    assert session.status == SessionStatus.CLOSED
    assert turn.status == TurnStatus.STOPPING
    assert other.status == SessionStatus.IDLE


@pytest.mark.django_db(transaction=True)
def test_provider_exception_detail_is_logged_without_being_shown_to_readers(
    session: AgentSession,
    runner: FakeRunner,
    caplog: pytest.LogCaptureFixture,
) -> None:
    turn = session.post("Fail safely")
    runner.error = RuntimeError("Vendor response includes private transport detail")

    run_session.run(session.pk)

    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.error == session.last_error == "Agent runtime failed."
    assert "Vendor response includes private transport detail" in caplog.text


def _delete_session_as(user: Any, session_id: int) -> None:
    """Delete a session through its agent's owner/admin authority."""

    with actor_context(user):
        AgentSession.objects.get(pk=session_id).delete()


@pytest.mark.django_db(transaction=True)
def test_delivery_after_session_deletion_is_a_quiet_noop(
    session: AgentSession,
    runner: FakeRunner,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session.post("Deleted before the worker starts")
    session_id = session.pk
    _delete_session_as(session.user, session_id)

    run_session.run(session_id)

    assert session.claim_turn() is None
    assert runner.prompts == []
    assert not AgentSession.system_queryset().filter(pk=session_id).exists()
    assert not any(record.name == "angee.agents.sessions" for record in caplog.records)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delete_session", [False, True])
def test_stop_then_delete_during_streaming_is_a_quiet_cancellation(
    session: AgentSession,
    runner: FakeRunner,
    delete_session: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [time.monotonic()]
    monkeypatch.setattr("angee.agents.sessions.monotonic", lambda: clock[0])
    turn = session.post("Deleted after Stop")
    admin = create_platform_admin("session-admin")
    after_stop: list[str] = []
    claims: list[TurnClaim] = []

    def stop_and_delete(active: Any, running: Any, emit: SessionUpdateSink) -> None:
        assert isinstance(emit, sessions.TurnExecution)
        claims.append(emit.claim)
        emit(_chunk("Before deletion"))
        with actor_context(session.user):
            session.cancel_turn(running)
            with pytest.raises(ValidationError, match="stopping"):
                if delete_session:
                    _delete_session_as(admin, session.pk)
                else:
                    AgentTurn.objects.get(pk=running.pk).delete()
        clock[0] += 1
        emit(_chunk("Before observing deletion"))
        after_stop.append("runner continued")

    runner.during_turn = stop_and_delete
    run_session.run(session.pk)

    assert after_stop == []
    turn.refresh_from_db()
    assert turn.status == TurnStatus.CANCELED
    if delete_session:
        _delete_session_as(admin, session.pk)
    else:
        AgentTurn.objects.get(pk=turn.pk).delete()
    assert not AgentTurn.system_queryset().filter(pk=turn.pk).exists()
    assert not any(record.name == "angee.agents.sessions" for record in caplog.records)
    batch = JournalBatch(0, (canonical_json(_chunk("Worker observes deletion")),))
    with actor_context(claims[0].principal):
        assert AgentTurn.append_journal(claims[0], batch) is JournalResult.LOST
    if not delete_session:
        session.refresh_from_db()
        assert session.status == SessionStatus.IDLE
        assert session.last_error == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delete_session", [False, True])
def test_settlement_after_deletion_is_a_quiet_noop(
    session: AgentSession,
    delete_session: bool,
    capture_tasks: list[Any],
) -> None:
    session.post("Finish after deletion")
    claim = drivers.claim(session)
    turn = claim.turn
    session.cancel_turn(turn)
    with pytest.raises(ValidationError, match="stopping"):
        turn.delete()
    drivers.expire(turn)
    assert drivers.sweep()["expired"] == 1
    if delete_session:
        _delete_session_as(create_platform_admin("session-admin"), session.pk)
    else:
        AgentTurn.objects.get(pk=turn.pk).delete()
    capture_tasks.clear()

    outcome = TurnOutcome(kind="completed", text="Discard", replay_state=["Discard"])
    assert session.settle_turn(claim, outcome) is SettleResult.REFUSED

    assert not AgentTurn.system_queryset().filter(pk=turn.pk).exists()
    assert capture_tasks == []
    if not delete_session:
        session.refresh_from_db()
        assert session.status == SessionStatus.IDLE
        assert session.replay_state == []


def test_executor_refuses_a_transaction_without_touching_caller_work(
    session: AgentSession,
    runner: FakeRunner,
) -> None:
    with transaction.atomic():
        turn = session.post("Still pending after refusal")
        session.title = "Caller work before execution"
        session.save(update_fields=["title"])
        with pytest.raises(RuntimeError, match="transaction"):
            run_session.run(session.pk)
        assert connection.in_atomic_block
        turn.refresh_from_db()
        assert turn.status == TurnStatus.PENDING
        session.context = {"after_refusal": "Caller transaction remains usable"}
        session.save(update_fields=["context"])

    session.refresh_from_db()
    assert session.title == "Caller work before execution"
    assert session.context == {"after_refusal": "Caller transaction remains usable"}
    assert session.status == SessionStatus.IDLE
    assert runner.prompts == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (TimeoutError("Private timeout transport detail"), "The agent turn exceeded its time limit."),
        (SoftTimeLimitExceeded("Private worker interruption detail"), "The agent turn exceeded its time limit."),
        (asyncio.CancelledError("Private cancellation detail"), "The agent turn was interrupted."),
    ],
)
def test_timeout_and_cancellation_log_diagnostics_with_stable_public_errors(
    session: AgentSession,
    runner: FakeRunner,
    caplog: pytest.LogCaptureFixture,
    error: BaseException,
    message: str,
) -> None:
    turn = session.post("Retain a safe failure")
    runner.error = error

    run_session.run(session.pk)

    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.FAILED
    assert turn.error == session.last_error == message
    records = [record for record in caplog.records if record.name == "angee.agents.sessions"]
    assert records and all(record.levelname == "WARNING" for record in records)
    assert str(turn.pk) in caplog.text
    assert error.args[0] not in caplog.text


@pytest.mark.parametrize("runtime,status", [("pydantic", "stopped"), ("claude_code", "running")])
def test_chat_blocker_is_shared_by_start_post_and_claim(
    session: AgentSession,
    runtime: str,
    status: str,
) -> None:
    pending = session.post("Accepted while available")
    with system_context(reason="test shared chat availability"):
        Agent.objects.filter(pk=session.agent_id).update(runtime_class=runtime, runtime_status=status)
    agent = Agent.objects.get(pk=session.agent_id)
    blocker = agent.chat_blocker()
    assert blocker
    with pytest.raises(ValidationError) as refused:
        AgentSession.objects.start(agent, user=session.user, context={})
    assert refused.value.message_dict["agent"] == [blocker]
    with pytest.raises(ValidationError) as refused:
        session.post("Refused before insertion")
    assert refused.value.message_dict["agent"] == [blocker]
    assert session.claim_turn() is None
    pending.refresh_from_db()
    assert pending.status == TurnStatus.FAILED and pending.error == blocker


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["save", "save_base", "async", "bulk_create", "conflict_update"])
@pytest.mark.parametrize("forged", [False, True])
def test_direct_actor_turn_creation_cannot_bypass_post(session, path, forged):
    """Even default runtime fields do not turn raw persistence into the posting verb."""
    row = AgentTurn(session=session, prompt="Bypass", index=99 if forged else 0, **(
        {"status": TurnStatus.COMPLETED, "updates": [_chunk("forged")], "text": "forged"} if forged else {}
    ))
    before = AgentTurn.system_queryset().count()
    with pytest.raises((PermissionDenied, ValidationError)):
        if path == "save":
            row.save()
        elif path == "save_base":
            row.save_base()
        elif path == "async":
            async_to_sync(row.asave)()
        else:
            AgentTurn.objects.bulk_create([row], **(
                {"update_conflicts": True, "update_fields": ["status"], "unique_fields": ["session", "index"]}
                if path == "conflict_update" else {}
            ))
    assert AgentTurn.system_queryset().count() == before
    assert session.post("Admitted").status == TurnStatus.PENDING


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["save", "save_base", "async", "bulk_update", "conflict_update", "update"])
def test_actor_cannot_rewrite_turn_runtime(session, path):
    turn = session.post("Retain this")
    turn.text = "forged"
    with pytest.raises((PermissionDenied, ValidationError)):
        if path == "save":
            turn.save(update_fields=["text"])
        elif path == "save_base":
            turn.save_base(update_fields=["text"])
        elif path == "async":
            async_to_sync(turn.asave)(update_fields=["text"])
        elif path == "bulk_update":
            AgentTurn.objects.bulk_update([turn], ["text"])
        elif path == "conflict_update":
            AgentTurn.objects.bulk_create([turn], update_conflicts=True, update_fields=["text"], unique_fields=["pk"])
        else:
            AgentTurn.objects.filter(pk=turn.pk).update(text="forged")
    turn.refresh_from_db()
    assert turn.text == ""
    with system_context(reason="agents.turn.runtime"):
        turn.text = "legitimate"
        turn.sudo(reason="agents.turn.runtime").save(update_fields=["text"])
    turn.unsudo()
    turn.refresh_from_db()
    assert turn.text == "legitimate"


@pytest.mark.parametrize("missing_actor", [False, True])
def test_raw_turn_update_requires_a_trusted_loader(session, missing_actor):
    turn = session.post("Retain the runtime journal")
    raw = AgentTurn(pk=turn.pk, updates=[_chunk("forged")])
    with pytest.raises(ValidationError, match="Raw persistence"):
        if missing_actor:
            Context().run(raw.save_base, raw=True, update_fields=["updates"])
        else:
            with actor_context(session.user):
                raw.save_base(raw=True, update_fields=["updates"])
    turn.refresh_from_db()
    assert turn.updates == []
    with system_context(reason="fixtures.load"):
        raw.save_base(raw=True, update_fields=["updates"])
    turn.refresh_from_db()
    assert turn.updates == [_chunk("forged")]


def test_append_refuses_a_nonexecutor_without_mutation(session):
    turn = session.post("Keep journal private")
    claim = drivers.claim(session)
    batch = JournalBatch(0, (canonical_json(_chunk("forged")),))
    with pytest.raises(PermissionDenied, match="executor"):
        AgentTurn.append_journal(claim, batch)
    turn.refresh_from_db()
    assert turn.updates == []


def test_direct_system_save_base_records_its_runtime_authority(session):
    turn = session.post("Retain the authority")
    audits = PermissionAuditEvent.objects.filter(reason="agents.turn.runtime").count()
    turn.text = "Runtime output"
    turn.sudo(reason="agents.turn.runtime").save_base(update_fields=["text"])
    assert PermissionAuditEvent.objects.filter(reason="agents.turn.runtime").count() == audits + 1
    turn.unsudo()
    turn.refresh_from_db()
    assert turn.text == "Runtime output"


def test_unlisted_sudo_reason_cannot_write_turn_runtime(session):
    turn = session.post("Protected runtime")
    turn.updates = [_chunk("forged")]
    with pytest.raises(PermissionDenied):
        turn.sudo(reason="unrelated").save(update_fields=["updates"])
    turn.refresh_from_db()
    assert turn.updates == []
    turn.unsudo()
