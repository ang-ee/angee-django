"""Cancellation at the model, deadline and interrupted asgiref boundaries."""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.db import connection
from django.utils import timezone
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets.function import FunctionToolset
from rebac import actor_context, system_context

from angee.agents import models, sessions
from angee.agents.models import TurnStatus
from angee.agents.runners import TurnStopped
from angee.agents.testing import drivers
from angee.agents.testing.drivers import RecordingSink
from angee.agents.testing.drivers import session as session  # noqa: F401
from angee.agents.testing.providers import make_provider
from angee.agents_runtime_pydantic import runner, toolsets
from angee.agents_runtime_pydantic.acp import TrackedToolUpdates
from angee.agents_runtime_pydantic.runner import PydanticAISessionRunner, _usage_limits
from angee.agents_runtime_pydantic.tests.drivers import run_prepared
from angee.integrate.oauth.client import OAuthClientProtocol

pytestmark = pytest.mark.django_db(transaction=True)
AgentSession = apps.get_model("agents", "AgentSession")


def buffered(emit, model, *tools):
    return async_to_sync(run_prepared)(
        prompt="Answer",
        history=[],
        deferred=None,
        instructions="",
        inference_model=model,
        toolsets=list(tools),
        limits=_usage_limits(bounded=True),
        emit=emit,
        deadline=monotonic() + 2,
        bounded=True,
    )


class OrderedSink(RecordingSink):
    def __init__(self, calls):
        super().__init__()
        self.calls = calls

    @asynccontextmanager
    async def runner(self, deadline):
        self.calls.append("runner")
        async with super().runner(deadline) as work:

            @asynccontextmanager
            async def timed():
                async with work:
                    self.calls.append("work")
                    yield
                    self.calls.append("done")

            yield timed()
        self.calls.append("exit")

    def __call__(self, update):
        self.calls.append("emit")
        super().__call__(update)


def test_runner_scope_is_entered_first_and_delegated():
    calls = []
    sink = OrderedSink(calls)

    async def run():
        async with TrackedToolUpdates(sink).runner(monotonic() + 1) as work, work:
            calls.append("inside")

    async_to_sync(run)()
    assert calls == ["runner", "work", "inside", "done", "exit"]


def test_buffered_final_text_waits_for_teardown():
    calls = []
    sink = OrderedSink(calls)

    @asynccontextmanager
    async def model():
        calls.append("setup")
        yield TestModel(custom_output_text="Accepted")
        calls.append("teardown")

    outcome = buffered(sink, model())
    assert calls == ["runner", "work", "setup", "done", "teardown", "emit", "exit"]
    assert sink[0]["content"]["text"] == outcome.text == "Accepted"


@pytest.fixture
def execution(session):
    session.post("Run")
    claim = drivers.claim(session)
    with actor_context(claim.principal):
        yield sessions.TurnExecution(claim, started=monotonic())


def test_model_setup_hang_is_cancelled_by_stop(execution, session):
    canceled = Event()

    def stop():
        session.stop_turns([execution.claim.turn_id], actor=session.user)
        drivers.lease_round(sessions.keeper)

    @asynccontextmanager
    async def model():
        stopping = asyncio.create_task(sync_to_async(stop, thread_sensitive=True)())
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceled.set()
            raise
        finally:
            await stopping
        yield TestModel()

    with drivers.registered(sessions.keeper, execution):
        began = monotonic()
        with pytest.raises(TurnStopped, match="stop"):
            buffered(execution, model())
        assert canceled.is_set() and monotonic() - began < 1
        assert execution.finish(wait=0).stopped.reason == "stop"


@pytest.mark.parametrize("reason", ["stop", "lost", "horizon", "uncertain", "revoked"])
@pytest.mark.parametrize("phase", ["setup", "work", "teardown"])
def test_terminal_cause_bounds_cleanup_inside_work(execution, monkeypatch, reason, phase):
    monkeypatch.setattr(sessions, "RUNNER_CLEANUP_SECONDS", 0.05)
    events = []

    async def slow_cleanup():
        await asyncio.sleep(0.65)
        events.append("overran")

    async def stall(*args):
        if reason in ("stop", "lost"):
            result = models.Renewal.STOP_REQUESTED if reason == "stop" else models.Renewal.EXPIRED
            execution.apply_renewal(result, None, began=monotonic())
        else:
            execution._lose(reason)
        try:
            await asyncio.Event().wait()
        finally:
            events.append("unwind")
            if phase != "teardown":
                await slow_cleanup()

    @asynccontextmanager
    async def model():
        if phase == "setup":
            await stall()
        events.append("entered")
        try:
            yield FunctionModel(stall)
        finally:
            events.append("exit")
            if phase == "teardown":
                await slow_cleanup()

    began = monotonic()
    with pytest.raises(TurnStopped) as raised:
        buffered(execution, model())
    elapsed = monotonic() - began
    assert elapsed < 0.45
    if phase != "work":  # The SDK can cancel its own model task first.
        assert elapsed >= 0.04
    assert events == (["unwind"] if phase == "setup" else ["entered", "unwind", "exit"])
    assert raised.value is execution.finish(wait=0).stopped
    assert raised.value.reason == reason


def test_stop_cuts_consecutive_toolset_and_model_exits_at_one_deadline(execution, monkeypatch):
    monkeypatch.setattr(sessions, "RUNNER_CLEANUP_SECONDS", 0.05)
    events = []
    stopped = None

    class SlowToolset(FunctionToolset):
        async def __aexit__(self, *args):
            events.append("toolset")
            await asyncio.sleep(0.3)
            events.append("toolset overran")

    async def stall(*args):
        nonlocal stopped
        stopped = monotonic()
        execution.apply_renewal(models.Renewal.STOP_REQUESTED, None, began=stopped)
        await asyncio.Event().wait()

    @asynccontextmanager
    async def model():
        try:
            yield FunctionModel(stall)
        finally:
            events.append("model")
            await asyncio.sleep(0.3)
            events.append("model overran")

    with pytest.raises(TurnStopped, match="stop"):
        buffered(execution, model(), SlowToolset())
    assert events == ["toolset", "model"]
    assert 0.04 <= monotonic() - stopped < 0.25
    assert execution.finish(wait=0).stopped.reason == "stop"


@pytest.mark.parametrize("reason", ["stop", "lost"])
def test_terminal_cause_has_no_time_limit_warning(session, caplog, reason):
    caplog.set_level(logging.INFO, logger="angee.agents.lease")
    session.post("Wait")
    actor = session.user

    async def wait(emit):
        if reason == "stop":
            await sync_to_async(session.stop_turns)([emit.claim.turn_id], actor=actor)
            await sync_to_async(drivers.lease_round)(sessions.keeper)
        else:
            emit.apply_renewal(models.Renewal.EXPIRED, None, began=monotonic())
        await asyncio.sleep(0.5)

    with drivers.async_runner(during=wait):
        sessions.run_next_turn(session.pk)
    assert f"ended locally ({reason})" in caplog.text
    assert "exceeded its time limit" not in caplog.text


@pytest.mark.parametrize("phase", ["deployment", "catalogue", "binding"])
def test_stop_during_preparation_starts_no_next_phase(execution, session, phase, monkeypatch):
    calls = []

    def visit(name):
        calls.append((name, execution._task is not None and execution._work is not None))
        if name == phase:
            execution.apply_renewal(models.Renewal.STOP_REQUESTED, None, began=monotonic())

    def catalogue(active, emit, viewed=None):
        visit("catalogue")
        return []

    @asynccontextmanager
    async def model():
        visit("setup")
        yield TestModel()

    def bind(selected):
        visit("binding")
        return model()

    monkeypatch.setattr(session, "require_inference_deployment", lambda: visit("deployment"))
    monkeypatch.setattr(runner, "toolsets_for_session", catalogue)
    monkeypatch.setattr(session.agent, "inference_model", bind)
    with pytest.raises(TurnStopped, match="stop"):
        PydanticAISessionRunner().run_turn(
            session, execution.claim.turn, deferred_results=[], emit=execution, deadline=monotonic() + 2
        )
    phases = ["deployment", "catalogue", "binding"]
    assert calls == [(name, True) for name in phases[: phases.index(phase) + 1]]


def test_stop_during_catalogue_read_prevents_transport_and_model_binding(execution, session):
    servers = apps.get_model("agents", "MCPServer")
    tools = apps.get_model("agents", "MCPTool")
    with system_context(reason="fixtures.load"):
        servers.objects.builtin(create=True)
        remote = servers.objects.create(name="remote", url="https://remote.example/mcp")
        session.agent.mcp_servers.add(remote)
        session.agent.mcp_tools.add(tools.objects.create(server=remote, name="read"))
    stopped = Event()

    def interrupt(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if tools._meta.db_table in sql and not stopped.is_set():
            stopped.set()
            execution.apply_renewal(models.Renewal.STOP_REQUESTED, None, began=monotonic())
        return result

    with (
        connection.execute_wrapper(interrupt),
        patch.object(toolsets, "StreamableHttpTransport", wraps=toolsets.StreamableHttpTransport) as transport,
        patch.object(session.agent, "inference_model", return_value=TestModel()) as bind,
        pytest.raises(TurnStopped, match="stop"),
    ):
        PydanticAISessionRunner().run_turn(
            session, execution.claim.turn, deferred_results=[], emit=execution, deadline=monotonic() + 2
        )
    assert stopped.is_set()
    transport.assert_not_called()
    bind.assert_not_called()


def test_stop_during_credential_reread_starts_no_exchange(execution, session):
    provider = make_provider(
        "turn-refresh",
        backend_class="anthropic",
        kind="oauth",
        material={"access_token": "old", "refresh_token": "refresh"},
    )
    with system_context(reason="fixtures.load"):
        apps.get_model("agents", "MCPServer").objects.builtin(create=True)
        credential = provider.credential
        client_table = credential.oauth_client._meta.db_table
        credential.expires_at = timezone.now() - timedelta(minutes=1)
        credential.save(update_fields=["expires_at"])
        session.agent.model = apps.get_model("agents", "InferenceModel").objects.create(
            provider=provider, name="test-chat", model_use="chat"
        )
    stopped = Event()

    def interrupt(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if credential._meta.db_table in sql and client_table in sql and not stopped.is_set():
            stopped.set()
            execution.apply_renewal(models.Renewal.STOP_REQUESTED, None, began=monotonic())
        return result

    with (
        connection.execute_wrapper(interrupt),
        patch.object(OAuthClientProtocol, "refresh_token", return_value={"access_token": "new"}) as exchange,
        pytest.raises(TurnStopped, match="stop"),
    ):
        PydanticAISessionRunner().run_turn(
            session, execution.claim.turn, deferred_results=[], emit=execution, deadline=monotonic() + 2
        )
    assert stopped.is_set()
    exchange.assert_not_called()


def test_expired_work_during_catalogue_starts_no_model_binding(execution, session):
    with (
        patch.object(runner, "toolsets_for_session", side_effect=lambda *args, **kwargs: sleep(0.25)) as catalogue,
        patch.object(session.agent, "inference_model", return_value=TestModel()) as bind,
        pytest.raises(TimeoutError),
    ):
        PydanticAISessionRunner().run_turn(
            session, execution.claim.turn, deferred_results=[], emit=execution, deadline=monotonic() + 0.1
        )
    catalogue.assert_called_once()
    bind.assert_not_called()


def test_refused_work_entry_bounds_teardown(execution, monkeypatch):
    monkeypatch.setattr(sessions, "RUNNER_CLEANUP_SECONDS", 0.06)
    calls = []

    async def cleanup():
        calls.append("cleanup")
        await asyncio.sleep(1)

    async def run():
        async with execution.runner(monotonic() + 3) as work, AsyncExitStack() as stack:
            stack.push_async_callback(cleanup)
            execution.apply_renewal(models.Renewal.STOP_REQUESTED, None, began=monotonic())
            async with work:
                calls.append("work")

    start = monotonic()
    with pytest.raises(TurnStopped, match="stop"):
        async_to_sync(run)()
    assert calls == ["cleanup"] and monotonic() - start < 0.5
    assert execution.finish(wait=0).stopped.reason == "stop"


@pytest.mark.parametrize("loss_first", [True, False], ids=["lease_loss_then_deadline", "deadline_then_lease_loss"])
def test_single_cancellation_during_teardown(execution, loss_first):
    events = []

    async def run():
        async with execution.runner(monotonic() + 0.08) as work:
            try:
                async with work:
                    if loss_first:
                        execution.apply_renewal(models.Renewal.EXPIRED, None, began=monotonic())
                    await asyncio.Event().wait()
            except TimeoutError:
                events.append("timeout")
            except TurnStopped as error:
                events.append(error.reason)
            if not loss_first:
                execution.apply_renewal(models.Renewal.EXPIRED, None, began=monotonic())
            await asyncio.sleep(0.11)
            events.append("clean")

    async_to_sync(run)()
    assert events == ["lost" if loss_first else "timeout", "clean"]
    assert execution.finish(wait=0).stopped.reason == "lost"


def test_overrunning_teardown_is_bounded(execution, monkeypatch):
    monkeypatch.setattr(sessions, "RUNNER_CLEANUP_SECONDS", 0.05)

    async def run():
        async with execution.runner(monotonic() + 1) as work:
            async with work:
                pass
            await asyncio.sleep(0.8)

    start = monotonic()
    with pytest.raises(TimeoutError):
        async_to_sync(run)()
    assert monotonic() - start < 0.5 and execution.finish(wait=0) is not None


def test_watchdog_rearms_on_renewal_and_stops_a_silent_loop(execution, monkeypatch):
    start = monotonic()
    now = start
    monkeypatch.setattr(sessions, "monotonic", lambda: now)
    sink = sessions.TurnExecution(execution.claim, started=start - 58.93)

    async def run():
        nonlocal now
        async with sink.runner(start + 1) as work, work:
            sink.apply_renewal(models.Renewal.RENEWED, timedelta(seconds=1.2), began=start)
            now += 0.11
            await asyncio.sleep(0.12)
            sink.require_live()
            now += 0.2
            await asyncio.Event().wait()

    with pytest.raises(TurnStopped, match="horizon"):
        async_to_sync(run)()
    assert sink.finish(wait=0).stopped.reason == "horizon"
    assert 0.12 < monotonic() - start < 0.8


def test_watchdog_reschedules_a_shortened_horizon(execution):
    async def run():
        async with execution.runner(monotonic() + 0.8) as work, work:
            await asyncio.to_thread(
                execution.apply_renewal, models.Renewal.RENEWED, timedelta(seconds=1.1), began=monotonic()
            )
            await asyncio.Event().wait()

    start = monotonic()
    with pytest.raises(TurnStopped, match="horizon"):
        async_to_sync(run)()
    assert 0.08 < monotonic() - start < 0.5


@pytest.fixture
def interrupted(session, capture_tasks, monkeypatch):
    first = session.post("Interrupt")
    second = session.post("Wait")
    capture_tasks.clear()
    monkeypatch.setattr(sessions, "RUNNER_CLEANUP_SECONDS", 0.12, raising=False)
    monkeypatch.setattr(sessions, "RUNNER_EXIT_SECONDS", 0.45, raising=False)

    def run(events, *, late=False, stuck=False):
        settle = AgentSession.settle_turn

        def observe(*args, **kwargs):
            assert not capture_tasks
            events.append("settle")
            return settle(*args, **kwargs)

        with patch.object(AgentSession, "settle_turn", observe):
            sessions.run_next_turn(session.pk)
        first.refresh_from_db()
        if stuck:
            assert first.status == TurnStatus.RUNNING and not capture_tasks and "settle" not in events
            assert not sessions.keeper.executions
            drivers.expire(first)
            assert drivers.sweep()["expired"] == 1
        else:
            assert first.status == TurnStatus.FAILED and "time limit" in first.error
            assert late or events.index("exit") < events.index("settle")
        assert [payload["kwargs"]["turn_id"] for _, payload in capture_tasks] == [second.pk]

    return run


async def delayed(emit):
    await asyncio.sleep(0.6)


def test_soft_limit_before_entry(interrupted):
    release = Event()

    async def pending():
        await asyncio.to_thread(release.wait, 1)

    with drivers.async_runner(before_entry=pending, soft_limit=0.05) as events:
        try:
            start = monotonic()
            interrupted(events, late=True)
            assert monotonic() - start < 0.4
        finally:
            release.set()
        wait_for_exit(events)
    assert events == ["settle", "refused", "exit"]


def wait_for_exit(events):
    end = monotonic() + 1.5
    while "exit" not in events:
        assert monotonic() < end
        sleep(0.01)


def test_soft_limit_inside_the_work(interrupted):
    with drivers.async_runner(during=delayed, soft_limit=0.06) as events:
        interrupted(events)
        assert events == ["entered", "work", "cleanup", "clean", "exit", "settle"]


def test_interrupted_thread_sensitive_cleanup(interrupted):
    ran = Event()

    async def cleanup():
        # Fail boundedly even on the old bridge that never services this executor.
        await asyncio.wait_for(sync_to_async(ran.set, thread_sensitive=True)(), timeout=1)

    with drivers.async_runner(during=delayed, cleanup=cleanup, soft_limit=0.06) as events:
        start = monotonic()
        interrupted(events)
        assert 0.13 < monotonic() - start < 0.55
        assert events == ["entered", "work", "cleanup", "exit", "settle"]
        assert not ran.is_set()


def test_shielded_cleanup_is_left_to_expiry(interrupted):
    release = Event()

    async def blocking_cleanup():
        release.wait(1.5)

    with drivers.async_runner(during=delayed, cleanup=blocking_cleanup, soft_limit=0.06) as events:
        try:
            interrupted(events, stuck=True)
            assert "cleanup" in events and "exit" not in events
        finally:
            release.set()
        wait_for_exit(events)


def test_end_latches_before_a_blocking_log_handler(interrupted):
    release = Event()

    async def pending():
        await asyncio.to_thread(release.wait, 1)

    class BlockedLog(logging.Handler):
        def emit(self, record):
            if "time limit" in record.getMessage():
                release.set()
                wait_for_exit(events)
                assert events == ["refused", "exit"]

    handler = BlockedLog()
    sessions.logger.addHandler(handler)
    try:
        with drivers.async_runner(before_entry=pending, soft_limit=0.05) as events:
            interrupted(events, late=True)
        assert events == ["refused", "exit", "settle"]
    finally:
        sessions.logger.removeHandler(handler)
