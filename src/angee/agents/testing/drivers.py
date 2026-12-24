"""Provider-boundary fakes shared by persisted chat and ACP test suites."""

from __future__ import annotations

import asyncio
import signal
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, tzinfo
from threading import Event, Thread, current_thread
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import DatabaseError, InterfaceError, OperationalError, connection, transaction
from django.db.backends.signals import connection_created
from django.db.models import Value
from django.db.models.functions import Now
from fastmcp import FastMCP
from fastmcp.tools import Tool, ToolResult
from rebac import actor_context, current_actor, system_context

from angee.agents import context as agent_context
from angee.agents import models, sessions, tasks
from angee.agents.keeper import TurnKeeper
from angee.agents.mcp_tools import register
from angee.agents.runners import (
    SessionRunner,
    SessionUpdateSink,
    ToolAdmission,
    TurnOutcome,
    TurnStopped,
    bounded_runner,
)
from angee.agents.signals import govern_turns, turn_admission
from angee.agents_runtime_pydantic.runtime import PydanticAIRuntime
from angee.base import serialization
from angee.base.testing.locks import submit
from angee.graphql import publishing
from angee.jobs.enqueue import celery_app


@pytest.fixture
def session(db: None, capture_tasks: list[Any]) -> Iterator[models.AgentSession]:
    del db, capture_tasks
    owner = get_user_model().objects.create_user(username="session-user")
    with system_context(reason="test agent session seed"):
        agent = apps.get_model("agents", "Agent").objects.create(
            name="Session agent",
            owner=owner,
            runtime_class="pydantic",
            lifecycle=models.AgentLifecycle.READY,
            runtime_status=models.RuntimeStatus.RUNNING,
        )
    with actor_context(owner):
        yield apps.get_model("agents", "AgentSession").objects.start(
            agent,
            user=owner,
            context={"kind": "record", "type": "agents/agent", "sqid": str(agent.sqid)},
        )


def collaboration_tools() -> dict[str, Tool]:
    server = FastMCP("agent collaboration tests")
    register(server)
    return {tool.name: tool for tool in async_to_sync(server.list_tools)()}


def compiled_writer(name: str) -> Tool:
    """Register the genuine collaboration mutation under a catalogue fixture's name."""
    return collaboration_tools()["message_agent"].model_copy(update={"name": name})


def call(tools: dict[str, Tool], user: Any, name: str, **arguments: Any) -> ToolResult:
    with actor_context(user):
        return async_to_sync(tools[name].run)(arguments)


def ready_agent(owner: Any, name: str, *, runtime_class: str = "pydantic", **values: Any) -> Any:
    with system_context(reason="tests.agent_tools.seed"):
        return apps.get_model("agents", "Agent").objects.create(
            name=name,
            owner=owner,
            runtime_class=runtime_class,
            lifecycle=models.AgentLifecycle.READY,
            runtime_status=models.RuntimeStatus.RUNNING,
            resource_reader=False,
            **values,
        )


def update_chunk(text: str, *, thought: bool = False) -> dict[str, Any]:
    return {
        "sessionUpdate": "agent_thought_chunk" if thought else "agent_message_chunk",
        "content": {"type": "text", "text": text},
    }


def tool_call_updates(name: str, call_id: str, *, output: Any = "", failed: bool = False) -> list[dict[str, Any]]:
    """Return the updates a runner emits for one finished call: opened, running, then settled."""
    opened = {"toolCallId": call_id, "title": name, "rawInput": {"query": call_id}}
    return [
        {"sessionUpdate": "tool_call", **opened, "status": "pending"},
        {"sessionUpdate": "tool_call_update", **opened, "status": "in_progress"},
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": call_id,
            "status": "failed" if failed else "completed",
            "rawOutput": output,
        },
    ]


def dispatch_tool(emit: SessionUpdateSink, call_id: str, *, title: str, raw_input: dict[str, Any]) -> None:
    """Run a fixture's validated call through admission and dispatch."""
    handle = emit.open_call(call_id, title=title, raw_input=raw_input)
    emit.dispatch(handle, call_id=call_id, tool=title, args=raw_input)


def emit_all(emit: SessionUpdateSink, updates: Iterable[dict[str, Any]]) -> None:
    """Replay a fixture through the same admission boundary as a provider."""
    for update in updates:
        if update.get("status") == "in_progress":
            dispatch_tool(emit, update["toolCallId"], title=update["title"], raw_input=update["rawInput"])
        else:
            emit(update)


class FakeRunner(SessionRunner):
    """Replace only the provider boundary while retaining persistence and dispatch."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.history: list[Any] = []
        self.during_turn: Callable[[Any, Any, SessionUpdateSink], None] | None = None
        self.error: BaseException | None = None
        self.outcome = TurnOutcome(
            kind="completed",
            text="Reply",
            replay_state=[{"reply": "retained"}],
            usage={"requests": 1, "tokens": 3},
        )

    def run_turn(
        self,
        session: Any,
        turn: Any,
        *,
        deferred_results: list[Mapping[str, Any]],
        emit: SessionUpdateSink,
        deadline: float,
    ) -> TurnOutcome:
        assert current_actor() == session.agent.principal_subject()
        assert not connection.in_atomic_block
        assert deadline > time.monotonic()
        assert deferred_results == []
        self.prompts.append(turn.prompt)
        self.history.append(session.replay_state)
        emit.record_usage(self.outcome.usage)
        if self.during_turn is not None:
            self.during_turn(session, turn, emit)
        else:
            emit(update_chunk("Reply"))
        if self.error is not None:
            raise self.error
        return self.outcome


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner()
    monkeypatch.setattr(PydanticAIRuntime, "session_runner", lambda self: fake)
    return fake


def claim(session: models.AgentSession) -> models.TurnClaim:
    """Claim the expected pending head through the session's real queue."""
    claimed = session.claim_turn()
    assert claimed is not None
    return claimed


def append(claim: models.TurnClaim, *updates: dict[str, Any]) -> models.JournalResult:
    """Append as the executor at the committed end of an existing journal."""
    model = type(claim.turn)
    with actor_context(claim.principal):
        stored = model._base_manager.values_list("updates", flat=True).get(pk=claim.turn_id)
        items = tuple(serialization.canonical_json(serialization.storable_json(update)) for update in updates)
        return model.append_journal(claim, models.JournalBatch(len(stored), items))


def make_parked(turn: models.AgentTurn) -> None:
    """Load a legacy approval row that current execution can only cancel."""
    _stamp(turn, status=models.TurnStatus.AWAITING_APPROVAL)


@contextmanager
def fail_once(target: Any, attr: str, error: type[Exception], *, after: bool) -> Iterator[None]:
    """Fail the first invocation before the operation or after it has returned."""
    original = getattr(target, attr)
    failed = False

    def invoke(*args: Any, **kwargs: Any) -> Any:
        nonlocal failed
        if failed:
            return original(*args, **kwargs)
        failed = True
        if after:
            original(*args, **kwargs)
        raise error("Injected failure")

    with patch.object(target, attr, invoke):
        yield
    assert failed, f"{attr} was never called"


@contextmanager
def observe_executor_checks() -> Iterator[MagicMock]:
    """Observe both journal and settlement checks without replacing their authorization."""
    with patch.object(models, "_executor_may_write", wraps=models._executor_may_write) as checks:
        yield checks


class RecordingSink(list[dict[str, Any]]):
    """Record ACP updates and the last confirmed counters at the runner boundary."""

    def __init__(self) -> None:
        super().__init__()
        self.usage: dict[str, int] = {}
        self.admissions: dict[str, ToolAdmission] = {}

    def __call__(self, update: dict[str, Any]) -> None:
        self.append(update)

    def recover_result(self, update: dict[str, Any], *, admission: ToolAdmission) -> None:
        if self.admissions.get(update["toolCallId"]) is not admission:
            return
        latest = next((item for item in reversed(self) if item.get("toolCallId") == update["toolCallId"]), None)
        if latest and latest["status"] == "in_progress":
            self(update)

    def record_usage(self, usage: Mapping[str, int]) -> None:
        self.usage = dict(usage)

    def runner(self, deadline: float) -> Any:
        return bounded_runner(deadline)

    def require_live(self) -> None:
        pass

    def open_call(self, call_id: str, *, title: str, raw_input: Any, internal: bool = False) -> ToolAdmission:
        self(
            {
                "sessionUpdate": "tool_call_update",
                "status": "in_progress",
                "toolCallId": call_id,
                "title": title,
                "rawInput": raw_input,
            }
        )
        self.admissions[call_id] = ToolAdmission(call_id)
        return self.admissions[call_id]

    def checkpoint(self) -> None:
        pass

    def dispatch(self, admission: ToolAdmission | None, *, call_id: str, tool: str, args: Mapping[str, Any]) -> None:
        assert admission and admission.call_id == call_id and not admission.dispatched
        admission.dispatched = True

    def guard_mutation(self, *, admission: ToolAdmission) -> None:
        assert admission.dispatched


def _stamp(turn: models.AgentTurn, **values: Any) -> None:
    with system_context(reason="fixtures.load"):
        type(turn)._base_manager.filter(pk=turn.pk).owner_update(**values)
        turn.refresh_from_db()


def make_claimed_row(turn: models.AgentTurn, status: str = models.TurnStatus.RUNNING) -> None:
    """Populate all required claim columns together on a test row."""
    _stamp(
        turn,
        status=status,
        attempt=1,
        claim_token=uuid4(),
        started_at=Now(),
        deadline_at=Now() + timedelta(minutes=1),
    )


def expire(turn: models.AgentTurn) -> None:
    _stamp(turn, deadline_at=Now() - timedelta(seconds=1))


def age_dispatch(turn: models.AgentTurn) -> None:
    _stamp(turn, dispatched_at=Now() - models.TURN_DISPATCH_AGE - timedelta(seconds=1))


@contextmanager
def short_lease(seconds: float) -> Iterator[None]:
    with patch.object(models, "task_claim_lease", return_value=timedelta(seconds=seconds)):
        yield


def dead_worker(session: models.AgentSession) -> models.AgentTurn:
    """A worker that disappears after committing the claim."""
    return claim(session).turn


@contextmanager
def drop_commit_callbacks() -> Iterator[MagicMock]:
    with patch("angee.jobs.enqueue.transaction.on_commit") as callbacks:
        yield callbacks


@contextmanager
def stalled_producer(seconds: float) -> Iterator[MagicMock]:
    def blocked(*args: Any, **kwargs: Any) -> None:
        time.sleep(seconds)
        raise OperationalError("Producer timed out")

    with patch.object(celery_app, "send_task", side_effect=blocked) as send:
        yield send


@contextmanager
def stalled_channel_layer() -> Iterator[list[str]]:
    calls: list[str] = []

    class Blocked:
        async def group_send(self, group: str, message: Any) -> None:
            calls.append(group)
            await asyncio.Event().wait()

    with patch.object(publishing, "change_channel_layer", return_value=Blocked()):
        yield calls


@contextmanager
def slow_statements(seconds: float) -> Iterator[None]:
    """Delay every database response, including timeout changes and savepoints."""

    def delay(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        result = execute(sql, params, many, context)
        time.sleep(seconds)
        return result

    with connection.execute_wrapper(delay):
        yield


def sweep() -> dict[str, int]:
    """Start both scans as a fresh control worker would."""
    models._CYCLES.update(expired=(0, None), sent=(0, None))
    return tasks.sweep_turns.run()


@contextmanager
def hold(model: Any, pk: int) -> Iterator[None]:
    """Keep one row locked on an independent PostgreSQL connection."""
    ready, release = Event(), Event()

    def lock() -> None:
        with transaction.atomic():
            model._base_manager.select_for_update().get(pk=pk)
            ready.set()
            assert release.wait(15)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future, _ = submit(pool, lock)
        try:
            assert ready.wait(5)
            yield
        finally:
            release.set()
            future.result(timeout=5)


@contextmanager
def governor(answer: Any) -> Iterator[list[dict[str, Any]]]:
    """Answer for the concrete Agent and record each synchronous admission request."""
    calls: list[dict[str, Any]] = []
    model = apps.get_model("agents", "Agent")
    uid = str(uuid4())

    def receive(sender: Any, *, signal: Any, **request: Any) -> bool | None:
        calls.append({"sender": sender, **request})
        if isinstance(answer, Exception):
            raise answer
        return answer() if callable(answer) else answer

    govern_turns(receive, sender=model, dispatch_uid=uid)
    try:
        yield calls
    finally:
        turn_admission.disconnect(sender=model, dispatch_uid=uid)


def database_clock(start: datetime, monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Compile Django Now() at a controlled offset in seconds from the turn's start."""
    ticks = {"db": 0.0}

    def now(expression: Now, compiler: Any, connection: Any) -> Any:
        return compiler.compile(Value(start + timedelta(seconds=ticks["db"])))

    monkeypatch.setattr(Now, f"as_{connection.vendor}", now)
    return ticks


def freeze_current_date(instant: datetime, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``render_current_date`` state the date of ``instant`` in its zone.

    Only the ``localtime`` that ``angee.agents.context`` imports reads ``instant``:
    Django's ``timezone.localtime``, ``localdate``, ``now`` and the database clock
    keep running, so turn claims and leases are unaffected. Call again to move the instant.
    """
    localtime = agent_context.localtime

    def local_now(value: datetime | None = None, zone: tzinfo | None = None) -> datetime:
        return localtime(instant if value is None else value, zone)

    monkeypatch.setattr(agent_context, "localtime", local_now)


def wait_until(check: Callable[[], bool], timeout: float = 5) -> None:
    """Bound the wait for a real keeper transition without guessing when it runs."""
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "Timed out waiting for a keeper transition"
        time.sleep(0.01)


@contextmanager
def live_keeper(renew: float = 0.1, busy_retry: float = 0.02) -> Iterator[TurnKeeper]:
    """Exercise the real daemon, including the lifetime of its own database connection."""
    keeper = TurnKeeper(renew=renew, busy_retry=busy_retry)
    keeper.enable()
    opened = []

    def observe(connection: Any, **kwargs: Any) -> None:
        if current_thread() is keeper.thread:
            opened.append(connection)

    connection_created.connect(observe)
    try:
        with patch.object(sessions, "keeper", keeper):
            yield keeper
    finally:
        connection_created.disconnect(observe)
        keeper.close()
        assert not keeper.executions
        assert keeper.thread is None or not keeper.thread.is_alive()
        assert all(db.connection is None for db in opened)


def lease_round(keeper: TurnKeeper) -> Any:
    """Run a synchronous round in the same scope as the daemon."""
    with system_context(reason=models.LEASE_REASON):
        return keeper.round()


@contextmanager
def failing_renewal(error: Exception) -> Iterator[MagicMock]:
    with patch.object(apps.get_model("agents", "AgentTurn"), "renew_claims", side_effect=error) as failed:
        yield failed


@contextmanager
def capture_renewal_failures() -> Iterator[list[tuple[DatabaseError | InterfaceError, Any]]]:
    """Record database errors and the native connections that failed during renewal."""
    turn = apps.get_model("agents", "AgentTurn")
    renew = turn.renew_claims
    failures: list[tuple[DatabaseError | InterfaceError, Any]] = []

    def observe(claims: Any) -> Any:
        # Django can reconnect while restoring autocommit after a failed rollback.
        connection.ensure_connection()
        native = connection.connection
        try:
            return renew(claims)
        except (DatabaseError, InterfaceError) as error:
            failures.append((error, native))
            raise

    with patch.object(turn, "renew_claims", observe):
        yield failures


def kill_keeper(keeper: TurnKeeper) -> None:
    """End the renewal thread while keeping every registration in place."""
    assert keeper.thread and keeper.thread.is_alive()
    keeper.close()
    assert not keeper.thread.is_alive()


@contextmanager
def failing_thread_start() -> Iterator[None]:
    start = Thread.start

    def fail(thread: Thread) -> None:
        if thread is sessions.keeper.thread:
            raise RuntimeError("Cannot start keeper")
        start(thread)

    with patch.object(Thread, "start", fail):
        yield


@contextmanager
def stall_after_lock(seconds: float) -> Iterator[Event]:
    """Pause the first keeper lock read on its own connection, after PostgreSQL granted it."""
    locked = Event()
    turn = apps.get_model("agents", "AgentTurn")
    renew = turn.renew_claims

    def stall(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        result = execute(sql, params, many, context)
        if current_thread() is sessions.keeper.thread and "FOR NO KEY UPDATE" in sql and not locked.is_set():
            locked.set()
            time.sleep(seconds)
        return result

    def renew_stalled(*args: Any) -> Any:
        with connection.execute_wrapper(stall):
            return renew(*args)

    with patch.object(turn, "renew_claims", renew_stalled):
        yield locked


@contextmanager
def soft_limit_after(seconds: float) -> Iterator[None]:
    """Interrupt the actual main-thread bridge like billiard's soft limit."""

    def interrupt(*args: object) -> None:
        raise SoftTimeLimitExceeded()

    previous = signal.signal(signal.SIGALRM, interrupt)
    timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, *timer)
        signal.signal(signal.SIGALRM, previous)


type AsyncPhase = Callable[[], Awaitable[None]]
type AsyncWork = Callable[[SessionUpdateSink], Awaitable[None]]


@contextmanager
def async_runner(
    *,
    before_entry: AsyncPhase | None = None,
    during: AsyncWork | None = None,
    setup: AsyncPhase | None = None,
    cleanup: AsyncPhase | None = None,
    soft_limit: float | None = None,
) -> Iterator[list[str]]:
    """Drive a real sync bridge, recording attachment and cleanup even if the caller is interrupted."""
    events: list[str] = []

    async def run(emit: SessionUpdateSink, deadline: float) -> TurnOutcome:
        try:
            if before_entry:
                await before_entry()
            async with emit.runner(deadline) as work:
                events.append("entered")
                try:
                    async with work:
                        if setup:
                            await setup()
                        events.append("work")
                        if during:
                            await during(emit)
                finally:
                    events.append("cleanup")
                    if cleanup:
                        await cleanup()
                    events.append("clean")
            return TurnOutcome(kind="completed", text="Reply")
        except TurnStopped:
            events.append("refused")
            raise
        finally:
            events.append("exit")

    def bridge(*args: Any, emit: SessionUpdateSink, deadline: float, **kwargs: Any) -> TurnOutcome:
        if soft_limit is None:
            return async_to_sync(run)(emit, deadline)
        with soft_limit_after(soft_limit):
            return async_to_sync(run)(emit, deadline)

    with (
        patch.object(SessionRunner, "run_turn", bridge),
        patch.object(PydanticAIRuntime, "session_runner", return_value=SessionRunner()),
    ):
        yield events


def blocked_tool(event: Event, *, entered: Event) -> AsyncWork:
    """Commit a real opening before blocking the task thread inside a dispatched tool."""

    def block(emit: SessionUpdateSink) -> None:
        handle = emit.open_call("blocked", title="wait", raw_input={})
        emit.dispatch(handle, call_id="blocked", tool="wait", args={})
        entered.set()
        assert event.wait(7)

    return sync_to_async(block, thread_sensitive=True)


@contextmanager
def registered(keeper: TurnKeeper, execution: sessions.TurnExecution) -> Iterator[None]:
    keeper.register(execution)
    try:
        yield
    finally:
        keeper.unregister(execution)
