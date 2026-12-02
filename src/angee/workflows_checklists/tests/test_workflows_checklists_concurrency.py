"""PostgreSQL races of a record's checklist run, each worker on its own connection.

The starter repeats by request key, a busy run is left to end by itself, and an
answer is tested and applied under the record's lock. SQLite takes no row
locks, so only PostgreSQL can show these.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from typing import Any

import pytest
from django.apps import apps
from django.db import close_old_connections, connection, connections, transaction
from rebac import system_context

from angee.workflows.states import RunStatus
from angee.workflows.testing.drivers import decide, deliver_decision_wakes, run_until
from angee.workflows_checklists import refresh as refresh_module
from angee.workflows_checklists.tasks import refresh
from angee.workflows_checklists.testing.models import Survey

Decision = apps.get_model("decisions", "Decision")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required."),
]


def in_connection(fn: Any, *args: Any) -> Any:
    """Run a worker on its own connection and close it even after a failed assertion."""
    close_old_connections()
    try:
        return fn(*args)
    finally:
        connections.close_all()


def _runs(survey: Any) -> list[Any]:
    return list(WorkflowRun.system_queryset().for_subject(survey).order_by("pk"))


def _waiting_on_its_question(survey: Any) -> tuple[Any, Any]:
    """Start the survey's run and execute it until its owner item waits on a person."""
    refresh(Survey._meta.label, survey.pk)
    (run,) = _runs(survey)
    run_until(run)
    with system_context(reason="tests.workflows_checklists.question"):
        return run, Decision.objects.open_for(survey).get()


def test_two_refreshes_at_once_start_one_run(world: Any) -> None:
    survey = world.survey()
    ready = Barrier(2)

    def start() -> None:
        ready.wait(15)
        refresh(Survey._meta.label, survey.pk)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in [pool.submit(in_connection, start) for _ in range(2)]:
            future.result(timeout=30)
    assert len(_runs(survey)) == 1


def test_a_refresh_leaves_a_waiting_run_whose_lock_is_held(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refresh_module, "CANCEL_TIMEOUT", timedelta(milliseconds=300))
    survey = world.survey()
    waiting, _decision = _waiting_on_its_question(survey)
    with system_context(reason="tests.workflows_checklists.revise"):
        Survey.objects.filter(pk=survey.pk).update(title="Harbour survey, second edition")
    held, release = Event(), Event()

    def hold() -> None:
        # What an answer being applied looks like to anyone else: the run's lock is taken.
        with transaction.atomic(), WorkflowRun.objects.lock_run(waiting.pk):
            held.set()
            assert release.wait(20)

    def start() -> None:
        assert held.wait(15)
        refresh(Survey._meta.label, survey.pk)

    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(in_connection, hold)
        starting = pool.submit(in_connection, start)
        starting.result(timeout=30)
        release.set()
        holding.result(timeout=20)
    first, second = _runs(survey)
    assert first.pk == waiting.pk and first.status == RunStatus.WAITING
    assert second.input["items"][0]["revision"] != first.input["items"][0]["revision"]


def test_no_edit_lands_between_testing_an_answer_and_applying_it(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    survey = world.survey()
    run, decision = _waiting_on_its_question(survey)
    decide(decision, actor=world.admin, chosen=["harbour"])
    tested, release = Event(), Event()
    stands = Survey.checklist_question_stands

    def stands_then_pauses(self: Any, key: str, **facts: Any) -> bool:
        answer = stands(self, key, **facts)
        tested.set()
        assert release.wait(20)
        return answer

    monkeypatch.setattr(Survey, "checklist_question_stands", stands_then_pauses)

    def resume() -> None:
        deliver_decision_wakes(world.sent, decision.pk)
        run_until(run)

    def edit() -> None:
        assert tested.wait(15)
        with system_context(reason="tests.workflows_checklists.concurrent_edit"):
            Survey.objects.filter(pk=survey.pk).update(title="Edited meanwhile")

    with ThreadPoolExecutor(max_workers=2) as pool:
        resuming = pool.submit(in_connection, resume)
        editing = pool.submit(in_connection, edit)
        assert tested.wait(20)
        with pytest.raises(TimeoutError):
            editing.result(timeout=1)
        release.set()
        resuming.result(timeout=30)
        editing.result(timeout=20)
    survey.refresh_from_db()
    assert (survey.owner_name, survey.title) == ("Harbour Board", "Edited meanwhile")
