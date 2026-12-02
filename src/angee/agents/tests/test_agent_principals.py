"""Tests for Angee principal identities."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context, to_subject_ref

from angee.base.permissions import actor_user_id
from angee.integrate_vcs.testing import REPOS, make_vcs_bridge

Agent = apps.get_model("agents", "Agent")
User = get_user_model()


def test_agent_principal_subject_is_its_service_user(db: None) -> None:
    """An agent acts as its linked non-login user, not as its owner."""

    owner = User.objects.create_user(username="principal-owner", email="principal@example.com")
    with system_context(reason="test.agent.principal_subject"):
        agent = Agent.objects.create(name="Principal", owner=owner)

    subject = agent.principal_subject()

    assert subject == to_subject_ref(agent.user)
    assert subject.subject_id == str(agent.user_id)
    assert subject != to_subject_ref(owner)
    with CaptureQueriesContext(connection) as captured:
        assert actor_user_id(subject) == agent.user_id
    assert captured.captured_queries == []


def test_agent_create_materializes_service_user(db: None) -> None:
    """Agent rows own a linked non-login service user for FK attribution."""

    owner = User.objects.create_user(username="principal-owner-create", email="principal-create@example.com")
    with system_context(reason="test.agent.service_user.create"):
        agent = Agent.objects.create(name="Principal Service", owner=owner)

    assert agent.user_id is not None
    with system_context(reason="test.agent.service_user.assert_create"):
        service_user = User.objects.get(pk=agent.user_id)
    assert service_user.username == f"agent-{agent.sqid}"
    assert service_user.kind == "service"
    assert service_user.first_name == "Principal Service"
    assert service_user.last_name == ""
    assert service_user.is_active is True
    assert not service_user.has_usable_password()


def test_agent_rename_resyncs_service_user_label(db: None) -> None:
    """Renaming an agent keeps its service user's display name in sync."""

    owner = User.objects.create_user(username="principal-owner-rename", email="principal-rename@example.com")
    with system_context(reason="test.agent.service_user.rename"):
        agent = Agent.objects.create(name="Before Rename", owner=owner)
        agent.name = "After Rename"
        agent.save(update_fields=["name"])

    with system_context(reason="test.agent.service_user.assert_rename"):
        service_user = User.objects.get(pk=agent.user_id)
    assert service_user.username == f"agent-{agent.sqid}"
    assert service_user.first_name == "After Rename"


def test_agent_full_save_without_name_change_does_not_touch_service_user(
    db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A no-op agent save must not query or update the service-user row."""

    owner = User.objects.create_user(username="principal-owner-noop", email="principal-noop@example.com")
    with system_context(reason="test.agent.service_user.noop_setup"):
        agent = Agent.objects.create(name="Noop Save", owner=owner)

    def unexpected_sync(agent: object) -> None:
        raise AssertionError("A no-op full save must not reconcile reader membership.")

    monkeypatch.setattr("angee.agents.models.sync_resource_reader_role", unexpected_sync)

    user_table = User._meta.db_table
    with CaptureQueriesContext(connection) as captured:
        with system_context(reason="test.agent.service_user.noop_save"):
            agent.save()

    assert all(user_table not in query["sql"] for query in captured.captured_queries)


def test_agent_create_rolls_back_when_service_user_sync_fails(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agent creation and service-user sync commit or roll back together."""

    owner = User.objects.create_user(username="principal-owner-rollback", email="principal-rollback@example.com")

    def fail_sync(agent: object) -> object:
        raise RuntimeError("sync failed")

    monkeypatch.setattr(Agent, "sync_service_user", fail_sync)

    with pytest.raises(RuntimeError, match="sync failed"):
        with system_context(reason="test.agent.service_user.rollback"):
            Agent.objects.create(name="Half Created", owner=owner)

    with system_context(reason="test.agent.service_user.assert_rollback"):
        assert not Agent._base_manager.filter(name="Half Created").exists()


def test_agent_deprovision_keeps_service_user_active_and_rename_preserves_it(
    db: None,
) -> None:
    """Deprovision is reversible; it does not own the service-user active flag."""

    owner = User.objects.create_user(username="principal-owner-deprovision", email="principal-deprovision@example.com")
    with system_context(reason="test.agent.service_user.deprovision"):
        agent = Agent.objects.create(name="Before Deprovision Rename", owner=owner)
        user_id = agent.user_id
        agent.mark_deprovisioned()

    with system_context(reason="test.agent.service_user.assert_deprovision_active"):
        assert User.objects.get(pk=user_id).is_active is True

    with system_context(reason="test.agent.service_user.rename_after_deprovision"):
        agent.name = "After Deprovision Rename"
        agent.save(update_fields=["name"])

    with system_context(reason="test.agent.service_user.assert_rename_active"):
        service_user = User.objects.get(pk=user_id)
    assert service_user.first_name == "After Deprovision Rename"
    assert service_user.is_active is True


def test_agent_instance_delete_deactivates_service_user(db: None) -> None:
    """Deleting an agent deactivates its service principal."""

    owner = User.objects.create_user(username="principal-owner-delete", email="principal-delete@example.com")
    with system_context(reason="test.agent.service_user.delete"):
        agent = Agent.objects.create(name="Deleted", owner=owner)
        user_id = agent.user_id
        agent.delete()

    with system_context(reason="test.agent.service_user.assert_delete"):
        assert User.objects.get(pk=user_id).is_active is False


def test_agent_owner_delete_clears_ownership_and_keeps_the_service_user(db: None) -> None:
    """Deleting the owner clears it and leaves the agent and its active principal to administrators."""

    owner = User.objects.create_user(username="principal-owner-cleared", email="principal-cleared@example.com")
    with system_context(reason="test.agent.service_user.owner_delete_setup"):
        agent = Agent.objects.create(name="Owner Deleted", owner=owner)
        user_id = agent.user_id
        owner.delete()

    with system_context(reason="test.agent.service_user.assert_owner_delete"):
        agent.refresh_from_db()
        assert agent.owner_id is None
        assert User.objects.get(pk=user_id).is_active is True


def test_agent_bulk_delete_deactivates_service_user(db: None) -> None:
    """Bulk queryset deletes still deactivate service users through post_delete."""

    owner = User.objects.create_user(username="principal-owner-bulk", email="principal-bulk@example.com")
    with system_context(reason="test.agent.service_user.bulk_setup"):
        agent = Agent.objects.create(name="Bulk Deleted", owner=owner)
        user_id = agent.user_id
        Agent.objects.filter(pk=agent.pk).delete()

    with system_context(reason="test.agent.service_user.assert_bulk"):
        assert User.objects.get(pk=user_id).is_active is False


def test_service_user_sync_adopts_and_relabels_its_stable_username(db: None) -> None:
    """A saved row without a link adopts the user its stable username names, relabelled as a service."""

    owner = User.objects.create_user(username="principal-owner-adopt", email="principal-adopt@example.com")
    with system_context(reason="test.agent.service_user.adopt"):
        agent = Agent.objects.create(name="Adopting", owner=owner)
        previous = agent.user_id
        Agent._base_manager.filter(pk=agent.pk).update(user_id=None)
        agent.refresh_from_db()
        User._base_manager.filter(pk=previous).update(first_name="Stale", email="stale@example.com")
        user = agent.sync_service_user()

    assert user.pk == previous
    assert Agent._base_manager.get(pk=agent.pk).user_id == previous
    with system_context(reason="test.agent.service_user.assert_adopt"):
        adopted = User.objects.get(pk=previous)
    assert (adopted.username, adopted.first_name, adopted.email, adopted.kind) == (
        f"agent-{agent.sqid}", "Adopting", "", "service",
    )
    assert not adopted.has_usable_password()



def test_template_instantiation_is_idempotent_and_keeps_each_principal_independent(db: None) -> None:
    first = User.objects.create_user(username="template-first-owner")
    second = User.objects.create_user(username="template-second-owner")
    outsider = User.objects.create_user(username="template-stranger")
    credential = apps.get_model("integrate", "Credential")
    bridge = make_vcs_bridge("template-private-selection", config={"stub_repos": REPOS})
    bridge.discover_repositories()
    with system_context(reason="tests.agents.template_setup"):
        template = Agent.objects.create(
            name="Template", instructions="Curated instructions", is_template=True, runtime_class="pydantic",
            inference_credential=credential.objects.create_local_credential(
                first, kind="static_token", name="Template override", material={"api_key": "invented"},
            ),
            workspace_inputs={"secret": "not a template default"},
        )
        repository = bridge.repositories.get(name="acme/widgets")
        source = apps.get_model("integrate_vcs", "Source").objects.create(
            repository=repository, kind="skill", path="skills",
        )
        skill = apps.get_model("agents", "Skill").objects.create(source=source, name="Curated")
        server = apps.get_model("agents", "MCPServer").objects.create(
            name="Private template MCP", url="https://tools.example.test/mcp",
        )
        tool = apps.get_model("agents", "MCPTool").objects.create(server=server, name="curated_lookup")
        template.skills.add(skill)
        template.mcp_servers.add(server)
        template.mcp_tools.add(tool)
        for user in (first, second):
            template.system_grant_record_access("instantiator", user)
        template.system_grant_record_access("caller", outsider)

    for selected in (skill, server, tool):
        assert not selected.with_actor(first).has_access("read")
    assert not tool.has_access("use")

    with pytest.raises(PermissionDenied):
        Agent.objects.create_from_template(template, idempotency_key="first", actor=outsider)
    one = Agent.objects.create_from_template(template, idempotency_key="first", actor=first)
    repeated = Agent.objects.create_from_template(template, idempotency_key="first", actor=first)
    two = Agent.objects.create_from_template(template, idempotency_key="first", actor=second)
    assert repeated.pk == one.pk
    assert one.pk != two.pk
    assert len({template.user_id, one.user_id, two.user_id}) == 3
    assert (one.owner_id, two.owner_id) == (first.pk, second.pk)
    assert one.instructions == template.instructions
    assert one.inference_credential_id is None
    assert one.workspace_inputs == {}
    assert not one.is_template
    with system_context(reason="tests.agents.template_selections"):
        instances = list(Agent.objects.filter(pk__in=[one.pk, two.pk]))
        for instance in instances:
            assert list(instance.skills.values_list("pk", flat=True)) == [skill.pk]
            assert list(instance.mcp_servers.values_list("pk", flat=True)) == [server.pk]
            assert list(instance.mcp_tools.values_list("pk", flat=True)) == [tool.pk]
    for instance in instances:
        assert tool.with_actor(instance.principal_subject()).has_access("use")
    with actor_context(outsider):
        assert not Agent.objects.with_action("call").filter(pk=one.pk).exists()
    with actor_context(first), pytest.raises(PermissionDenied):
        one.runtime_class = "none"
        one.save(update_fields=["runtime_class"])
