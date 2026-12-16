"""A delivery can only start the exact head its governor still admits."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, models
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from psycopg.errors import DeadlockDetected, LockNotAvailable

from angee.agents import models as agents
from angee.agents import signals, tasks
from angee.agents.testing import drivers
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture

pytestmark = pytest.mark.django_db(transaction=True)
Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")


def binding(session, deadline=None):
    return agents.AdmissionBinding(session.agent, 7, deadline or timezone.now() + timedelta(minutes=1))


def deliveries(sent):
    return [envelope["kwargs"]["turn_id"] for name, envelope in sent if name == "agents.run_session"]


def test_post_stores_a_normalized_binding_once(session, capture_tasks):
    admission = binding(session)
    turn = session.post("Bound", admission=admission)
    turn.refresh_from_db()
    assert turn.bound and turn.governed and turn.admission_refusal == ""
    assert turn.admission_content_type == ContentType.objects.get_for_model(Agent)
    assert turn.admission_object_id == session.agent_id and turn.admission_generation == 7
    assert turn.admission_deadline == admission.deadline.replace(microsecond=0)
    assert deliveries(capture_tasks) == [turn.pk] and capture_tasks[0][1]["expires"] is None
    turn.admission_generation += 1
    with pytest.raises(ValidationError):
        turn.sudo(reason="agents.session.claim").save(update_fields=["admission_generation"])


def test_admission_binding_requires_a_complete_shape(session):
    now = timezone.now()
    for row, generation, deadline in (
        (Agent(), 0, now),
        (session.agent, 0, None),
        (session.agent, 0, now.replace(tzinfo=None)),
        (session.agent, -1, now),
        (session.agent, True, now),
    ):
        with pytest.raises(ValueError):
            agents.AdmissionBinding(row, generation, deadline)


def test_ungoverned_turns_send_no_admission_signal(session):
    turn = session.post("Ordinary")
    with drivers.governor(False) as calls:
        assert drivers.claim(session).turn_id == turn.pk
        assert not turn.governed and not turn.bound and not calls


def test_governed_claim_asks_the_governor_with_the_exact_binding(session):
    turn = session.post("Bound", admission=binding(session))
    with drivers.governor(True) as calls, drivers.governor(None):
        assert session.claim_turn(expected_turn_id=turn.pk).turn_id == turn.pk
    assert calls == [dict(sender=Agent, object_id=session.agent_id, generation=7, lock=True)]


def test_drain_during_governor_lock_leaves_the_attempt_pending(session, capture_tasks, monkeypatch):
    turn = session.post("Waiting for admission", admission=binding(session))
    waiting = False

    def admit(self, *, lock):
        nonlocal waiting
        assert lock and self.pk == turn.pk
        waiting = True
        return True

    with monkeypatch.context() as draining:
        draining.setattr(AgentTurn, "governor_admits", admit)
        draining.setattr("angee.jobs.drain.draining", lambda: waiting)
        assert session.claim_turn(expected_turn_id=turn.pk) is None
    turn.refresh_from_db()
    assert waiting and (turn.status, turn.attempt) == ("pending", 0)
    assert turn.started_at is turn.claim_token is turn.deadline_at is None
    assert not session.turns.active().exists() and deliveries(capture_tasks) == [turn.pk]
    with drivers.governor(True):
        assert drivers.claim(session).attempt == 1


@pytest.mark.parametrize("case", ["refused", "silent", "truthy_non_true", "missing_model", "malformed", "deadline"])
def test_refusals_cancel_with_their_cause(session, capture_tasks, runner, case):
    deadline = timezone.now() - timedelta(seconds=1) if case == "deadline" else None
    turn = session.post("First", admission=binding(session, deadline))
    next_turn = session.post("Next")
    if case in ("missing_model", "malformed"):
        # Only historical rows can predate the immutable binding contract.
        rows = ProjectState.from_apps(apps).apps.get_model("agents", "AgentTurn")._base_manager.filter(pk=turn.pk)
        if case == "missing_model":
            removed = ContentType.objects.create(app_label="removed", model="missing")
            rows.update(admission_content_type_id=removed.pk)
        else:
            rows.update(admission_deadline=None)
    answer = {"refused": False, "silent": None, "truthy_non_true": 1}.get(case, True)
    with drivers.governor(answer) as calls:
        tasks.run_session.run(session.pk, turn.pk)
    if case in ("malformed", "missing_model"):
        assert not calls
    turn.refresh_from_db()
    cause = {"malformed": "unverified", "deadline": "deadline"}.get(case, "revoked")
    assert (turn.status, turn.admission_refusal, turn.attempt) == ("canceled", cause, 0)
    assert turn.started_at is None and not runner.prompts
    assert deliveries(capture_tasks) == [turn.pk, next_turn.pk]


def test_empty_signal_and_a_veto_both_refuse(session):
    turn = session.post("Bound", admission=binding(session))
    assert turn.governor_admits(lock=False) is False
    with drivers.governor(True), drivers.governor(False):
        assert turn.governor_admits(lock=False) is False


def test_admission_deadline_equality_is_refused(session):
    instant = timezone.now().replace(microsecond=0)
    due = session.post("Due", admission=binding(session, instant + timedelta(milliseconds=123)))
    later = session.post("Later", admission=binding(session, instant + timedelta(seconds=1)))
    assert due.admission_deadline == instant
    assert list(session.turns.filter(AgentTurn.admission_open_q(now=models.Value(instant)))) == [later]


def test_governor_lock_timeout_leaves_the_turn_for_repair(session, capture_tasks):
    turn = session.post("Busy", admission=binding(session))
    error = OperationalError()
    error.__cause__ = LockNotAvailable()
    with drivers.governor(error):
        assert session.claim_turn() is None
    turn.refresh_from_db()
    assert turn.status == "pending" and turn.dispatched_at and not turn.attempt
    drivers.age_dispatch(turn)
    assert drivers.sweep()["sent"] == 1
    assert deliveries(capture_tasks) == [turn.pk, turn.pk]


def test_governor_deadlock_is_not_treated_as_busy(session, caplog):
    turn = session.post("Deadlock", admission=binding(session))
    error = OperationalError()
    error.__cause__ = DeadlockDetected()
    with drivers.governor(error), pytest.raises(OperationalError):
        session.claim_turn()
    turn.refresh_from_db()
    assert turn.status == "pending" and "lock-order violation" in caplog.text


def test_governor_error_aborts_the_claim_and_repair_resends(session, capture_tasks):
    turn = session.post("Abort", admission=binding(session))
    with drivers.governor(RuntimeError("offline")), pytest.raises(RuntimeError, match="offline"):
        session.claim_turn()
    turn.refresh_from_db()
    assert turn.status == "pending" and turn.dispatched_at
    drivers.age_dispatch(turn)
    assert drivers.sweep()["sent"] == 1 and deliveries(capture_tasks) == [turn.pk, turn.pk]


def test_head_replaced_during_admission_is_not_claimed(session, capture_tasks):
    first = session.post("Replaced", admission=binding(session))
    second = session.post("New head", admission=binding(session))

    def replace():
        session.cancel_turn(first, actor=session.user)
        return True

    with drivers.governor(replace) as calls:
        assert session.claim_turn() is None
    second.refresh_from_db()
    assert len(calls) == 1 and second.status == "pending" and not second.attempt
    assert deliveries(capture_tasks) == [first.pk, second.pk]


def test_governed_heads_are_repaired_without_expiry(session, capture_tasks):
    turn = session.post("Lost", admission=binding(session))
    drivers.age_dispatch(turn)
    assert drivers.sweep()["sent"] == 1
    assert deliveries(capture_tasks) == [turn.pk, turn.pk]
    assert all(options["expires"] is None for _, options in capture_tasks)


def test_effect_admission_reads_without_locking(session):
    ordinary = session.post("Ordinary")
    expired = session.post("Started earlier", admission=binding(session, timezone.now() - timedelta(days=1)))
    with drivers.governor(True) as calls:
        assert ordinary.governor_admits(lock=False) is None
        assert expired.governor_admits(lock=False) is True
    assert calls == [dict(sender=Agent, object_id=session.agent_id, generation=7, lock=False)]


def test_coroutine_governor_is_refused_at_connection():
    async def receive(**kwargs):
        return True

    with pytest.raises(TypeError, match="synchronous"):
        signals.govern_turns(receive, sender=Agent, dispatch_uid="test.async")


def test_release_reuses_locked_sessions_for_close_and_parked_stop(session, capture_tasks):
    closing = AgentSession.objects.start(session.agent, user=session.user, context={})
    closing.post("First")
    closing.post("Second")
    parked = session.post("Parked")
    successor = session.post("Next")
    drivers.make_parked(drivers.claim(session).turn)
    capture_tasks.clear()

    with CaptureQueriesContext(connection) as queries:
        AgentSession.objects.release(close=[closing.pk], stop=[parked.pk])

    reads = [q["sql"] for q in queries if 'FROM "agents_agentsession"' in q["sql"]]
    assert len(reads) == 1 and 'ORDER BY "agents_agentsession"."id" ASC' in reads[0]
    batches = [
        q["sql"]
        for q in queries
        if q["sql"].startswith('SELECT "agents_agentturn"."id",')
        and '"agents_agentturn"."session_id" =' in q["sql"].partition(" WHERE ")[2]
    ]
    assert len(batches) == 2 and all('ORDER BY "agents_agentturn"."id" ASC' in sql for sql in batches)
    closing.refresh_from_db()
    session.refresh_from_db()
    assert (closing.status, session.status) == ("closed", "idle")
    assert deliveries(capture_tasks) == [successor.pk]


def test_release_locks_the_union_once_and_reconciles_survivors_once(session, capture_tasks):
    sessions = [session] + [AgentSession.objects.start(session.agent, user=session.user, context={}) for _ in range(2)]
    heads = [row.post("Stop") for row in sessions]
    queued = [row.post("Next") for row in sessions]
    capture_tasks.clear()
    with CaptureQueriesContext(connection) as queries:
        AgentSession.objects.release(close=[sessions[1].pk], stop=[turn.pk for turn in reversed(heads)])
    if connection.vendor == "postgresql":
        locks = [q["sql"] for q in queries if 'FROM "agents_agentsession"' in q["sql"] and "FOR UPDATE" in q["sql"]]
        assert len(locks) == 1 and 'ORDER BY "agents_agentsession"."id" ASC' in locks[0]
    assert deliveries(capture_tasks) == [queued[0].pk, queued[2].pk]
    assert list(AgentSession.system_queryset().order_by("pk").values_list("status", flat=True)) == [
        "idle",
        "closed",
        "idle",
    ]
    assert set(AgentTurn.system_queryset().filter(status="pending")) == {queued[0], queued[2]}
    reservations = [
        i for i, q in enumerate(queries) if q["sql"].startswith('UPDATE "agents_agentturn" SET "dispatched_at"')
    ]
    cancellations = [
        i
        for i, q in enumerate(queries)
        if q["sql"].startswith('UPDATE "agents_agentturn"') and "'canceled'" in q["sql"]
    ]
    assert len(reservations) == 2 and min(reservations) > max(cancellations)
