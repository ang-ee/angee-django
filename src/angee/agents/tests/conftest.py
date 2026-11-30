"""Session fixtures backed by the emitted agent models."""

from collections.abc import Iterator
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import actor_context, system_context

from angee.agents.models import AgentLifecycle, RuntimeStatus
from angee.base.testing.packages import addon_fixture_resources as addon_fixture_resources

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")


@pytest.fixture
def session(db: None, capture_tasks: list[Any]) -> Iterator[AgentSession]:
    del db, capture_tasks
    owner = get_user_model().objects.create_user(username="session-user")
    with system_context(reason="test agent session seed"):
        agent = Agent.objects.create(
            name="Session agent",
            owner=owner,
            runtime_class="pydantic",
            lifecycle=AgentLifecycle.READY,
            runtime_status=RuntimeStatus.RUNNING,
        )
    with actor_context(owner):
        yield AgentSession.objects.start(agent, user=owner, context={"label": "Session context"})
