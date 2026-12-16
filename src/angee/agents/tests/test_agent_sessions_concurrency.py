"""PostgreSQL session interleavings through real verbs and independent connections."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from rebac import actor_context, system_context

from angee.agents import models, provisioning
from angee.agents.models import SessionStatus, TurnStatus
from angee.agents.runners import TurnOutcome
from angee.agents.sessions import run_next_turn
from angee.agents.testing import drivers
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.base import transactions
from angee.base.testing.locks import submit, wait_for_lock
from angee.iam.testing import create_platform_admin

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required."),
]


def _compete_for_prompt(session: AgentSession, *, rollback: bool) -> tuple[int, int]:
    actor = session.user
    other = AgentSession.objects.with_actor(actor).get(pk=session.pk)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            first = session.post("Once", actor=actor, idempotency_key="same")
            contender, pid = submit(pool, lambda: other.post("Once", actor=actor, idempotency_key="same"))
            wait_for_lock(pid, contender)
            if rollback:
                transaction.set_rollback(True)
        second = contender.result(timeout=10)
    assert session.turns.get() == second
    return first.pk, second.pk


def test_simultaneous_keyed_posts_insert_one_turn(session: AgentSession) -> None:
    first, second = _compete_for_prompt(session, rollback=False)
    assert second == first


def test_keyed_post_after_a_concurrent_rollback_claims_fresh(session: AgentSession) -> None:
    first, second = _compete_for_prompt(session, rollback=True)
    assert second != first


def test_two_simultaneous_claims_claim_exactly_one_turn(session: AgentSession) -> None:
    first = session.post("First queued turn")
    pending = session.post("Second queued turn")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AgentSession.system_queryset().select_for_update().get(pk=session.pk)
            contender, pid = submit(pool, session.claim_turn)
            wait_for_lock(pid, contender)
            claimed = session.claim_turn()
            assert claimed is not None and claimed.turn_id == first.pk
        assert contender.result(timeout=10) is None
    first.refresh_from_db()
    pending.refresh_from_db()
    assert first.status == TurnStatus.RUNNING
    assert pending.status == TurnStatus.PENDING


def test_post_blocked_behind_settlement_sends_exactly_one_wakeup(
    session: AgentSession, capture_tasks: list[Any],
) -> None:
    session.post("Settle before the new post")
    claimed = session.claim_turn()
    assert claimed is not None
    user = session.user
    capture_tasks.clear()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AgentSession.system_queryset().select_for_update().get(pk=session.pk)
            session.settle_turn(claimed, TurnOutcome(kind="completed", text="Done"))
            contender, pid = submit(pool, lambda: session.post("Post while settling", actor=user))
            wait_for_lock(pid, contender)
            assert capture_tasks == []
        posted = contender.result(timeout=10)
    assert posted.status == TurnStatus.PENDING
    assert [name for name, _options in capture_tasks] == ["agents.run_session"]
    assert capture_tasks[0][1]["kwargs"] == {"session_id": session.pk, "turn_id": posted.pk}


@pytest.mark.parametrize("winner", ["settings", "pending", "running"])
def test_settings_serialize_with_post_and_claim_on_the_session_row(session: AgentSession, winner: str) -> None:
    actor = session.user
    agent = session.agent
    with system_context(reason="fixtures.load"):
        server = apps.get_model("agents", "MCPServer").objects.create(
            name="Race tool server", url="https://test.invalid/mcp",
        )
        tool = apps.get_model("agents", "MCPTool").objects.create(server=server, name="race_tool")
        agent.mcp_servers.add(server)
        agent.mcp_tools.add(tool)

    def configure() -> None:
        session.set_tool_enabled(str(tool.sqid), False, actor=actor)

    def post() -> Any:
        return session.post("Turn competing with configuration", actor=actor)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AgentSession.system_queryset(lock=("self",)).get(pk=session.pk)
            if winner == "settings":
                configure()
                contender, pid = submit(pool, post)
            else:
                post()
                if winner == "running":
                    assert session.claim_turn() is not None
                contender, pid = submit(pool, configure)
            wait_for_lock(pid, contender)
        if winner == "settings":
            assert contender.result(timeout=10).status == TurnStatus.PENDING
        else:
            with pytest.raises(ValidationError, match="open turns"):
                contender.result(timeout=10)
    assert session.disabled_tool_ids().filter(pk=tool.pk).exists() is (winner == "settings")


def test_creator_delete_waits_for_claim_and_preserves_the_running_turn(session: AgentSession) -> None:
    """Creator deletion waits for the claim and clears attribution on retained work."""

    agent = session.agent
    creator = get_user_model().objects.create_user(username="claim-delete-session-user")
    creator_id = creator.pk
    admin = create_platform_admin("claim-delete-admin")
    agent.grant_record_access("commenter", creator)
    with actor_context(creator):
        callable_agent = Agent.objects.with_action("comment").get(pk=agent.pk)
        assert not callable_agent.has_access("write")
        conversation = AgentSession.objects.start(callable_agent, user=creator, context={})
        queued = conversation.post("Claim while creator deletion waits")
    assert conversation.user_id == conversation.created_by_id == queued.created_by_id == creator_id

    def delete_creator() -> Any:
        with actor_context(admin):
            return get_user_model().objects.get(pk=creator_id).delete()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AgentSession.system_queryset(lock=("self",)).get(pk=conversation.pk)
            contender, pid = submit(pool, delete_creator)
            wait_for_lock(pid, contender)
            claimed = conversation.claim_turn()
            assert claimed is not None and claimed.turn_id == queued.pk
        contender.result(timeout=10)

    assert not get_user_model().system_queryset().filter(pk=creator_id).exists()
    assert get_user_model().system_queryset().filter(pk=agent.owner_id).exists()
    with actor_context(agent.principal_subject()):
        retained = AgentSession.objects.get(pk=conversation.pk)
        running = retained.turns.get(pk=queued.pk)
        assert retained.status == SessionStatus.RUNNING
        assert retained.user_id is retained.created_by_id is None
        assert running.status == TurnStatus.RUNNING
        assert running.created_by_id is None


@pytest.mark.parametrize(
    ("operation", "expected"),
    [("claim", TurnStatus.RUNNING), ("stop", TurnStatus.STOPPING), ("expire", TurnStatus.FAILED)],
)
def test_owner_delete_waits_for_turn_transition(session, operation, expected):
    """The owner is also the creator, so deletion gates both agent and session."""
    agent = session.agent
    owner_id = agent.owner_id
    admin = create_platform_admin("delete-agent-owner")
    turn = session.post("Retain the owner's turn")
    assert owner_id == session.user_id == turn.created_by_id
    if operation != "claim":
        drivers.claim(session)
    if operation == "expire":
        drivers.expire(turn)

    def delete_owner():
        with actor_context(admin):
            get_user_model().objects.get(pk=owner_id).delete()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            session.lock_subject()
            future, pid = submit(pool, delete_owner)
            wait_for_lock(pid, future)
            if operation == "claim":
                assert drivers.claim(session).turn_id == turn.pk
            elif operation == "stop":
                session.cancel_turn(turn)
            else:
                assert drivers.sweep()["expired"] == 1
        future.result(timeout=10)

    assert not get_user_model().system_queryset().filter(pk=owner_id).exists()
    retained = Agent.system_queryset().get(pk=agent.pk)
    assert retained.owner_id is None and retained.user_id == agent.user_id
    with actor_context(retained.principal_subject()):
        conversation = AgentSession.objects.get(pk=session.pk)
        saved = conversation.turns.get(pk=turn.pk)
        assert conversation.user_id is conversation.created_by_id is conversation.updated_by_id is None
        assert saved.created_by_id is saved.updated_by_id is None
        assert saved.status == expected


@pytest.mark.parametrize("winner", ["start", "deprovision"])
def test_start_races_with_in_process_deprovision(session: AgentSession, winner: str) -> None:
    user = session.user
    agent = session.agent

    def deprovision() -> Any:
        with actor_context(user):
            return provisioning.deprovision_agent(agent)

    def start() -> Any:
        return AgentSession.objects.start(agent, user=user, context={}, actor=user)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Agent.system_queryset().select_for_update().get(pk=agent.pk)
            if winner == "start":
                created = start()
                contender, pid = submit(pool, deprovision)
            else:
                assert deprovision() == "Deprovisioned."
                contender, pid = submit(pool, start)
            wait_for_lock(pid, contender)
        if winner == "start":
            assert contender.result(timeout=10) == "Deprovisioned."
            created.refresh_from_db()
            assert created.status == SessionStatus.CLOSED
        else:
            with pytest.raises(ValidationError, match="Agent is not running"):
                contender.result(timeout=10)
    session.refresh_from_db()
    assert session.status == SessionStatus.CLOSED
    assert not AgentSession.system_queryset().filter(agent=agent).exclude(status=SessionStatus.CLOSED).exists()


def test_stop_during_an_append_keeps_the_streamed_batch(session: AgentSession) -> None:
    session.post("Stop while saving a tool event")
    claim = drivers.claim(session)
    turn = claim.turn
    user = session.user
    update = {"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "status": "in_progress"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AgentTurn.system_queryset().select_for_update().get(pk=turn.pk)
            contender, pid = submit(pool, lambda: session.cancel_turn(turn, actor=user))
            wait_for_lock(pid, contender)
            assert drivers.append(claim, update) is models.JournalResult.RUNNING
        contender.result(timeout=10)
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.STOPPING
    assert turn.updates == [update]
    assert session.status == SessionStatus.RUNNING
    assert session.settle_turn(claim) is models.SettleResult.ACKNOWLEDGED


def test_append_waiting_for_stop_keeps_the_batch_and_reports_cancellation(session: AgentSession) -> None:
    session.post("Save the last tool event after Stop")
    claim = drivers.claim(session)
    turn = claim.turn
    update = {"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "status": "in_progress"}

    def append() -> models.JournalResult:
        return drivers.append(claim, update)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            session.cancel_turn(turn)
            contender, pid = submit(pool, append)
            wait_for_lock(pid, contender)
        assert contender.result(timeout=10) is models.JournalResult.STOPPED
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.STOPPING
    assert turn.updates == [update]
    assert session.status == SessionStatus.RUNNING
    assert session.settle_turn(claim) is models.SettleResult.ACKNOWLEDGED


def test_runner_uses_the_session_refreshed_under_the_claim_lock(session, runner):
    session.post("First")
    session.post("Second")
    first = drivers.claim(session)
    history = [{"reply": "First answer"}]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            session.settle_turn(first, TurnOutcome(kind="completed", text="First answer", replay_state=history))
            contender, pid = submit(pool, lambda: run_next_turn(session.pk))
            wait_for_lock(pid, contender)
        contender.result(timeout=10)
    assert runner.prompts == ["Second"]
    assert runner.history == [history]


def test_append_rechecks_identity_after_waiting_for_the_turn_lock(session):
    session.post("Claim replaced during append")
    claimed = drivers.claim(session)

    def append():
        with actor_context(claimed.principal):
            return AgentTurn.append_journal(claimed, models.JournalBatch(0, ('{"n":1}',)))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic(), system_context(reason="fixtures.load"):
            AgentTurn.objects.filter(pk=claimed.turn_id).owner_update(claim_token=uuid4())
            contender, pid = submit(pool, append)
            wait_for_lock(pid, contender)
        assert contender.result(timeout=10) is models.JournalResult.LOST
    claimed.turn.refresh_from_db()
    assert claimed.turn.updates == []


@pytest.mark.parametrize("operation", ["settle", "append"])
def test_real_elapsed_deadline_while_waiting_for_lock(session, operation):
    turn = session.post("Deadline while blocked")
    with drivers.short_lease(2):
        claim = drivers.claim(session)
    target = session if operation == "settle" else turn
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            target.lock_subject()

            def call():
                if operation == "settle":
                    return session.settle_turn(claim)
                return drivers.append(claim, {"late": True})

            future, pid = submit(pool, call)
            wait_for_lock(pid, future)
            sleep(3)
        expected = models.SettleResult.REFUSED if operation == "settle" else models.JournalResult.LOST
        assert future.result(timeout=5) is expected
    assert drivers.sweep()["expired"] == 1
    turn.refresh_from_db()
    assert turn.status == TurnStatus.FAILED and turn.updates == []


@pytest.mark.parametrize("winner", ["stop_first", "settle_first"])
def test_stop_racing_settlement(session, capture_tasks, winner):
    turn = session.post("Race")
    pending = session.post("Next")
    claim = drivers.claim(session)
    capture_tasks.clear()

    def settle():
        return session.settle_turn(claim, TurnOutcome(kind="completed", text="Reply"))

    def stop():
        session.cancel_turn(turn)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            session.lock_subject()
            future, pid = submit(pool, settle if winner == "stop_first" else stop)
            wait_for_lock(pid, future)
            if winner == "stop_first":
                stop()
            else:
                assert settle() is models.SettleResult.SETTLED
        result = future.result(timeout=10)
    turn.refresh_from_db()
    if winner == "stop_first":
        assert result is models.SettleResult.ACKNOWLEDGED and turn.status == TurnStatus.CANCELED
    else:
        assert turn.status == TurnStatus.COMPLETED and turn.text == "Reply"
    assert [options["kwargs"]["turn_id"] for _, options in capture_tasks] == [pending.pk]


@pytest.mark.parametrize("path", ["instance", "queryset", "system", "cascade", "agent", "confirmed"])
def test_delete_locks_session_before_turn(session, path):
    turn = session.post("Do not erase")
    actor = session.user

    def delete():
        with actor_context(actor), transaction.atomic():
            targets = AgentTurn.objects.with_actor(actor).with_action("delete").filter(pk=turn.pk)
            if path == "cascade":
                return AgentSession.objects.with_actor(actor).with_action("delete").get(pk=session.pk).delete()
            if path == "agent":
                return Agent.objects.with_actor(actor).with_action("delete").get(pk=session.agent_id).delete()
            if path == "queryset":
                return targets.delete()
            if path == "system":
                return AgentTurn.system_queryset().filter(pk=turn.pk).delete()
            row = targets.get()
            if path == "confirmed":
                row = row.lock_for_delete(queryset=targets)
            return row.delete()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            session.lock_subject()
            future, pid = submit(pool, delete)
            wait_for_lock(pid, future)
            # If the collector gated the turn first, this nonblocking lock would fail.
            AgentTurn._base_manager.select_for_update(nowait=True).get(pk=turn.pk)
            assert drivers.claim(session).turn_id == turn.pk
        with pytest.raises(ValidationError) as refusal:
            future.result(timeout=10)
        assert models.ACTIVE_TURN_DELETE_MESSAGE in refusal.value.messages


@pytest.mark.parametrize("operation", ["stop", "expire"])
def test_session_delete_rechecks_work_after_waiting(session, operation):
    turn = session.post("Recheck the slot after waiting")
    drivers.claim(session)
    if operation == "expire":
        drivers.expire(turn)

    def delete_session():
        AgentSession.objects.with_action("delete").get(pk=session.pk).delete()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            session.lock_subject()
            future, pid = submit(pool, delete_session)
            wait_for_lock(pid, future)
            AgentTurn._base_manager.select_for_update(nowait=True).get(pk=turn.pk)
            if operation == "stop":
                session.cancel_turn(turn)
            else:
                assert drivers.sweep()["expired"] == 1
        if operation == "stop":
            with pytest.raises(ValidationError) as refusal:
                future.result(timeout=10)
            assert models.ACTIVE_TURN_DELETE_MESSAGE in refusal.value.messages
            turn.refresh_from_db()
            assert turn.status == TurnStatus.STOPPING
        else:
            future.result(timeout=10)
            assert not AgentSession.system_queryset().filter(pk=session.pk).exists()
            assert not AgentTurn.system_queryset().filter(pk=turn.pk).exists()


@pytest.mark.parametrize("held", ["session", "turn"])
def test_sweep_skips_locked_sessions_and_turns_without_waiting(session, held):
    turn = session.post("Skip")
    drivers.claim(session)
    drivers.expire(turn)
    row = session if held == "session" else turn
    with drivers.hold(type(row), row.pk):
        started = monotonic()
        assert drivers.sweep()["expired"] == 0
        assert monotonic() - started < 1
    turn.refresh_from_db()
    assert turn.status == TurnStatus.RUNNING
    assert AgentSession.objects.sweep_turns()["expired"] == 1


def test_repair_never_reserves_past_a_locked_head(session, capture_tasks):
    first = session.post("First")
    second = session.post("Next")
    drivers.age_dispatch(first)
    capture_tasks.clear()
    with drivers.hold(AgentTurn, first.pk):
        start = monotonic()
        assert drivers.sweep()["sent"] == 0
        assert monotonic() - start < 1
    second.refresh_from_db()
    assert not capture_tasks and second.dispatched_at is None


def test_overlapping_sweeps_transition_once(session, capture_tasks):
    turn = session.post("Lost")
    drivers.claim(session)
    drivers.expire(turn)
    pending = session.post("Next")
    capture_tasks.clear()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [submit(pool, AgentSession.objects.sweep_turns)[0] for _ in range(2)]
        assert sum(f.result(timeout=10)["expired"] for f in futures) == 1
    assert [options["kwargs"]["turn_id"] for _, options in capture_tasks] == [pending.pk]


@pytest.mark.parametrize("expired", [False, True], ids=["in_budget", "expired_during_query"])
def test_statement_timeout_keeps_its_sqlstate(session, expired, monkeypatch):
    with (
        drivers.hold(AgentSession, session.pk),
        pytest.raises(OperationalError) as caught,
        transactions.statement_deadline(monotonic() + 10),
        transaction.atomic(),
        transactions.database_timeout(timedelta(milliseconds=1)),
        transaction.atomic(),
    ):
        try:
            session.lock_subject()
        finally:
            if expired:
                monkeypatch.setattr(transactions, "monotonic", lambda: float("inf"))
    assert transactions.sqlstate(caught.value) == transactions.QUERY_CANCELED
    assert AgentSession.system_queryset().filter(pk=session.pk).exists()


def test_failed_expiry_selection_still_runs_repair(session):
    other = AgentSession.objects.start(session.agent, user=session.user, context={})
    pending = session.post("Unsent")
    drivers.age_dispatch(pending)
    errors = []

    def stall(execute, sql, params, many, context):
        if not errors and "MAX(" in sql and AgentTurn._meta.db_table in sql:
            try:
                with transactions.database_timeout(timedelta(milliseconds=1)), transaction.atomic():
                    other.lock_subject()
            except OperationalError as error:
                errors.append(transactions.sqlstate(error))
                raise
        return execute(sql, params, many, context)

    with drivers.hold(AgentSession, other.pk), connection.execute_wrapper(stall):
        assert drivers.sweep()["sent"] == 1
    assert errors == [transactions.QUERY_CANCELED]
