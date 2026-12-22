"""Rehearse the project-owned 4a to 4c migration chain on populated tables."""

from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import connection, models, transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState
from django.utils import timezone

from angee.agents.compose_migrations.agents import (
    turn_admission_delivery_window,
    turn_admission_fields,
    turn_stopping_constraints,
    turn_stopping_fields,
    turn_stopping_interrupted,
)
from angee.agents.protocol import TURN_INTERRUPTED_MESSAGE
from angee.agents.testing import drivers
from angee.base.testing.migrations import INITIAL, ProjectHistory, project_history
from angee.jobs.enqueue import celery_app
from angee.workflows.compose_migrations.workflows import run_generation
from angee.workflows_agents.compose_migrations.workflows import turn_admission_disposition, turn_stopping_watches
from angee.workflows_agents.tests.test_workflow_agent_steps import start_conversation

pytestmark = pytest.mark.django_db(transaction=True)
AgentTurn = apps.get_model("agents", "AgentTurn")
AgentSession = apps.get_model("agents", "AgentSession")
StepRun = apps.get_model("workflows", "StepRun")
StepWatch = apps.get_model("workflows", "StepWatch")
M1, M2, M3, W1 = "0002_fields", "0003_interrupted", "0004_constraints", "0002_watches"
UNIQUE = "uniq_agents_turn_active_session"
A1, G1, W2, A2 = "0005_admission", "0003_generation", "0004_disposition", "0006_window"


def _pre_admission() -> ProjectState:
    state = ProjectState.from_apps(apps)
    del state.models["workflows", "workflowrun"].fields["generation"]
    turn = state.models["agents", "agentturn"]
    for column in (
        "admission_content_type",
        "admission_object_id",
        "admission_generation",
        "admission_deadline",
        "admission_refusal",
    ):
        del turn.fields[column]
    return state


def _state_4a() -> ProjectState:
    state = _pre_admission()
    turn = state.models["agents", "agentturn"]
    for column in ("started_at", "deadline_at", "dispatched_at"):
        del turn.fields[column]
    status = turn.fields["status"].clone()
    status.choices = [(value, label) for value, label in status.choices if value != "stopping"]
    turn.fields["status"] = status
    turn.options["indexes"] = []
    turn.options["constraints"] = [
        *(
            constraint
            for constraint in turn.options["constraints"]
            if constraint.name in ("uniq_agents_turn_session_index", "uniq_agents_turn_session_external_id")
        ),
        models.UniqueConstraint(
            fields=("session",), name=UNIQUE, condition=models.Q(status__in=("running", "awaiting_approval"))
        ),
    ]
    return state


def _state_4b() -> ProjectState:
    state = _pre_admission()
    state.models["agents", "agentturn"].fields["dispatch_expires"] = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
    )
    return state


def _restore_schema(*, direct: bool, bridge: bool = True) -> ProjectState:
    """Strip 4c from a populated test host, and strip 4b as well for a direct upgrade."""

    old = _state_4b()
    turn = old.apps.get_model("agents", "AgentTurn")
    with connection.schema_editor() as editor:
        editor.add_field(turn, turn._meta.get_field("dispatch_expires"))
        turn_admission_fields.Migration(A1, "agents").unapply(old, editor)
        if bridge:
            run_generation.Migration(G1, "workflows").unapply(old, editor)
        if direct:
            old = _state_4a()
            fields = turn_stopping_fields.Migration(M1, "agents")
            turn_stopping_constraints.Migration(M3, "agents").unapply(fields.mutate_state(old), editor)
            fields.unapply(old, editor)
    return old


def _install(history: ProjectHistory, *, bridge: bool, direct: bool, disposition: bool = True) -> None:

    state = _state_4a()
    if not bridge:
        # An empty history keeps Django from injecting the test host's relation-free real models.
        state.models = {key: model for key, model in state.models.items() if key[0] != "workflows"}
    history.start(state, "agents", "iam", "contenttypes", "integrate", "integrate_vcs", "workflows")
    history.copy("agents", turn_stopping_fields, M1, {"0000_agents_turn_fence_leaf": INITIAL})
    history.copy("agents", turn_stopping_interrupted, M2, {"0000_turn_stopping_fields": M1})
    history.copy("agents", turn_stopping_constraints, M3, {"0000_turn_stopping_interrupted": M2})
    history.copy(
        "agents",
        turn_admission_fields,
        A1,
        {
            "0000_turn_stopping_constraints": M3,
            "0002_remove_content_type_name": INITIAL,
        },
    )
    if bridge:
        history.copy(
            "workflows",
            turn_stopping_watches,
            W1,
            {
                "0000_workflows_leaf": INITIAL,
                "0000_turn_stopping_constraints": M3,
            },
        )
        history.copy("workflows", run_generation, G1, {"0000_workflows_leaf": W1})
        if disposition:
            history.copy(
                "workflows",
                turn_admission_disposition,
                W2,
                {
                    "0000_turn_admission_fields": A1,
                    "0000_run_generation": G1,
                    "0000_turn_stopping_fields": M1,
                },
            )
    history.copy(
        "agents",
        turn_admission_delivery_window,
        A2,
        {
            "0000_turn_admission_fields": A1,
            "0000_turn_admission_disposition": W2 if bridge and disposition else "",
        },
    )
    if not direct:
        recorder = MigrationRecorder(connection)
        for name in (M1, M2, M3):
            recorder.record_applied("agents", name)
        if bridge:
            recorder.record_applied("workflows", W1)


def test_turn_stopping_templates_match_model_state():
    source = _state_4a()
    for module in (turn_stopping_fields, turn_stopping_interrupted, turn_stopping_constraints):
        source = module.Migration("test", "agents").mutate_state(source)
    assert not MigrationAutodetector(source, _state_4b())._detect_changes().get("agents")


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
    source = _restore_schema(direct=True, bridge=bridge)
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
        _install(history, bridge=bridge, direct=True)
        history.migrate(*(("workflows", W1) if bridge else ("agents", M3)))
        current = _state_4b().apps
        turns = current.get_model("agents", "AgentTurn")._base_manager
        expected = datetime.fromisoformat(step.state["deadline"]) if bridge else None
        assert turns.get(pk=ordinary.pk).dispatch_expires is None
        assert turns.get(pk=governed[0].pk).dispatch_expires == expected
        stamp = turns.get(pk=interrupted.pk).updated_at
        with connection.schema_editor() as editor:
            turn_stopping_interrupted.classify_interrupted_turns(current, editor)
            if bridge:
                record.pk = None
                record.object_id = governed[1].pk
                record.save(force_insert=True)
                current.get_model("workflows", "StepRun")._base_manager.filter(pk=step.pk).update(state={})
                turn_stopping_watches.latch_and_govern(current, editor)
                assert before <= turns.get(pk=governed[1].pk).dispatch_expires <= timezone.now()
                turn_stopping_watches.latch_and_govern(current, editor)
        assert turns.get(pk=governed[0].pk).dispatch_expires == expected
        history.migrate("agents", A2)
    interrupted.refresh_from_db()
    first.refresh_from_db()
    parked.refresh_from_db()
    ordinary.refresh_from_db()
    watch.refresh_from_db()
    assert interrupted.updated_at == stamp
    assert (interrupted.status, interrupted.error, first.status) == ("failed", TURN_INTERRUPTED_MESSAGE, "error")
    assert parked.status == "awaiting_approval"
    assert ordinary.status == ("canceled" if bridge else "pending")
    assert watch.pending is bridge
    with connection.cursor() as cursor:
        installed = connection.introspection.get_constraints(cursor, AgentTurn._meta.db_table)
    assert {UNIQUE, "agents_turn_claim_columns", "agents_turn_claimed", "agents_turn_pending"} <= installed.keys()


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
    assert checks["watches"] == checks["unbound_workflow_turns"] == (True, "0")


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
