"""A populated host upgrades the caller-bound histories through native migrations."""

from pathlib import Path

import pytest
from django.apps import apps
from django.core.management.base import CommandError
from django.db import connection, migrations, models
from django.db.migrations.state import ProjectState
from django.db.models import QuerySet
from rebac import actor_context, system_context
from rebac.models import active_relationship_model

from angee.agents.compose_migrations.agents import agent_principals, agent_runtime_history
from angee.base.checks import check_stored_impl_keys
from angee.base.testing.migrations import INITIAL, project_history
from angee.iam.testing import create_platform_admin, create_user

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
_COPY = "0002_agent_principals"
_PINS = {"0000_agents_leaf": INITIAL, "0010_caveat_key_database_default": INITIAL}
_AGENT_HISTORY_FIELDS = ("pk", "id", "name", "history_date", "history_type", "history_user_id", "changeset_id")


def _columns() -> set[str]:
    with connection.cursor() as cursor:
        return {
            column.name
            for column in connection.introspection.get_table_description(cursor, AgentSession._meta.db_table)
        }


def _seed_retired_history(state: ProjectState, agent_id: int) -> QuerySet:
    rows = state.apps.get_model("agents", "HistoricalAgent")._base_manager.filter(id=agent_id)
    assert rows.update(runtime_class="pydantic_user")
    return rows


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("declared_drop", [True, False])
def test_native_upgrade_retires_only_caller_bound_sessions(
    tmp_path: Path, declared_drop: bool,
) -> None:
    caller = create_user("retained-caller")
    denied = create_user("no-longer-caller")
    admin = create_platform_admin("history-operator")
    state = ProjectState.from_apps(apps)
    migrations.AddField(
        "agentsession", "protected_deployment", models.JSONField(default=None, null=True, editable=False),
    ).state_forwards("agents", state)
    historical_session = state.apps.get_model("agents", "AgentSession")
    historical_agent = state.apps.get_model("agents", "Agent")
    binding = historical_session._meta.get_field("protected_deployment")

    with connection.schema_editor() as editor:
        editor.add_field(historical_session, binding)
    try:
        with system_context(reason="test.agents.principals.upgrade"):
            agent = Agent.objects.create(name="Old protected agent", owner=caller, runtime_class="pydantic")
            ordinary_agent = Agent.objects.create(name="Existing service agent", owner=caller)
            historical_agent._base_manager.filter(pk=agent.pk).update(
                runtime_class=models.Value("pydantic_user", output_field=models.CharField()),
            )
            snapshots = _seed_retired_history(state, agent.pk)
            audit = list(snapshots.order_by("pk").values_list(*_AGENT_HISTORY_FIELDS))
            rows = historical_session._base_manager
            protected = rows.create(
                agent_id=agent.pk, user_id=caller.pk, status="running",
                protected_deployment={"native_model": "old-bound-model"},
                context={"view": "Retained context"},
                replay_state=[{"old": "Private replay"}],
            )
            inaccessible = rows.create(
                agent_id=agent.pk, user_id=denied.pk, status="idle",
                protected_deployment={"native_model": "old-bound-model"},
            )
            ordinary = rows.create(agent_id=ordinary_agent.pk, user_id=caller.pk, status="idle")
            AgentTurn.objects.bulk_create([
                AgentTurn(
                    session_id=protected.pk, index=1, prompt="Previous prompt",
                    status="completed", text="Retained answer",
                ),
                AgentTurn(session_id=protected.pk, index=2, prompt="Running prompt", status="running"),
                AgentTurn(session_id=protected.pk, index=3, prompt="Pending prompt", status="pending"),
                AgentTurn(session_id=ordinary.pk, index=1, prompt="Ordinary prompt", status="pending"),
            ])

            with project_history(tmp_path) as history:
                history.start(state, "agents", "rebac", "iam", "contenttypes", "integrate", "integrate_vcs")
                history.copy("agents", agent_principals, _COPY, _PINS, declarations=declared_drop)
                if not declared_drop:
                    with pytest.raises(CommandError, match="unsafe migration drop"):
                        history.migrate("agents", _COPY)
                    assert not history.applied("agents", _COPY)
                    assert rows.get(pk=protected.pk).status == "running"
                    assert set(snapshots.values_list("runtime_class", flat=True)) == {"pydantic_user"}
                    assert "protected_deployment" in _columns()
                    return

                history.migrate("agents", _COPY)
                assert history.applied("agents", _COPY)
                assert "protected_deployment" not in _columns()

            assert Agent.objects.get(pk=agent.pk).runtime_class == "pydantic_restricted"
            assert set(snapshots.values_list("runtime_class", flat=True)) == {"pydantic_restricted"}
            assert list(snapshots.order_by("pk").values_list(*_AGENT_HISTORY_FIELDS)) == audit
            migrated = AgentSession.objects.in_bulk([protected.pk, ordinary.pk, inaccessible.pk])
            assert migrated[protected.pk].status == migrated[inaccessible.pk].status == "closed"
            assert migrated[ordinary.pk].status == "idle"
            assert migrated[protected.pk].replay_state == [{"old": "Private replay"}]
            assert list(AgentTurn.objects.filter(session_id=protected.pk).order_by("index").values_list(
                "status", "text",
            )) == [("completed", "Retained answer"), ("canceled", ""), ("canceled", "")]
            assert AgentTurn.objects.get(session_id=ordinary.pk).status == "pending"
            grant_rows = active_relationship_model().objects.filter(
                resource_type="agents/session", resource_id=str(protected.pk),
            ).wire_projection().values_list("relation", "subject_type", "subject_id")
            assert set(grant_rows) == {
                ("reader", "auth/user", str(caller.pk)),
                ("inspector", "auth/user", str(caller.pk)),
            }
        with actor_context(caller):
            retained = AgentSession.objects.get(pk=protected.pk)
            assert retained.has_access("inspect") and not retained.has_access("share")
        with actor_context(admin):
            assert set(AgentSession.objects.values_list("pk", flat=True)) == {ordinary.pk}
        with actor_context(agent.principal_subject()):
            assert not AgentSession.objects.filter(pk=protected.pk).exists()
        with actor_context(denied):
            assert not AgentSession.objects.exists()
    finally:
        if "protected_deployment" in _columns():
            with connection.schema_editor() as editor:
                editor.remove_field(historical_session, binding)


@pytest.mark.django_db(transaction=True)
def test_followup_repairs_history_after_the_session_upgrade(tmp_path: Path) -> None:
    caller = create_user("runtime-history-caller")
    state = ProjectState.from_apps(apps)
    config = apps.get_app_config("agents")
    name = "0002_agent_runtime_history"
    with system_context(reason="test.agents.principals.repair_runtime_history"):
        agent = Agent.objects.create(name="Translated live agent", owner=caller, runtime_class="pydantic_restricted")
        unrelated = Agent.objects.create(name="Another agent", owner=caller, runtime_class="pydantic")
        snapshots = _seed_retired_history(state, agent.pk)
        audit = list(snapshots.order_by("pk").values_list(*_AGENT_HISTORY_FIELDS))
        errors = check_stored_impl_keys(app_configs=[config], databases=[connection.alias])
        assert [(error.id, error.obj._meta.object_name) for error in errors] == [("angee.E052", "HistoricalAgent")]

        with project_history(tmp_path) as history:
            history.start(state, "agents", "iam", "contenttypes", "integrate", "integrate_vcs")
            history.copy("agents", agent_runtime_history, name, {"0000_agents_principals_leaf": INITIAL})
            history.migrate("agents", name)
            assert history.applied("agents", name)

        assert not check_stored_impl_keys(app_configs=[config], databases=[connection.alias])
        assert Agent.objects.get(pk=agent.pk).runtime_class == "pydantic_restricted"
        assert set(snapshots.values_list("runtime_class", flat=True)) == {"pydantic_restricted"}
        assert list(snapshots.order_by("pk").values_list(*_AGENT_HISTORY_FIELDS)) == audit
        all_snapshots = state.apps.get_model("agents", "HistoricalAgent")._base_manager
        assert set(all_snapshots.filter(id=unrelated.pk).values_list("runtime_class", flat=True)) == {"pydantic"}
