"""Installed home identity, customization and caller-scoped home projection."""

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.agents.constants import HOME_AGENT_XREF
from angee.agents.testing.schemas import console_schema
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin

Agent = apps.get_model("agents", "Agent")
Resource = apps.get_model("resources", "Resource")
User = get_user_model()

QUERY = "{ home_agent { agent_id agent_name can_chat can_configure can_configure_tools } }"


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
            "can_configure": True, "can_configure_tools": True,
        }
        agent.name = "My Angee"
        agent.instructions = "Deployment instructions."
        agent.save(update_fields=["name", "instructions", "updated_at"])
        again = install()
        assert again.pk == agent.pk
        assert again.name == "My Angee"
        assert again.instructions == "Deployment instructions."


@pytest.mark.django_db
def test_home_requires_call_permission_and_runtime_admission() -> None:
    caller = User.objects.create_user(username="home-caller")
    owner = User.objects.create_user(username="home-owner")
    admin = create_platform_admin("home-container-admin")
    with system_context(reason="test.home.callers"):
        agent = install()
        agent.owner = owner
        agent.runtime_class = "pydantic"
        agent.runtime_status = "running"
        agent.save(update_fields=["owner", "runtime_class", "runtime_status", "updated_at"])
        write_relationships([
            RelationshipTuple(resource=to_object_ref(agent), relation="commenter", subject=to_subject_ref(caller)),
        ])
        Agent.objects.create(name="Newer specialist", owner=caller, runtime_class="pydantic", runtime_status="running")
    assert home(caller) == {
        "agent_id": str(agent.sqid), "agent_name": "Angee", "can_chat": True,
        "can_configure": False, "can_configure_tools": False,
    }
    assert home(owner)["can_configure"] is True
    assert home(owner)["can_configure_tools"] is False
    denied = User.objects.create_user(username="home-denied")
    assert home(denied) is None

    with system_context(reason="test.home.container_runtime"):
        agent.runtime_class = "claude_code"
        agent.service = "angee-home"
        agent.save(update_fields=["runtime_class", "service", "updated_at"])
    assert home(caller)["can_chat"] is False
    assert home(admin)["can_chat"] is True

    with system_context(reason="test.home.deactivate"):
        caller.is_active = False
        caller.save(update_fields=["is_active"])
    assert home(caller) is None
