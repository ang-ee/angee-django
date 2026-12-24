"""PostgreSQL races of a record's checklist run, each worker on its own connection.

Refreshes of one record run one at a time, a run at an earlier token is
cancelled only when neither it nor its question is in someone's hands, and an
answer is tested and applied under the record's lock. SQLite takes no row
locks, so only PostgreSQL can show these.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from typing import Any

import pytest
from django.apps import apps
from django.db import connection, transaction
from django.db.models import ExpressionWrapper, JSONField, Subquery
from rebac import (
    RelationshipTuple,
    actor_context,
    delete_relationship,
    delete_relationships,
    system_context,
    to_object_ref,
    to_subject_ref,
)
from rebac.types import RelationshipFilter

from angee.base.models.locks import StaleRevisionError
from angee.checklists.managers import SwitchedOffChecklistItem
from angee.decisions.signals import decision_answered
from angee.workflows.states import RunStatus
from angee.workflows.testing.concurrency import in_connection
from angee.workflows.testing.drivers import decide, run_until
from angee.workflows_celery.testing import deliver_decision_wakes
from angee.workflows_checklists.refresh import ChecklistRunBusy, records_to_refresh
from angee.workflows_checklists.steps import RunChecklistItem
from angee.workflows_checklists.tasks import refresh
from angee.workflows_checklists.testing.models import Survey

ChecklistResult = apps.get_model("checklists", "ChecklistResult")
ChecklistState = apps.get_model("checklists", "ChecklistState")
ChecklistSweep = apps.get_model("workflows_checklists", "ChecklistSweep")
Decision = apps.get_model("decisions", "Decision")
StepRun = apps.get_model("workflows", "StepRun")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required."),
]


def _runs(survey: Any) -> list[Any]:
    return list(WorkflowRun.system_queryset().for_subject(survey).order_by("pk"))


def _waiting_on_its_question(survey: Any) -> tuple[Any, Any]:
    """Start the survey's run and execute it until its owner item waits on a person."""
    refresh(Survey._meta.label, survey.pk)
    (run,) = _runs(survey)
    run_until(run)
    with system_context(reason="tests.workflows_checklists.question"):
        return run, Decision.objects.open_for(survey).get()


def _waits_for_an_advisory_lock() -> bool:
    """Whether some session of this database is waiting for an advisory lock right now."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
            " AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))"
        )
        return bool(cursor.fetchone()[0])


def test_a_second_refresh_of_a_record_waits_for_the_first(world: Any) -> None:
    survey = world.survey()
    reading, release = Event(), Event()
    order: list[str] = []
    runs_table = f'FROM "{WorkflowRun._meta.db_table}"'

    def first() -> None:
        reads = 0

        def pause(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            # Hold this refresh under its lock, between its two reads of the record's runs there.
            # Its first read of them is the question whether anything is to do, before the lock.
            nonlocal reads
            if runs_table in sql:
                reads += 1
                if reads == 3:
                    reading.set()
                    assert release.wait(20)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(pause):
            refresh(Survey._meta.label, survey.pk)

    def second() -> None:
        def note(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            if runs_table in sql:
                order.append("second reads the runs")
            return execute(sql, params, many, context)

        assert reading.wait(15)
        with connection.execute_wrapper(note):
            refresh(Survey._meta.label, survey.pk)

    with ThreadPoolExecutor(max_workers=2) as pool:
        ahead = pool.submit(in_connection, first)
        behind = pool.submit(in_connection, second)
        assert reading.wait(15)
        deadline = monotonic() + 15
        while not _waits_for_an_advisory_lock() and monotonic() < deadline:
            sleep(0.05)
        # The second refresh has asked, in one statement, whether anything is to do, and is queued on the
        # record's refresh lock. What it decides from, it has not read yet.
        assert _waits_for_an_advisory_lock() and order == ["second reads the runs"]
        order.append("first let go")
        release.set()
        ahead.result(timeout=30)
        behind.result(timeout=30)
    # Under the lock it reads the runs again, and finds the run the first one started.
    assert order[:3] == ["second reads the runs", "first let go", "second reads the runs"]
    assert set(order[3:]) <= {"second reads the runs"}
    assert len(_runs(survey)) == 1


def test_a_refresh_leaves_a_run_whose_lock_is_held_and_a_later_one_ends_it(world: Any) -> None:
    survey = world.survey()
    refresh(Survey._meta.label, survey.pk)
    (earlier,) = _runs(survey)
    with system_context(reason="tests.workflows_checklists.revise"):
        Survey.objects.filter(pk=survey.pk).update(title="Harbour survey, second edition")
    held, release = Event(), Event()

    def hold() -> None:
        # What a step at work looks like to anyone else: the run's lock is taken.
        with transaction.atomic(), WorkflowRun.objects.lock_run(earlier.pk) as locked:
            assert locked is not None
            held.set()
            assert release.wait(20)

    def start() -> None:
        assert held.wait(15)
        refresh(Survey._meta.label, survey.pk)

    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(in_connection, hold)
        try:
            starting = pool.submit(in_connection, start)
            # The task retries while the earlier run is still locked.
            with pytest.raises(ChecklistRunBusy):
                starting.result(timeout=30)
            assert not holding.done()
        finally:
            release.set()
        holding.result(timeout=20)
    first, second = _runs(survey)
    assert first.pk == earlier.pk and first.status == RunStatus.RUNNING
    assert second.input["items"][0]["revision"] != first.input["items"][0]["revision"]

    refresh(Survey._meta.label, survey.pk)
    assert [(run.pk, run.status) for run in _runs(survey)] == [
        (first.pk, RunStatus.CANCELED), (second.pk, RunStatus.RUNNING),
    ]


def _a_question_asked_on_a_basis_then_another_change(world: Any) -> tuple[Any, Any, Any]:
    """A run waiting on a question that outlives the change of content that follows."""
    survey = world.survey(basis_note="first reading")
    run, decision = _waiting_on_its_question(survey)
    with system_context(reason="tests.workflows_checklists.revise"):
        Survey.objects.filter(pk=survey.pk).update(title="Harbour survey, second edition")
    return survey, run, decision


def test_an_answer_given_while_its_run_is_being_cancelled_is_refused(world: Any) -> None:
    survey, run, decision = _a_question_asked_on_a_basis_then_another_change(world)
    # Without checker access, refresh withdraws the question rather than handing it to a successor.
    target, checker = to_object_ref(survey), to_subject_ref(world.workflow.user).object
    delete_relationships(RelationshipFilter(
        resource_type=target.resource_type, resource_id=target.resource_id, relation="checker",
        subject_type=checker.resource_type, subject_id=checker.resource_id,
    ))
    cancelling, release = Event(), Event()

    def pause_withdrawal(sender: Any, *, decision: Any, **kwargs: Any) -> None:
        if decision.pk == question_pk and decision.verdict == []:
            cancelling.set()
            assert release.wait(20)

    def answer() -> None:
        assert cancelling.wait(15)
        decide(decision, actor=world.admin, chosen=["harbour"])

    question_pk = decision.pk
    decision_answered.connect(pause_withdrawal, sender=type(decision))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            starting = pool.submit(in_connection, refresh, Survey._meta.label, survey.pk)
            answering = pool.submit(in_connection, answer)
            try:
                assert cancelling.wait(15)
                with pytest.raises(TimeoutError):
                    answering.result(timeout=1)
            finally:
                release.set()
            starting.result(timeout=30)
            # The question was withdrawn under the person: their copy of it is out of date.
            with pytest.raises(StaleRevisionError):
                answering.result(timeout=30)
    finally:
        decision_answered.disconnect(pause_withdrawal, sender=type(decision))
    run.refresh_from_db()
    decision.refresh_from_db()
    survey.refresh_from_db()
    assert run.status == RunStatus.CANCELED
    assert not decision.is_open and decision.verdict == []
    assert survey.owner_name == ""


def test_a_refresh_leaves_a_run_whose_question_is_being_answered(world: Any) -> None:
    survey, run, decision = _a_question_asked_on_a_basis_then_another_change(world)
    # Without checker access, ending the old run must withdraw its question.
    delete_relationship(RelationshipTuple(to_object_ref(survey), "checker", to_subject_ref(world.workflow.user)))
    held, release = Event(), Event()

    def hold() -> None:
        # What an answer being given looks like to anyone else: the question's row is locked.
        with transaction.atomic(), system_context(reason="tests.workflows_checklists.answering"):
            Decision.objects.filter(pk=decision.pk).lock_if_supported().get()
            held.set()
            assert release.wait(20)

    def start() -> None:
        assert held.wait(15)
        refresh(Survey._meta.label, survey.pk)

    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(in_connection, hold)
        try:
            starting = pool.submit(in_connection, start)
            with pytest.raises(ChecklistRunBusy):
                starting.result(timeout=30)
            assert not holding.done()
        finally:
            release.set()
        holding.result(timeout=20)
    decision.refresh_from_db()
    assert [(row.pk, row.status) for row in _runs(survey)] == [(run.pk, RunStatus.WAITING)]
    assert decision.is_open

    refresh(Survey._meta.label, survey.pk)
    decision.refresh_from_db()
    survey.refresh_from_db()
    assert [(row.pk, row.status) for row in _runs(survey)] == [(run.pk, RunStatus.CANCELED)]
    assert not decision.is_open and decision.verdict == []
    assert survey.title == "Harbour survey, second edition" and survey.owner_name == ""


def test_no_edit_lands_between_testing_an_answer_and_applying_it(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer is tested before the lock; from the comparison under the lock to the write, no edit lands."""
    survey = world.survey()
    run, decision = _waiting_on_its_question(survey)
    decide(decision, actor=world.admin, chosen=["harbour"])
    tested, release = Event(), Event()
    apply = RunChecklistItem.apply

    def pauses_then_applies(self: Any, ctx: Any, answered: Any) -> str:
        # The record's lock is held here: the token was compared under it and the write follows.
        tested.set()
        assert release.wait(20)
        return str(apply(self, ctx, answered))

    monkeypatch.setattr(RunChecklistItem, "apply", pauses_then_applies)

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


def test_requests_made_at_once_set_a_model_due_once(db: None) -> None:
    del db

    def at_once(count: int) -> list[bool]:
        with ThreadPoolExecutor(max_workers=count) as pool:
            asked = [pool.submit(in_connection, ChecklistSweep.objects.request, Survey) for _ in range(count)]
            return [request.result(timeout=30) for request in asked]

    # The first burst races to create the model's row, the second to set it due.
    assert at_once(6).count(True) == 1
    assert ChecklistSweep.objects.take(Survey) and not ChecklistSweep.objects.take(Survey)
    assert at_once(6).count(True) == 1
    assert ChecklistSweep._base_manager.filter(model_label=Survey._meta.label, due=True).count() == 1


def _settled_then_switched_off(world: Any) -> tuple[Any, str]:
    """A survey whose two checks passed, then whose owner check is switched off: configuration, same token."""
    survey = world.survey(owner_name="Harbour Board")
    refresh(Survey._meta.label, survey.pk)
    (run,) = _runs(survey)
    run_until(run)
    with system_context(reason="tests.workflows_checklists.selection"):
        Survey.objects.filter(pk=survey.pk).update(skipped={"owner": []})
    token = Survey._base_manager.filter(pk=survey.pk).annotate(
        token=Survey.checklist_revision_expression(),
    ).values_list("token", flat=True).get()
    return survey, token


def _latest(survey: Any, key: str) -> Any:
    return ChecklistResult._base_manager.filter(parent_object_id=survey.pk, key=key).order_by("-created_at", "-id")[0]


def test_a_finding_recorded_while_the_selection_marks_its_item_is_refused(world: Any) -> None:
    survey, token = _settled_then_switched_off(world)
    marking, release = Event(), Event()
    results_table = f'"{ChecklistResult._meta.db_table}"'

    def select() -> None:
        def pause(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            # Hold the selection's transaction, and the record's lock, as it appends the mark.
            if sql.lstrip().upper().startswith("INSERT") and results_table in sql:
                marking.set()
                assert release.wait(20)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(pause):
            ChecklistResult.objects.select(survey, revision=token)

    def record() -> None:
        assert marking.wait(15)
        with actor_context(world.workflow.user):
            survey.checklist_record("owner", "passed", "Owner on file.", revision=token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        selecting = pool.submit(in_connection, select)
        recording = pool.submit(in_connection, record)
        try:
            assert marking.wait(15)
            # The finding waits for the record's lock, and reads the selection under it.
            with pytest.raises(TimeoutError):
                recording.result(timeout=1)
        finally:
            release.set()
        selecting.result(timeout=30)
        with pytest.raises(SwitchedOffChecklistItem):
            recording.result(timeout=30)
    assert _latest(survey, "owner").codes == ["switched_off"]


def test_a_selection_change_whose_state_another_writer_holds_is_taken_and_applied(world: Any) -> None:
    survey, _token = _settled_then_switched_off(world)
    held, release = Event(), Event()

    def hold() -> None:
        # A recording keeping the state holds its row until it commits.
        with transaction.atomic():
            ChecklistState._base_manager.filter(parent_object_id=survey.pk).select_for_update().get()
            held.set()
            assert release.wait(20)

    def take() -> Any:
        assert held.wait(15)
        return records_to_refresh(Survey._base_manager.filter(pk=survey.pk))

    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(in_connection, hold)
        try:
            answers = pool.submit(in_connection, take).result(timeout=30)
            assert not holding.done()
        finally:
            release.set()
        holding.result(timeout=20)
    # The state was left to its writer, so what the moved selection needs is not known yet; the record is taken.
    assert answers[survey.pk].reselected and answers[survey.pk].unapplied == {}
    refresh(Survey._meta.label, survey.pk)
    assert _latest(survey, "owner").codes == ["switched_off"]
    assert len(_runs(survey)) == 1


def test_a_question_being_answered_when_its_item_is_switched_off_is_withdrawn_by_a_later_refresh(world: Any) -> None:
    survey = world.survey()
    run, decision = _waiting_on_its_question(survey)
    with system_context(reason="tests.workflows_checklists.selection"):
        Survey.objects.filter(pk=survey.pk).update(skipped={"owner": []})
    held, release = Event(), Event()

    def hold() -> None:
        # What an answer being given looks like to anyone else: the question's row is locked.
        with transaction.atomic(), system_context(reason="tests.workflows_checklists.answering"):
            Decision.objects.filter(pk=decision.pk).lock_if_supported().get()
            held.set()
            assert release.wait(20)

    def start() -> None:
        assert held.wait(15)
        refresh(Survey._meta.label, survey.pk)

    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(in_connection, hold)
        try:
            starting = pool.submit(in_connection, start)
            with pytest.raises(ChecklistRunBusy):
                starting.result(timeout=30)
            assert not holding.done()
        finally:
            release.set()
        holding.result(timeout=20)
    decision.refresh_from_db()
    # The question is left to the answer being given, and nothing is marked while it stands: the stored state
    # keeps the item unapplied, so the refresh tried again takes the record.
    assert decision.is_open and not _latest(survey, "owner").is_mark
    assert ChecklistState._base_manager.get(parent_object_id=survey.pk).unapplied == {"owner": "off"}

    refresh(Survey._meta.label, survey.pk)
    decision.refresh_from_db()
    assert not decision.is_open and decision.verdict == []
    assert _latest(survey, "owner").codes == ["switched_off"]
    assert [(row.pk, row.status) for row in _runs(survey)] == [(run.pk, RunStatus.WAITING)]


def test_a_question_asked_as_its_item_is_switched_off_elsewhere_is_withdrawn_once_the_item_is_marked(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The selection reads a row the record's lock does not hold, as a company's settings are.
    policy = world.survey(title="Survey policy")
    monkeypatch.setattr(Survey, "checklist_selection_expression", classmethod(lambda cls: ExpressionWrapper(
        Subquery(Survey._base_manager.filter(pk=policy.pk).values("skipped")[:1]), output_field=JSONField(),
    )))
    survey = world.survey()
    refresh(Survey._meta.label, survey.pk)
    (run,) = _runs(survey)
    asking, release = Event(), Event()
    decisions_table = f'"{Decision._meta.db_table}"'

    def ask() -> None:
        def pause(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            # Hold the owner item's step as it asks, after it read its item on, with the record's lock its
            # recording took.
            if sql.lstrip().upper().startswith("INSERT") and decisions_table in sql and not asking.is_set():
                asking.set()
                assert release.wait(20)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(pause):
            run_until(run)

    def switch_off() -> None:
        assert asking.wait(15)
        with system_context(reason="tests.workflows_checklists.selection"):
            Survey.objects.filter(pk=policy.pk).update(skipped={"owner": []})
        refresh(Survey._meta.label, survey.pk)

    with ThreadPoolExecutor(max_workers=2) as pool:
        asked = pool.submit(in_connection, ask)
        switching = pool.submit(in_connection, switch_off)
        try:
            assert asking.wait(15)
            # The refresh found no question to withdraw, and its marks wait for the record's lock.
            with pytest.raises(TimeoutError):
                switching.result(timeout=2)
        finally:
            release.set()
        asked.result(timeout=30)
        switching.result(timeout=30)
    (decision_id,) = StepRun.system_queryset().filter(run=run, decision__isnull=False).values_list(
        "decision_id", flat=True,
    )
    with system_context(reason="tests.workflows_checklists.question"):
        decision = Decision.objects.get(pk=decision_id)
    # The same refresh withdrew the question once the item was marked: nothing else would have.
    assert not decision.is_open and decision.verdict == []
    assert _latest(survey, "owner").codes == ["switched_off"]
