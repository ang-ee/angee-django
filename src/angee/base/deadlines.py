"""Opt-in deadlines shared by best-effort effects registered during recovery."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic


@dataclass(slots=True)
class EffectDeadline:
    """Budget and failures shared by one phase's after-commit callbacks."""

    until: float
    failed: set[str] = field(default_factory=set)
    skipped: int = 0

    def remaining(self, kind: str) -> float | None:
        """Charge one skip if this kind has failed or the phase has ended."""
        left = self.until - monotonic()
        if kind in self.failed or left <= 0:
            self.skipped += 1
            return None
        return left


effect_deadline: ContextVar[EffectDeadline | None] = ContextVar("angee_effect_deadline", default=None)


@contextmanager
def bounded_effects(until: float) -> Iterator[EffectDeadline]:
    """Give effects registered here the same monotonic deadline, including after this scope exits."""
    deadline = EffectDeadline(until)
    token = effect_deadline.set(deadline)
    try:
        yield deadline
    finally:
        effect_deadline.reset(token)
