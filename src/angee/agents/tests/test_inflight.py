"""Read-only turn evidence from the composed addon."""

from datetime import timedelta
from io import StringIO
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.utils import timezone
from django.utils.module_loading import import_string
from rebac import system_context

from angee.agents.models import TurnStatus
from angee.agents.protocol import turn_recovery_message
from angee.jobs.tests.test_status import QUIET, status
from angee.jobs.tests.test_status import broker as broker


@pytest.mark.django_db(transaction=True)
def test_pending_turn_blocks_quiesce_report(session, broker):
    pending = session.post("SECRET-PROMPT")
    code, data = status(*QUIET, check=False)
    assert code == 1 and data["blockers"] == ["turns.pending: 1"]
    assert pending.sqid in str(data["inflight"]["turns.pending"])


@pytest.mark.django_db(transaction=True)
def test_turn_inventory_and_governed_failures(
    session, settings, django_assert_num_queries, monkeypatch, caplog, capsys
):
    now = timezone.now()
    rows = session.turn_model()._base_manager

    def seed(owner=session, **values):
        turn = owner.post("SECRET-PROMPT")
        with system_context(reason="fixtures.load"):
            rows.filter(pk=turn.pk).owner_update(**values)
        return turn

    for governed in (False, True):
        for shutdown in (False, True):
            seed(status=TurnStatus.FAILED, error=turn_recovery_message(governed=governed, shutdown=shutdown))
    seed(status=TurnStatus.FAILED, error="SECRET-ERROR")
    seed(status=TurnStatus.FAILED, updated_at=now - timedelta(hours=2))
    pending = seed(dispatched_at=now)
    seed(dispatched_at=None)
    seed(dispatched_at=now + timedelta(seconds=1))
    for state, seconds in [(TurnStatus.STOPPING, -31), (TurnStatus.RUNNING, -20)]:
        other = type(session).objects.start(session.agent, user=session.user, context={})
        seed(
            other,
            status=state,
            attempt=1,
            claim_token=uuid4(),
            started_at=now,
            deadline_at=now + timedelta(seconds=seconds),
        )
    approval = seed(
        type(session).objects.start(session.agent, user=session.user, context={}), status=TurnStatus.AWAITING_APPROVAL
    )

    provider = import_string(settings.ANGEE_JOB_INFLIGHT["agents"])
    with django_assert_num_queries(3) as queries:
        evidence = {e.key: e for e in provider(now=now, since=now)}
    assert "SECRET-" not in str(evidence)
    assert all('"prompt"' not in q["sql"] and '"updates"' not in q["sql"] for q in queries)
    assert evidence["turns.pending"].count == 3
    assert evidence["turns.pending"].blocks == {"quiesced"}
    assert (session.sqid, pending.sqid) in evidence["turns.pending"].sample
    dispatched = evidence["turns.pending_dispatched"]
    assert dispatched.count == 1 and dispatched.blocks == {"drained"} and dispatched.kinds == {"agent"}
    assert evidence["turns.awaiting_approval"].sample == ((approval.session.sqid, approval.sqid),)
    assert evidence["turns.claimed"].count == 2
    assert evidence["turns.claimed"].oldest == now - timedelta(seconds=31)
    assert evidence["turns.claimed"].blocks == {"quiesced"}
    assert evidence["turns.expired_unswept"].count == 1 and evidence["turns.expired_unswept"].recovery_behind
    assert evidence["turns.awaiting_approval"].count == 1 and not evidence["turns.awaiting_approval"].blocks
    assert [evidence[f"turns.failed_recent.{k}"].count for k in ("shutdown", "lost", "other")] == [2, 2, 1]

    # Run real providers in the collector thread even when the broker is unsupported.
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")
    caplog.clear()
    capsys.readouterr()
    for args in ([], ["--json"]):
        stdout, stderr = StringIO(), StringIO()
        call_command("jobs", "status", *args, stdout=stdout, stderr=stderr)
        assert pending.sqid in stdout.getvalue() and "turns.failed_recent.other" in stdout.getvalue()
        captured = capsys.readouterr()
        assert "SECRET-" not in stdout.getvalue() + stderr.getvalue() + captured.out + captured.err + caplog.text


@pytest.mark.django_db
def test_empty_turns(settings, django_assert_num_queries):
    provider = import_string(settings.ANGEE_JOB_INFLIGHT["agents"])
    with django_assert_num_queries(3):
        result = provider(now=timezone.now(), since=None)
    assert result and all(e.count == 0 and not e.sample for e in result)
