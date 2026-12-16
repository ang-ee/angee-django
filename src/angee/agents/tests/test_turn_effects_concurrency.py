"""The native writer never waits for another turn or a session lock."""

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Barrier
from time import monotonic, sleep

import pytest
from django.apps import apps
from django.db import connection, transaction
from django.db.models.signals import post_save
from fastmcp.exceptions import ToolError
from rebac import actor_context

from angee.agents import protocol
from angee.agents.runners import TurnStopped
from angee.agents.sessions import TurnExecution
from angee.agents.testing import drivers
from angee.agents.testing.drivers import call, ready_agent
from angee.base.testing.locks import submit, wait_for_lock
from angee.mcp.graphql import mutation_boundary

AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL lock interleavings"),
]


def dispatched(session):
    session.post("Guard")
    claim = drivers.claim(session)
    execution = TurnExecution(claim, started=monotonic())
    with actor_context(claim.principal):
        handle = execution.open_call("id", title="write", raw_input={})
        execution.dispatch(handle, call_id="id", tool="write", args={})
    return execution, handle


def test_stop_waits_for_a_guarded_mutation(session):
    sink, handle = dispatched(session)
    with ThreadPoolExecutor(1) as pool:
        with transaction.atomic():
            sink.guard_mutation(admission=handle)
            stop, pid = submit(pool, lambda: session.stop_turns([sink.claim.turn_id]))
            wait_for_lock(pid, stop)
        stop.result(timeout=5)
    sink.claim.turn.refresh_from_db()
    assert sink.claim.turn.status == "stopping"


def test_guard_refuses_at_once_on_a_held_row(session):
    sink, handle = dispatched(session)
    with drivers.hold(AgentTurn, sink.claim.turn_id):
        start = monotonic()
        with pytest.raises(ToolError, match=protocol.TOOL_BUSY), transaction.atomic():
            sink.guard_mutation(admission=handle)
        assert monotonic() - start < 2
    with actor_context(sink.claim.principal):
        sink({"sessionUpdate": "tool_call_update", "toolCallId": "id", "status": "failed"})
    assert sink.finish().stopped is None


def test_deadline_is_checked_after_the_lock(session, monkeypatch):
    sink, handle = dispatched(session)
    live = AgentTurn.claim_is_live

    def after_lock(claim):
        def contender():
            with transaction.atomic():
                AgentTurn._base_manager.select_for_update().get(pk=claim.turn_id)

        # The outer transaction must release before this contender can complete.
        future, pid = submit(waiters, contender)
        wait_for_lock(pid, future)
        waiting.append(future)
        drivers.expire(claim.turn)
        return live(claim)

    waiting = []
    monkeypatch.setattr(AgentTurn, "claim_is_live", after_lock)
    with ThreadPoolExecutor(1) as waiters:
        with pytest.raises(TurnStopped, match="lost"), transaction.atomic():
            sink.guard_mutation(admission=handle)
        waiting[0].result(timeout=5)


def test_expiry_skips_a_guarded_row(session):
    with drivers.short_lease(2):
        sink, handle = dispatched(session)
    with ThreadPoolExecutor(1) as pool:
        with transaction.atomic():
            sink.guard_mutation(admission=handle)
            sleep(2.1)
            result, _ = submit(pool, drivers.sweep)
            assert result.result(timeout=4)["expired"] == 0
    assert drivers.sweep()["expired"] == 1


def test_crossed_continuations_do_not_deadlock(session):
    other = type(session).objects.start(session.agent, user=session.user, context={})
    first, second = dispatched(session), dispatched(other)
    ready = Barrier(2)

    def crossed(own, target):
        sink, handle = own
        with transaction.atomic():
            turn = target[0].claim.turn
            AgentTurn._base_manager.select_for_update().get(pk=turn.pk)
            ready.wait(timeout=5)
            with pytest.raises(ToolError, match="busy"), transaction.atomic():
                sink.guard_mutation(admission=handle)
            # Keep both target locks held until both NOWAIT attempts finish.
            ready.wait(timeout=5)

    with ThreadPoolExecutor(2) as pool:
        futures = [submit(pool, lambda a=a, b=b: crossed(a, b))[0] for a, b in ((first, second), (second, first))]
        for future in futures:
            future.result(timeout=8)


def test_specialist_references_are_checked_before_locking_the_turn(session):
    """Stop can take the turn while the mutation waits for a deferred user FK."""
    tools = drivers.collaboration_tools()
    caller = session.agent.user
    target = ready_agent(session.user, "Specialist")
    target.with_actor(session.user).grant_record_access("commenter", caller)
    turn = session.post("Ask")
    claim = drivers.claim(session)
    sink = TurnExecution(claim, started=monotonic())
    args = {"agent_id": str(target.sqid), "text": "Hello", "idempotency_key": "deferred"}
    with actor_context(claim.principal):
        handle = sink.open_call("id", title="message_agent", raw_input=args)
        sink.dispatch(handle, call_id="id", tool="message_agent", args=args)

    # The MCP operation may recycle the connection opened by submit.
    inserted = Future()

    def saved(sender, instance, created, **kwargs):
        if created and instance.agent_id == target.pk:
            inserted.set_result(connection.connection.info.backend_pid)

    def invoke():
        with mutation_boundary(lambda: sink.guard_mutation(admission=handle)):
            return call(tools, caller, "message_agent", **args)

    post_save.connect(saved, sender=AgentSession)
    try:
        with ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                type(caller)._base_manager.select_for_update().get(pk=caller.pk)
                writer, _ = submit(pool, invoke)
                wait_for_lock(inserted.result(timeout=8), writer)
                AgentTurn._base_manager.select_for_update(nowait=True).get(pk=turn.pk)
                session.cancel_turn(turn)
            with pytest.raises(TurnStopped, match="stop"):
                writer.result(timeout=8)
    finally:
        post_save.disconnect(saved, sender=AgentSession)
    assert not AgentSession.system_queryset().filter(agent=target).exists()
