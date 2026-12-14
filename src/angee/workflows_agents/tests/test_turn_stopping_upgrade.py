"""Rehearse the project-owned 4a to 4b migration chain on populated tables."""

from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import connection, models, transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState
from django.utils import timezone

from angee.agents.compose_migrations.agents import (
    turn_stopping_constraints,
    turn_stopping_fields,
    turn_stopping_interrupted,
)
from angee.agents.protocol import TURN_INTERRUPTED_MESSAGE
from angee.agents.testing import drivers
from angee.base.testing.migrations import INITIAL, project_history
from angee.jobs.enqueue import celery_app
from angee.workflows_agents.compose_migrations.workflows import turn_stopping_watches
from angee.workflows_agents.tests.test_workflow_agent_steps import start_conversation

pytestmark = pytest.mark.django_db(transaction=True)
AgentTurn = apps.get_model("agents", "AgentTurn")
AgentSession = apps.get_model("agents", "AgentSession")
StepRun = apps.get_model("workflows", "StepRun")
StepWatch = apps.get_model("workflows", "StepWatch")
M1, M2, M3, W1 = "0002_fields", "0003_interrupted", "0004_constraints", "0002_watches"
UNIQUE = "uniq_agents_turn_active_session"


def _old_state() -> ProjectState:
    state = ProjectState.from_apps(apps)
    turn = state.models["agents", "agentturn"]
    for column in ("started_at", "deadline_at", "dispatched_at", "dispatch_expires"):
        del turn.fields[column]
    status = turn.fields["status"].clone()
    status.choices = [(value, label) for value, label in status.choices if value != "stopping"]
    turn.fields["status"] = status
    turn.options["indexes"] = []
    turn.options["constraints"] = [
        *(
            constraint
            for constraint in turn.options["constraints"]
            if constraint.name == "uniq_agents_turn_session_index"
        ),
        models.UniqueConstraint(
            fields=("session",), name=UNIQUE, condition=models.Q(status__in=("running", "awaiting_approval"))
        ),
    ]
    return state


def test_turn_stopping_templates_match_model_state():
    source = _old_state()
    for module in (turn_stopping_fields, turn_stopping_interrupted, turn_stopping_constraints):
        source = module.Migration("test", "agents").mutate_state(source)
    changes = MigrationAutodetector(source, ProjectState.from_apps(apps))._detect_changes()
    assert not changes.get("agents")


@pytest.mark.parametrize("bridge", [False, True], ids=["agents_only", "bridge"])
def test_turn_stopping_upgrade(tmp_path: Path, execution, bridge):
    actor, _ = execution
    with patch.object(celery_app, "send_task"):
        run, first = start_conversation(actor)
        interrupted = drivers.dead_worker(first)
        step = StepRun.system_queryset().get(run=run, node_key="ask")
        watch = StepWatch.system_queryset().get(step_run=step)
        ordinary = first.post("Not governed", actor=actor)
        governed = [first.post(text, actor=actor) for text in ("Retained", "Unreadable")]
        parked_session = AgentSession.objects.start(first.agent, user=actor, actor=actor, context={})
        parked = parked_session.post("Parked", actor=actor)
        drivers.make_parked(parked)
    source = _old_state()
    fields = turn_stopping_fields.Migration(M1, "agents")
    constraints = turn_stopping_constraints.Migration(M3, "agents")
    with connection.schema_editor() as editor:
        constraints.unapply(fields.mutate_state(source), editor)
        fields.unapply(source, editor)
    turns = source.apps.get_model("agents", "AgentTurn")._base_manager
    turns.filter(pk=interrupted.pk).update(attempt=0, claim_token=None)
    watches = source.apps.get_model("workflows", "StepWatch")._base_manager
    watches.filter(pk=watch.pk).update(pending=False)
    records = source.apps.get_model("workflows", "StepRecord")._base_manager
    record = records.get(
        step_run_id=step.pk, object_id=interrupted.pk, content_type_id=watch.content_type_id, operation="created"
    )
    record.pk = None
    record.object_id = governed[0].pk
    record.save(force_insert=True)
    before = timezone.now()
    with project_history(tmp_path) as history:
        history.start(source, "agents", "iam", "contenttypes", "integrate", "integrate_vcs", "workflows")
        history.copy("agents", turn_stopping_fields, M1, {"0000_agents_turn_fence_leaf": INITIAL})
        history.copy("agents", turn_stopping_interrupted, M2, {"0000_turn_stopping_fields": M1})
        history.copy("agents", turn_stopping_constraints, M3, {"0000_turn_stopping_interrupted": M2})
        chain = [("agents", name) for name in (M1, M2, M3)]
        if bridge:
            history.copy(
                "workflows",
                turn_stopping_watches,
                W1,
                {"0000_workflows_leaf": INITIAL, "0000_turn_stopping_constraints": M3},
            )
            chain.append(("workflows", W1))
        plan = MigrationExecutor(connection).migration_plan([chain[-1]])
        assert [(migration.app_label, migration.name) for migration, _ in plan] == chain
        history.migrate(*chain[-1])
        assert all(history.applied(*target) for target in chain)
    interrupted.refresh_from_db()
    first.refresh_from_db()
    parked.refresh_from_db()
    ordinary.refresh_from_db()
    watch.refresh_from_db()
    assert (interrupted.status, interrupted.error, first.status) == ("failed", TURN_INTERRUPTED_MESSAGE, "error")
    assert parked.status == "awaiting_approval"
    assert ordinary.status == "pending" and ordinary.dispatch_expires is None
    assert watch.pending is bridge
    governed[0].refresh_from_db()
    expected = datetime.fromisoformat(step.state["deadline"]) if bridge else None
    assert governed[0].dispatch_expires == expected
    with connection.cursor() as cursor:
        installed = connection.introspection.get_constraints(cursor, AgentTurn._meta.db_table)
    assert {UNIQUE, "agents_turn_claim_columns", "agents_turn_claimed", "agents_turn_pending"} <= installed.keys()
    current = ProjectState.from_apps(apps).apps
    with connection.schema_editor() as editor:
        turn_stopping_interrupted.classify_interrupted_turns(current, editor)
        if bridge:
            record.pk = None
            record.object_id = governed[1].pk
            record.save(force_insert=True)
            current.get_model("workflows", "StepRun")._base_manager.filter(pk=step.pk).update(state={})
            turn_stopping_watches.latch_and_govern(current, editor)
            governed[1].refresh_from_db()
            assert before <= governed[1].dispatch_expires <= timezone.now()
            turn_stopping_watches.latch_and_govern(current, editor)
    governed[0].refresh_from_db()
    assert governed[0].dispatch_expires == expected
    assert AgentTurn.system_queryset().get(pk=interrupted.pk).updated_at == interrupted.updated_at


def _verify():
    sql = Path(turn_stopping_fields.__file__).with_name("turn_stopping_verify.sql").read_text()
    # Execute the shipped statements, supplying psql's two variables through the test connection.
    schema, guard, queries = sql.split("\\gset")
    main, branches = queries.split("\\if :bridge")
    bridge, absent = branches.removesuffix("\\endif\n").split("\\else")
    results = {}
    with connection.cursor() as cursor:
        cursor.execute(schema)
        host = connection.ops.quote_name(cursor.fetchone()[0])
        cursor.execute(guard.replace(':"host"', host))
        present = cursor.fetchone()[0]
        for query in (main, bridge if present else absent):
            cursor.execute(query.replace(':"host"', host))
            results.update({check: (ok, detail) for check, ok, detail in cursor.fetchall()})
    return results


@pytest.mark.skipif(connection.vendor != "postgresql", reason="requires PostgreSQL catalogs")
def test_verify_sql_passes_on_the_migrated_schema():
    checks = _verify()
    assert len(checks) == 10 and all(ok for ok, _ in checks.values()), checks
    assert checks["watches"] == checks["governed_legacy"] == (True, "0")


@pytest.mark.skipif(connection.vendor != "postgresql", reason="requires PostgreSQL catalogs")
@pytest.mark.parametrize(
    ("name", "check"),
    [
        ("agents_turn_claim_columns", "claim_check"),
        (UNIQUE, "active_unique"),
        ("agents_turn_claimed", "sweep_indexes"),
        ("agents_turn_pending", "sweep_indexes"),
    ],
    ids=["claim", "unique", "index", "pending"],
)
def test_verify_sql_rejects_a_wrong_predicate(name, check):
    index = check == "sweep_indexes"
    objects = AgentTurn._meta.indexes if index else AgentTurn._meta.constraints
    original = next(item for item in objects if item.name == name)
    wrong = original.clone()
    # Change only the predicate, leaving the object name, key and other checks intact.
    if check == "claim_check":
        wrong.condition = ~models.Q(status="running") | models.Q(
            attempt__gte=1, claim_token__isnull=False, deadline_at__isnull=False, started_at__isnull=False
        )
    elif check == "active_unique":
        wrong.condition = models.Q(status__in=("running", "awaiting_approval"))
    else:
        wrong.condition = models.Q(status="running")
    with transaction.atomic():
        with connection.schema_editor() as editor:
            if index:
                editor.remove_index(AgentTurn, original)
                editor.add_index(AgentTurn, wrong)
            else:
                editor.remove_constraint(AgentTurn, original)
                editor.add_constraint(AgentTurn, wrong)
        assert not _verify()[check][0]
        transaction.set_rollback(True)
