"""Installed home identity, customization and caller-scoped home projection."""

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.agents.constants import HOME_AGENT_XREF
from angee.agents.testing.schemas import console_schema
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
Resource = apps.get_model("resources", "Resource")
User = get_user_model()

QUERY = "{ home_agent { agent_id agent_name can_chat can_configure session_id } }"


def install() -> Any:
    Resource.objects.load_addons([apps.get_app_config("agents")], tiers=[Resource.Tier.INSTALL])
    return Resource.objects.resolve(HOME_AGENT_XREF, model=Agent)


def home(user: Any) -> Any:
    return result_data(execute_schema(console_schema(), QUERY, user=user))["home_agent"]


@pytest.mark.django_db
def test_home_install_preserves_configuration_and_identity() -> None:
    admin = create_platform_admin("home-admin")
    with system_context(reason="test.home.install"):
        agent = install()
        assert agent.name == "Angee"
        assert agent.model_id is None
        assert not agent.resource_reader
        assert agent.lifecycle == "draft"
        assert home(admin) == {
            "agent_id": str(agent.sqid), "agent_name": "Angee", "can_chat": False,
            "can_configure": True, "session_id": None,
        }
        agent.name = "My Angee"
        agent.instructions = "Deployment instructions."
        agent.save(update_fields=["name", "instructions", "updated_at"])
        again = install()
        assert again.pk == agent.pk
        assert again.name == "My Angee"
        assert again.instructions == "Deployment instructions."


@pytest.mark.django_db
def test_home_requires_call_access_and_keeps_each_callers_session() -> None:
    caller = User.objects.create_user(username="home-caller")
    other = User.objects.create_user(username="home-other")
    with system_context(reason="test.home.callers"):
        agent = install()
        agent.runtime_class = "pydantic"
        agent.runtime_status = "running"
        agent.save(update_fields=["runtime_class", "runtime_status", "updated_at"])
        write_relationships([
            RelationshipTuple(resource=to_object_ref(agent), relation="caller", subject=to_subject_ref(caller)),
            RelationshipTuple(resource=to_object_ref(agent), relation="caller", subject=to_subject_ref(other)),
        ])
        Agent.objects.create(name="Newer specialist", owner=caller, runtime_class="pydantic", runtime_status="running")
    with actor_context(caller):
        mine = AgentSession.objects.start(agent, user=caller, context={})
    with actor_context(other):
        theirs = AgentSession.objects.start(agent, user=other, context={})
    assert home(caller) == {
        "agent_id": str(agent.sqid), "agent_name": "Angee", "can_chat": True,
        "can_configure": False, "session_id": str(mine.sqid),
    }
    assert home(other)["session_id"] == str(theirs.sqid)
    denied = User.objects.create_user(username="home-denied")
    assert home(denied) is None
    with system_context(reason="test.home.deactivate"):
        caller.is_active = False
        caller.save(update_fields=["is_active"])
    assert home(caller) is None
