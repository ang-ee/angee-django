"""Exercise the real runner scope with a supplied model and catalogue."""

from typing import Any

from django.utils import timezone

from angee.agents.runners import SessionUpdateSink, TurnOutcome
from angee.agents_runtime_pydantic.runner import PydanticAISessionRunner, _PreparedTurn


async def run_prepared(
    *,
    emit: SessionUpdateSink,
    deadline: float,
    runner_class: type[PydanticAISessionRunner] = PydanticAISessionRunner,
    **inputs: Any,
) -> TurnOutcome:
    inputs.setdefault("zone", timezone.get_current_timezone())
    return await runner_class()._run_async(lambda: _PreparedTurn(**inputs), emit=emit, deadline=deadline)
