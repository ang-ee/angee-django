"""A populated host upgrades the caller-bound histories through native migrations."""

from pathlib import Path

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.state import ProjectState
from django.db.models import QuerySet
from rebac import system_context

from angee.agents.compose_migrations.agents import agent_runtime_history
from angee.base.checks import check_stored_impl_keys
from angee.base.testing.migrations import INITIAL, project_history
from angee.iam.testing import create_user

Agent = apps.get_model("agents", "Agent")
_AGENT_HISTORY_FIELDS = ("pk", "id", "name", "history_date", "history_type", "history_user_id", "changeset_id")


def _seed_retired_history(state: ProjectState, agent_id: int) -> QuerySet:
    rows = state.apps.get_model("agents", "HistoricalAgent")._base_manager.filter(id=agent_id)
    assert rows.update(runtime_class="pydantic_user")
    return rows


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
