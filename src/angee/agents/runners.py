"""Runtime-neutral contract for executing one persisted agent turn.

The agents addon owns the session runner seam but no implementation. Provider
addons return ACP-shaped updates through the caller-supplied sink and return
opaque replay state without teaching the catalogue about their SDK types.

A ``tool_call`` update's ``title`` carries the tool key: the called tool's
name, not ACP's display title, and runners do not write ACP's optional
``name``. Only ``open_call`` writes ``in_progress``. No effect starts until
both it and ``dispatch`` return. An unconfirmed effect is reported as
``failed`` with ``_meta["angee/outcome"] = "unknown"``. Read ended turns
through ``AgentTurn.effective_updates()``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Literal, Protocol

type StopReason = Literal[
    "stop", "lost", "denied", "conflict", "unsaved", "uncertain", "invalid", "revoked", "horizon", "shutdown"
]


class TurnStopped(Exception):
    """This attempt must end for the given reason. Runtimes and tool adapters let it propagate."""

    def __init__(self, reason: StopReason) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(eq=False)
class ToolAdmission:
    """Opaque single-use handle. Only the issuing sink sets dispatched."""

    call_id: str
    dispatched: bool = False


@asynccontextmanager
async def _bounded_work(deadline: float) -> AsyncIterator[None]:
    async with asyncio.timeout(deadline - monotonic()):
        yield


@asynccontextmanager
async def bounded_runner(deadline: float) -> AsyncIterator[AbstractAsyncContextManager[None]]:
    """Give a runner without an execution the same absolute deadline."""
    yield _bounded_work(deadline)


class SessionUpdateSink(Protocol):
    """Receive progress and confirmed usage before the runner awaits cleanup."""

    def __call__(self, update: dict[str, Any]) -> None:
        """Emit progress, proposals and results. Only open_call writes an opening.

        Progress may be dropped. Oversized, deeply nested or over-budget payloads
        become TOOL_PAYLOAD_OMITTED while identities, statuses and outcomes survive.
        Overlong call IDs and titles are refused by their encoded JSON text size.
        """

    def recover_result(self, update: dict[str, Any], *, admission: ToolAdmission) -> None:
        """On interrupted delivery, consume only this admission's outstanding reservation, without I/O."""

    def runner(self, deadline: float) -> AbstractAsyncContextManager[AbstractAsyncContextManager[None]]:
        """Enter first inside the runner task. Put setup and work inside the yielded deadline scope.

        For a claimed turn, teardown after work is bounded and protected from Stop and lease loss.
        Publish a buffered answer only after successful teardown and before leaving the runner.
        """

    def require_live(self) -> None:
        """Check local liveness between blocking setup phases, before starting more external work."""

    def open_call(self, call_id: str, *, title: str, raw_input: Any, internal: bool = False) -> ToolAdmission:
        """Commit this opening or raise TurnStopped. Only SDK-internal reads may omit dispatch."""

    def checkpoint(self) -> None:
        """Before a model request, require a live running claim and its governor's approval."""

    def dispatch(self, admission: ToolAdmission | None, *, call_id: str, tool: str, args: Mapping[str, Any]) -> None:
        """Consume this exact invocation's admission after blocking preparation."""

    def guard_mutation(self, *, admission: ToolAdmission) -> None:
        """Guard native commit. A terminal refusal withdraws the call."""

    def record_usage(self, usage: Mapping[str, int]) -> None: ...


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """Runtime-neutral result of one bounded agent turn."""

    kind: Literal["completed", "needs_approval", "failed"]
    usage: dict[str, int] = field(default_factory=dict)
    approval_requests: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    """Public refusal composed by the runtime; never raw provider exception text."""
    text: str = ""
    output: Any = None
    """The object answer of a turn posted with an output schema."""
    replay_state: Any = field(default_factory=list)


class SessionRunner:
    """Execute turns for one runtime without owning persistence or scheduling."""

    def run_turn(
        self,
        session: Any,
        turn: Any,
        *,
        deferred_results: list[Mapping[str, Any]],
        emit: SessionUpdateSink,
        deadline: float,
    ) -> TurnOutcome:
        """Run one turn before the absolute monotonic deadline and return its outcome."""

        raise NotImplementedError
