"""PostgreSQL session interleavings through real verbs and independent connections."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from rebac import actor_context, system_context

from angee.agents import provisioning
from angee.agents.models import SessionStatus, TurnStatus
from angee.agents.runners import TurnOutcome
from angee.base.testing.locks import submit, wait_for_lock
from angee.iam.testing import create_platform_admin

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required."),
]


def test_two_simultaneous_claims_claim_exactly_one_turn(session: AgentSession) -> None:
    first = session.post("First queued turn")
    pending = session.post("Second queued turn")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AgentSession.system_queryset().select_for_update().get(pk=session.pk)
            contender, pid = submit(pool, session.claim_turn)
            wait_for_lock(pid, contender)
            claimed = session.claim_turn()
            assert claimed is not None and claimed.pk == first.pk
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


@pytest.mark.parametrize("winner", ["settings", "pending", "running"])
def test_settings_serialize_with_post_and_claim_on_the_session_row(session: AgentSession, winner: str) -> None:
    actor = session.user
    agent = session.agent
    with system_context(reason="test concurrent session configuration"):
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
            assert claimed is not None and claimed.pk == queued.pk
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
    turn = session.claim_turn()
    assert turn is not None
    user = session.user
    principal = session.agent.principal_subject()
    update = {"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "status": "in_progress"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AgentTurn.system_queryset().select_for_update().get(pk=turn.pk)
            contender, pid = submit(pool, lambda: session.cancel_turn(turn, actor=user))
            wait_for_lock(pid, contender)
            with actor_context(principal):
                assert turn.append_updates([update])
        contender.result(timeout=10)
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.CANCELED
    assert turn.updates == [update]
    assert session.status == SessionStatus.IDLE


def test_append_waiting_for_stop_keeps_the_batch_and_reports_cancellation(session: AgentSession) -> None:
    session.post("Save the last tool event after Stop")
    turn = session.claim_turn()
    assert turn is not None
    worker_turn = AgentTurn.objects.get(pk=turn.pk)
    principal = session.agent.principal_subject()
    update = {"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "status": "in_progress"}

    def append() -> bool:
        with actor_context(principal):
            return worker_turn.append_updates([update])

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            session.cancel_turn(turn)
            contender, pid = submit(pool, append)
            wait_for_lock(pid, contender)
        assert contender.result(timeout=10) is False
    turn.refresh_from_db()
    session.refresh_from_db()
    assert turn.status == TurnStatus.CANCELED
    assert turn.updates == [update]
    assert session.status == SessionStatus.IDLE
