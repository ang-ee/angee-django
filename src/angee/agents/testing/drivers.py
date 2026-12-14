"""Provider-boundary fakes shared by persisted chat and ACP test suites."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from rebac import actor_context, current_actor, system_context

from angee.agents import models
from angee.agents.runners import SessionRunner, SessionUpdateSink, TurnOutcome
from angee.agents_runtime_pydantic.runtime import PydanticAIRuntime
from angee.base import serialization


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
    with system_context(reason="fixtures.load"):
        type(turn).objects.filter(pk=turn.pk).owner_update(status=models.TurnStatus.AWAITING_APPROVAL)
        turn.refresh_from_db()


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
