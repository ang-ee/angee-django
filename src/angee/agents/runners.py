"""Runtime-neutral contract for executing one persisted agent turn.

The agents addon owns the session runner seam but no implementation. Provider
addons return ACP-shaped updates through the caller-supplied sink and return
opaque replay state without teaching the catalogue about their SDK types.

A ``tool_call`` update's ``title`` carries the tool key: the called tool's
name, not ACP's display title, and runners do not write ACP's optional
``name``. ``AgentTurn.tool_calls`` reads saved calls by that key. A settled
call's ``status`` is ACP's ``completed`` only when the tool succeeded,
``failed`` otherwise.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol


class SessionUpdateSink(Protocol):
    """Receive progress and confirmed usage before the runner awaits cleanup."""

    def __call__(self, update: dict[str, Any]) -> None: ...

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
