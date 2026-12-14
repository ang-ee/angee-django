"""Provider-boundary fakes shared by persisted chat and ACP test suites."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import OperationalError, connection, transaction
from django.db.models.functions import Now
from rebac import actor_context, current_actor, system_context

from angee.agents import models, tasks
from angee.agents.runners import SessionRunner, SessionUpdateSink, TurnOutcome
from angee.agents.signals import govern_turns, turn_admission
from angee.agents_runtime_pydantic.runtime import PydanticAIRuntime
from angee.base import serialization
from angee.base.testing.locks import submit
from angee.graphql import publishing
from angee.jobs.enqueue import celery_app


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

    def __call__(self, update: dict[str, Any]) -> None:
        self.append(update)

    def record_usage(self, usage: Mapping[str, int]) -> None:
        self.usage = dict(usage)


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
