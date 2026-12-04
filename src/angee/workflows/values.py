"""Declaration and settlement values shared by the graph and its Django adapters."""

from enum import StrEnum
from typing import Annotated

from pydantic import StringConstraints

NAME_MAX_LENGTH = 63
"""Maximum length of a workflow declaration name."""

NAME_PATTERN = rf"^[a-z][a-z0-9_]{{0,{NAME_MAX_LENGTH - 1}}}$"
"""Shared declaration syntax for node keys, outcomes and result aliases."""

type Name = Annotated[str, StringConstraints(pattern=NAME_PATTERN)]
type NodeKey = Name
type Outcome = Name

DONE_OUTCOME = "done"
"""The default outcome of a successful step or run."""

ERROR_OUTCOME = "error"
"""The built-in outcome reserved for unsuccessful step settlements."""

CANCELED_OUTCOME = "canceled"
"""The outcome of a run canceled before terminal settlement."""

INTERRUPTED_OUTCOME = "interrupted"
"""The outcome of a run whose executing process stopped before settlement."""

INPUT_SOURCE = "input"
"""The reserved binding source for admitted workflow input."""

ITEM_SOURCE = "item"
"""The reserved binding source for a map body's current item."""


MAP_WAIT_KIND = "map"
"""The wait state a map enters while its body rows settle."""

MAP_FAILED_OUTCOME = "failed"
"""The map outcome that carries partial results after a body failure."""


class StepStatus(StrEnum):
    """Lifecycle of one graph node's execution."""

    READY = "ready"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELED = "canceled"

    @classmethod
    def terminal_values(cls) -> tuple[str, ...]:
        return tuple(str(member) for member in (cls.SUCCEEDED, cls.FAILED, cls.SKIPPED, cls.CANCELED))

    @property
    def has_outcome(self) -> bool:
        """Whether this state records a completed success or failure outcome."""
        return self in {self.SUCCEEDED, self.FAILED}
