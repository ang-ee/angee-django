"""Exercise the real runner scope with a supplied model and catalogue."""

from typing import Any

from angee.agents.runners import SessionUpdateSink, TurnOutcome
from angee.agents_runtime_pydantic.runner import PydanticAISessionRunner, _PreparedTurn


async def run_prepared(*, emit: SessionUpdateSink, deadline: float, **inputs: Any) -> TurnOutcome:
    return await PydanticAISessionRunner()._run_async(lambda: _PreparedTurn(**inputs), emit=emit, deadline=deadline)
