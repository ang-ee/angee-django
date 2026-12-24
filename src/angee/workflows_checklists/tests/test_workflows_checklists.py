"""A record's checklist items run inside one mapped workflow run per content token.

The record is an invented survey. Every run acts as the check workflow's own
service user, which is no administrator: its reach on the survey is the
``checker`` relation the test host's ``permissions.zed`` declares. The tests
play the worker themselves: ``_refresh`` is the task, ``_execute`` runs whatever
is ready.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from time import monotonic
from typing import Any

import pytest
from celery.exceptions import Retry
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, models
from django.test.utils import CaptureQueriesContext
from rebac import (
    RelationshipTuple,
    actor_context,
    current_actor,
    current_evaluator,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.relationships import delete_relationships
from rebac.types import RelationshipFilter

from angee.base.locks import LockKey, record_lock_key, task_lock
from angee.base.signals import change_published, publish_change
from angee.checklists import contracts as checklist_contracts
from angee.checklists import managers as checklist_managers
from angee.checklists.managers import checklist_status
from angee.checklists.models import ChecklistMixin
from angee.checklists.signals import checklist_completed
from angee.decisions.contracts import Alternative, DecisionProposal, DecisionRequest
from angee.timeline.reading import Timeline
from angee.workflows.runner import runner
from angee.workflows.states import RunOrigin, RunStatus, StepRunStatus
from angee.workflows.steps import Retryable, RetryPolicy
from angee.workflows.testing.drivers import decide, run_until
from angee.workflows.timeline import TimelineSelection
from angee.workflows_celery.testing import deliver_decision_wakes
from angee.workflows_checklists import refresh as refresh_module
from angee.workflows_checklists import steps as checklist_steps
from angee.workflows_checklists.autoconfig import FULL_PASS_ENTRY, FULL_PASS_SECONDS
from angee.workflows_checklists.refresh import ChecklistRunBusy, records_to_refresh, sweep_records
from angee.workflows_checklists.signals import announce_after_check_run
from angee.workflows_checklists.steps import UNCHECKED_DETAIL, RecordUncheckedItems, RunChecklistItem
from angee.workflows_checklists.subjects import (
    REFRESH_TASK,
    SWEEP_TASK,
    ChecklistRunSubject,
    ItemOutcome,
    check_checklist_run_subjects,
)
from angee.workflows_checklists.tasks import SWEEP_ALL_SECONDS, SWEEP_ALL_TASK, refresh, sweep, sweep_all
from angee.workflows_checklists.testing import models as testing_models
from angee.workflows_checklists.testing.models import Filing, Permit, Survey

ChecklistResult = apps.get_model("checklists", "ChecklistResult")
ChecklistState = apps.get_model("checklists", "ChecklistState")
ChecklistSweep = apps.get_model("workflows_checklists", "ChecklistSweep")
Decision = apps.get_model("decisions", "Decision")
StepRun = apps.get_model("workflows", "StepRun")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

@pytest.fixture
def completions() -> Any:
    """Receive ``checklist_completed`` for surveys, as a product's summary would."""

    received: list[str] = []

    def receive(sender: Any, **facts: Any) -> None:
        del sender
        received.append(facts["revision"])

    checklist_completed.connect(receive, sender=Survey)
    try:
        yield received
    finally:
        checklist_completed.disconnect(receive, sender=Survey)


def _revise(survey: Any, **fields: Any) -> None:
    with system_context(reason="tests.workflows_checklists.revise"):
        Survey.objects.filter(pk=survey.pk).update(**fields)


def _refresh(world: Any, survey: Any) -> None:
    """The task a refresh sends, with its after-commit work done."""
    with world.committing(execute=True):
        refresh(type(survey)._meta.label, survey.pk)


def _refreshes_asked(world: Any, survey: Any) -> int:
    wanted = {"model_label": Survey._meta.label, "object_id": survey.pk}
    return sum(name == REFRESH_TASK and envelope["kwargs"] == wanted for name, envelope in world.sent)


def _runs(survey: Any) -> list[Any]:
    return list(WorkflowRun.system_queryset().for_subject(survey).order_by("pk"))


def _execute(world: Any, survey: Any) -> None:
    """Run every ready step of the survey's open runs, with its after-commit work done."""
    with world.committing(execute=True):
        for run in _runs(survey):
            if not run.is_terminal:
                run_until(run)


def _execute_item(world: Any, survey: Any, key: str) -> bool:
    """Run one item's ready step in the survey's newest run, leaving its other items as they are."""
    run = _runs(survey)[-1]
    keys = [item["key"] for item in run.input["items"]]
    ready = StepRun.system_queryset().filter(run=run, status=StepRunStatus.READY)
    with world.committing(execute=True):
        for planning in list(ready.filter(node_key="items")):
            runner.execute(planning.pk)
        body = ready.filter(node_key="items.body", map_index=keys.index(key)).first() if key in keys else None
        if body is not None:
            runner.execute(body.pk)
    return body is not None


def _history(survey: Any) -> list[dict[str, str]]:
    """Per run, oldest first: how each of its items ended, or the item's status while it has not."""
    history = []
    for run in _runs(survey):
        rows = StepRun.system_queryset().filter(run=run, node_key="items.body").order_by("map_index")
        keys = [item["key"] for item in run.input["items"]]
        history.append({
            keys[row.map_index]: row.outcome if StepRunStatus(row.status).has_outcome else str(row.status)
            for row in rows
        })
    return history


def _results(survey: Any, key: str) -> list[tuple[str, str]]:
    rows = ChecklistResult._base_manager.filter(parent_object_id=survey.pk, key=key).order_by("created_at", "pk")
    return [(row.status, row.detail) for row in rows]


def _token(survey: Any) -> str:
    return Survey._base_manager.filter(pk=survey.pk).annotate(
        token=Survey.checklist_revision_expression(),
    ).values_list("token", flat=True).get()


def _open_question(survey: Any) -> Any:
    with system_context(reason="tests.workflows_checklists.question"):
        return Decision.objects.open_for(survey).get()


def _wake(world: Any, survey: Any, decision: Any) -> None:
    """Deliver a closed question's wake and run the item it resumes."""
    with world.committing(execute=True):
        deliver_decision_wakes(world.sent, decision.pk)
    _execute(world, survey)


def _answer(world: Any, survey: Any, chosen: str) -> None:
    decision = _open_question(survey)
    with world.committing(execute=True):
        decide(decision, actor=world.admin, chosen=[chosen])
    _wake(world, survey, decision)


def test_a_refresh_starts_one_run_for_the_record_as_the_workflow_principal(world: Any) -> None:
    survey = world.survey()
    principal = world.workflow.user
    assert not principal.is_superuser and principal != world.admin

    _refresh(world, survey)
    (run,) = _runs(survey)
    token = _token(survey)
    assert run.input == {"items": [{"key": "title", "revision": token}, {"key": "owner", "revision": token}]}
    assert (run.run_as, run.origin) == (principal, RunOrigin.RECORD)

    _execute(world, survey)
    run.refresh_from_db()
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": str(StepRunStatus.WAITING)}]
    assert (run.status, run.hold) == (RunStatus.WAITING, "decision")
    assert _results(survey, "title") == [("passed", "Title present.")]
    assert _results(survey, "owner") == [("unresolved", "Owner unknown.")]
    assert ChecklistResult._base_manager.get(parent_object_id=survey.pk, key="owner").codes == ["no_owner"]
    assert _open_question(survey).kind == "Confirm owner"
    assert {row.revision for row in ChecklistResult._base_manager.filter(parent_object_id=survey.pk)} == {token}

    _refresh(world, survey)
    assert len(_runs(survey)) == 1


def test_a_refresh_reads_as_the_principal_inside_one_evaluator_scope(world: Any) -> None:
    """The task that refreshes has no scope, so the refresh opens the one its permission reads share."""

    survey = world.survey()
    principal = to_subject_ref(world.workflow.user)
    seen: list[Any] = []

    def observe(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if current_actor() == principal and sql.lstrip().upper().startswith("SELECT"):
            seen.append(current_evaluator())
        return execute(sql, params, many, context)

    assert current_evaluator() is None
    with connection.execute_wrapper(observe):
        _refresh(world, survey)
    assert current_evaluator() is None
    assert seen and seen[0] is not None
    assert all(evaluator is seen[0] for evaluator in seen)
    (run,) = _runs(survey)
    assert run.run_as_id == world.workflow.user_id


def test_asking_for_a_refresh_sends_one_task_after_commit(world: Any) -> None:
    survey = world.survey()
    with world.committing(execute=True):
        survey.refresh_checklist()
        assert _refreshes_asked(world, survey) == 0
    assert _refreshes_asked(world, survey) == 1


def test_two_refreshes_before_anything_ran_start_one_run(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _refresh(world, survey)
    assert len(_runs(survey)) == 1


def test_an_answer_that_moves_the_token_ends_the_item_advanced_and_the_next_run_finishes(
    world: Any, completions: list[str],
) -> None:
    survey = world.survey()
    first = _token(survey)
    _refresh(world, survey)
    _execute(world, survey)
    # Complete with one open question: every item has a result at the first token.
    assert completions == [first]

    _answer(world, survey, "harbour")
    survey.refresh_from_db()
    assert survey.owner_name == "Harbour Board"
    (run,) = _runs(survey)
    assert (run.status, run.outcome) == (RunStatus.SUCCEEDED, "done")
    assert [item["outcome"] for item in run.output] == [ItemOutcome.DONE, ItemOutcome.ADVANCED]
    assert _results(survey, "owner") == [("unresolved", "Owner unknown.")]

    # The product's own mapping of changed rows asks for the refresh; here the test does.
    _refresh(world, survey)
    _execute(world, survey)
    assert _token(survey) != first
    assert _history(survey)[-1] == {"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}
    assert _results(survey, "owner")[-1] == ("passed", "Owner on file.")
    assert completions[0] == first and set(completions[1:]) == {_token(survey)}


def test_completion_is_announced_again_once_the_check_run_has_ended(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    run_open: list[bool] = []

    def receive(sender: Any, **facts: Any) -> None:
        del sender, facts
        run_open.append(any(not run.is_terminal for run in _runs(survey)))

    checklist_completed.connect(receive, sender=Survey)
    try:
        _refresh(world, survey)
        # A worker commits after each step, so the last result is announced before the map has collected.
        assert _execute_item(world, survey, "title") and _execute_item(world, survey, "owner")
        assert run_open == [True]
        _execute(world, survey)
    finally:
        checklist_completed.disconnect(receive, sender=Survey)
    (run,) = _runs(survey)
    assert run.status == RunStatus.SUCCEEDED
    # What the run's workflow blocks is free by the second announcement.
    assert run_open == [True, False]


def test_a_check_run_that_ends_with_the_checklist_incomplete_announces_nothing(
    world: Any, completions: list[str],
) -> None:
    survey = world.survey()
    first = _token(survey)
    _refresh(world, survey)
    _execute(world, survey)
    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    _execute(world, survey)
    ended, opened = _runs(survey)
    # The earlier run handed its open question on and was cancelled; the new token's completion is announced
    # when its last result is recorded and again once that earlier run has ended.
    assert (ended.status, opened.status) == (RunStatus.CANCELED, RunStatus.WAITING)
    assert completions[0] == first and set(completions[1:]) == {_token(survey)}


def test_a_run_that_ends_reads_nothing_while_no_completion_has_a_receiver(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    (run,) = _runs(survey)
    with CaptureQueriesContext(connection) as queries:
        announce_after_check_run(WorkflowRun, run_id=run.pk, previous_status=RunStatus.RUNNING, status=run.status)
    assert run.status == RunStatus.SUCCEEDED and not queries.captured_queries


def test_an_answer_that_changes_nothing_finishes_at_its_token_and_is_not_asked_again(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    _answer(world, survey, "unknown")
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}]
    assert _results(survey, "owner") == [("unresolved", "Owner unknown.")] * 2
    with system_context(reason="tests.workflows_checklists.question"):
        assert not Decision.objects.open_for(survey).exists()

    _refresh(world, survey)
    assert len(_runs(survey)) == 1


def test_a_resolution_that_writes_ends_advanced_without_asking(world: Any) -> None:
    survey = world.survey(suggested_owner="Port Authority")
    _refresh(world, survey)
    _execute(world, survey)
    survey.refresh_from_db()
    assert survey.owner_name == "Port Authority"
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.ADVANCED}]
    assert _results(survey, "owner") == []
    with system_context(reason="tests.workflows_checklists.question"):
        assert not Decision.objects.for_records(survey).exists()

    _refresh(world, survey)
    _execute(world, survey)
    assert _history(survey)[-1] == {"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}
    assert _results(survey, "owner") == [("passed", "Owner on file.")]


def test_a_changed_record_keeps_an_open_question_it_would_ask_unchanged(world: Any) -> None:
    """The person keeps the question they have open: the next run takes it over and asks nothing again."""
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    asked = _open_question(survey)

    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    asked.refresh_from_db()
    # The earlier run keeps its question for the run at the new token.
    assert asked.is_open
    assert [run.status for run in _runs(survey)] == [RunStatus.WAITING, RunStatus.RUNNING]

    _execute(world, survey)
    assert _open_question(survey).pk == asked.pk
    assert [run.status for run in _runs(survey)] == [RunStatus.CANCELED, RunStatus.WAITING]
    assert _history(survey)[-1] == {"title": ItemOutcome.DONE, "owner": str(StepRunStatus.WAITING)}
    with system_context(reason="tests.workflows_checklists.questions"):
        assert Decision.objects.count() == 1

    _answer(world, survey, "harbour")
    survey.refresh_from_db()
    assert survey.owner_name == "Harbour Board"


def test_a_held_question_of_an_item_switched_off_meanwhile_is_withdrawn_as_switched_off(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    asked = _open_question(survey)
    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    recording = Survey.checklist_record

    def record_then_switch_off(self: Any, key: str, *args: Any, **kwargs: Any) -> Any:
        result = recording(self, key, *args, **kwargs)
        if key == "owner":
            _revise(survey, skipped={"owner": []})
        return result

    monkeypatch.setattr(Survey, "checklist_record", record_then_switch_off)
    _execute(world, survey)
    with system_context(reason="tests.workflows_checklists.question"):
        asked.refresh_from_db()
    # The run at the new token held the question; its item was switched off, so it says so, not that it asks again.
    assert (asked.is_open, asked.verdict, asked.withdrawal_reason) == (False, [], "The check was switched off.")


def test_a_changed_record_replaces_an_open_question_it_asks_differently(world: Any) -> None:
    """Put to other people now: the earlier question is withdrawn once and the new one asked."""
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    asked = _open_question(survey)
    with system_context(reason="tests.workflows_checklists.reviewer"):
        reviewer = get_user_model().objects.create_user(username="later-reviewer")
    write_relationships([RelationshipTuple(to_object_ref(survey), "writer", to_subject_ref(reviewer))])

    _revise(survey, title="Harbour survey, second edition", reviewer=reviewer)
    _refresh(world, survey)
    _execute(world, survey)
    asked.refresh_from_db()
    assert not asked.is_open and asked.verdict == []
    replaced = _open_question(survey)
    with system_context(reason="tests.workflows_checklists.assignees"):
        assert replaced.pk != asked.pk and list(replaced.assignees.all()) == [reviewer]
    assert [run.status for run in _runs(survey)][-1] == RunStatus.WAITING


def test_a_run_started_before_the_record_changed_ends_every_item_stale(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _revise(survey, title="Dock survey")
    _execute(world, survey)
    assert _history(survey) == [{"title": ItemOutcome.STALE, "owner": ItemOutcome.STALE}]
    assert _results(survey, "title") == _results(survey, "owner") == []

    _refresh(world, survey)
    _execute(world, survey)
    assert _history(survey)[-1] == {"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}


def test_a_failing_item_is_recorded_as_unchecked_and_does_not_stop_the_others(world: Any) -> None:
    survey = world.survey(broken=True)
    _refresh(world, survey)
    _execute(world, survey)
    assert _history(survey) == [{"title": "error", "owner": str(StepRunStatus.WAITING)}]
    assert _open_question(survey).kind == "Confirm owner"

    _answer(world, survey, "unknown")
    (run,) = _runs(survey)
    assert (run.status, run.outcome) == (RunStatus.SUCCEEDED, "failed")
    assert [item["outcome"] for item in run.output] == ["error", ItemOutcome.DONE]
    assert _results(survey, "title") == [("unresolved", UNCHECKED_DETAIL)]
    # The collecting step's row says what it did; a reader need not know its name.
    assert StepRun.system_queryset().get(run=run, node_key="unchecked").label == "1 check could not be completed"

    for _ in range(3):
        _refresh(world, survey)
        _execute(world, survey)
    assert len(_runs(survey)) == 1

    _revise(survey, broken=False, title="Harbour survey, repaired")
    _refresh(world, survey)
    _execute(world, survey)
    assert _results(survey, "title")[-1] == ("passed", "Title present.")


def _in_order(monkeypatch: pytest.MonkeyPatch, **watched: tuple[Any, str]) -> list[str]:
    """Note each watched call by its name, in the order made, and make it as before."""
    made: list[str] = []
    for name, (owner, attribute) in watched.items():
        original = getattr(owner, attribute)

        def noted(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any) -> Any:
            made.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(owner, attribute, noted)
    return made


def test_the_steps_that_record_wait_briefly_for_the_records_lock_and_try_again() -> None:
    """Contention on a widely shared lock ends as a retry, and after three as work for the next refresh."""

    for step in (RunChecklistItem, RecordUncheckedItems):
        assert step.lock_timeout == timedelta(seconds=25) < step.timeout
        assert (step.retry.max_attempts, step.retry.backoff) == (3, timedelta(seconds=2))


def test_an_item_reads_before_it_takes_the_records_lock(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock may be wider than the record: the question's basis and the test of an answer are read first."""

    survey = world.survey()
    _refresh(world, survey)
    made = _in_order(
        monkeypatch, basis=(Survey, "checklist_question_basis"), lock=(checklist_managers, "lock_subject_of"),
    )
    _execute(world, survey)
    # The title item records; the owner item reads what its question is asked on, then records.
    assert made == ["lock", "basis", "lock"]

    made = _in_order(
        monkeypatch, stands=(Survey, "checklist_question_stands"), held=(checklist_steps, "lock_subject_of"),
    )
    _answer(world, survey, "harbour")
    # Tested when the answer is given and again by the step, which only then takes the lock and tests no more.
    assert made[:3] == ["stands", "stands", "held"] and made.count("stands") == 2
    survey.refresh_from_db()
    assert survey.owner_name == "Harbour Board"


def test_an_answer_tested_while_the_record_moved_is_tested_again_under_the_lock(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    stands = Survey.checklist_question_stands
    tests: list[bool] = []

    def stands_then_the_record_moves(self: Any, key: str, **facts: Any) -> bool:
        answer = bool(stands(self, key, **facts))
        tests.append(answer)
        if len(tests) == 2:
            _revise(survey, title="Harbour survey, edited meanwhile")
        return answer

    monkeypatch.setattr(Survey, "checklist_question_stands", stands_then_the_record_moves)
    _answer(world, survey, "harbour")
    # It stood when the answer was given and when the step tested it; the edit landed before the
    # step's lock, so under the lock the step tests again, and it no longer stands.
    assert tests == [True, True, False]
    survey.refresh_from_db()
    assert survey.owner_name == ""
    assert _history(survey)[0]["owner"] == ItemOutcome.STALE


def _at_work(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Make the title rule fail as a lock or a timeout does, on a step that has no attempts left."""
    monkeypatch.setattr(RunChecklistItem, "retry", RetryPolicy(max_attempts=1))
    finding = Survey.checklist_finding
    busy = [True]

    def at_work(self: Any, key: str, *, actor: Any) -> Any:
        if key == "title" and busy[0]:
            raise Retryable("The record is locked.")
        return finding(self, key, actor=actor)

    monkeypatch.setattr(Survey, "checklist_finding", at_work)
    return busy


def test_an_item_that_only_ran_out_of_attempts_has_no_result_and_is_run_again(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock it could not take says nothing about the item: nothing is recorded, and the next refresh runs it."""

    busy = _at_work(monkeypatch)
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    (run,) = _runs(survey)
    assert (run.status, run.outcome) == (RunStatus.SUCCEEDED, "failed")
    assert [item.get("transient") for item in run.output] == [True, None]
    assert _results(survey, "title") == [] and _results(survey, "owner") == [("passed", "Owner on file.")]
    assert StepRun.system_queryset().get(run=run, node_key="unchecked").label == "1 check will be tried again"

    busy[0] = False
    _refresh(world, survey)
    _execute(world, survey)
    _first, second = _runs(survey)
    assert [item["key"] for item in second.input["items"]] == ["title"]
    assert _results(survey, "title") == [("passed", "Title present.")]


def test_an_item_that_keeps_running_out_of_attempts_is_recorded_at_the_cap(
    world: Any, monkeypatch: pytest.MonkeyPatch, settings: Any,
) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS = 3
    _at_work(monkeypatch)
    survey = world.survey(owner_name="Harbour Board")
    for _ in range(6):
        _refresh(world, survey)
        _execute(world, survey)
    runs = _runs(survey)
    assert len(runs) == 4
    assert all(run.input["items"] for run in runs[:3])
    assert runs[-1].input == {"items": []}
    assert runs[-1].status == RunStatus.CANCELED
    assert _results(survey, "title") == [("unresolved", UNCHECKED_DETAIL)]


def test_a_resolution_that_never_converges_is_left_out_at_the_cap(world: Any, settings: Any) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS = 3
    survey = world.survey(restless="owner")
    for _ in range(8):
        _refresh(world, survey)
        _execute(world, survey)
    survey.refresh_from_db()
    assert survey.churn == 3
    assert [run.get("owner") for run in _history(survey)] == [ItemOutcome.ADVANCED] * 3 + [None]
    assert _results(survey, "owner") == [("unresolved", UNCHECKED_DETAIL)]
    assert _history(survey)[-1] == {"title": ItemOutcome.DONE}

    _revise(survey, restless="", owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    assert _history(survey)[-1] == {"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}


def test_runs_that_end_without_checking_an_item_at_an_unchanged_token_stop_at_the_cap(
    world: Any, settings: Any,
) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS = 2
    survey = world.survey(owner_name="Harbour Board")
    for _ in range(4):
        _refresh(world, survey)
        for run in _runs(survey):
            if not run.is_terminal:
                with world.committing(execute=True):
                    WorkflowRun.objects.cancel(run, actor=world.admin)
    # Two attempts ended without checking; one empty admitted run records and settles the cap.
    runs = _runs(survey)
    assert [run.status for run in runs] == [RunStatus.CANCELED] * 3
    assert all(run.input["items"] for run in runs[:2])
    assert runs[-1].input == {"items": []}
    assert _results(survey, "title") == _results(survey, "owner") == [("unresolved", UNCHECKED_DETAIL)]

    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    _execute(world, survey)
    assert _results(survey, "title")[-1] == ("passed", "Title present.")


def test_a_record_back_at_earlier_content_runs_its_items_again(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    first = _token(survey)
    for title in ("Harbour survey", "Dock survey", "Harbour survey"):
        _revise(survey, title=title)
        _refresh(world, survey)
        _execute(world, survey)
    assert _token(survey) == first
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}] * 3
    tokens = [run.input["items"][0]["revision"] for run in _runs(survey)]
    assert tokens[0] == tokens[2] == first != tokens[1]
    assert len({run.request_key for run in _runs(survey)}) == 3
    latest = ChecklistResult._base_manager.filter(parent_object_id=survey.pk, key="title").order_by(
        "-created_at", "-pk"
    )[0]
    assert latest.revision == first


def test_an_item_recorded_another_way_at_the_token_is_left_out_of_the_run(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    with system_context(reason="tests.workflows_checklists.other_path"):
        survey.checklist_record("title", "risk", "Recorded by another path.", revision=_token(survey))
    _refresh(world, survey)
    _execute(world, survey)
    assert _history(survey) == [{"owner": ItemOutcome.DONE}]
    assert _results(survey, "title") == [("risk", "Recorded by another path.")]


def test_an_answer_is_refused_when_given_once_the_record_has_moved(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    _revise(survey, title="Harbour survey, second edition")
    with pytest.raises(ValidationError, match="changed after this question was asked"):
        decide(decision, actor=world.admin, chosen=["harbour"])
    decision.refresh_from_db()
    assert decision.is_open


def test_a_question_with_a_basis_outlives_another_change_until_its_basis_moves(world: Any) -> None:
    survey = world.survey(basis_note="first reading")
    _refresh(world, survey)
    _execute(world, survey)
    _revise(survey, title="Harbour survey, second edition")
    decision = _open_question(survey)
    with world.committing(execute=True):
        decide(decision, actor=world.admin, chosen=["harbour"])

    _revise(survey, basis_note="second reading")
    _wake(world, survey, decision)
    survey.refresh_from_db()
    assert survey.owner_name == ""
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.STALE}]


def test_a_question_with_an_unchanged_basis_is_applied_after_another_change(world: Any) -> None:
    survey = world.survey(basis_note="first reading")
    _refresh(world, survey)
    _execute(world, survey)
    _revise(survey, title="Harbour survey, second edition")
    _answer(world, survey, "harbour")
    survey.refresh_from_db()
    assert survey.owner_name == "Harbour Board"
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.ADVANCED}]


def test_a_withdrawn_question_ends_its_item_stale_and_the_run_finishes(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    with world.committing(execute=True), system_context(reason="tests.workflows_checklists.withdraw"):
        decision.withdraw(actor=world.admin, reason="No longer needed.")
    _wake(world, survey, decision)
    (run,) = _runs(survey)
    assert run.status == RunStatus.SUCCEEDED
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.STALE}]
    assert _results(survey, "owner") == [("unresolved", "Owner unknown.")]


def test_the_check_names_what_an_opted_in_model_is_missing(db: None) -> None:
    del db
    assert check_checklist_run_subjects() == []

    class Unlisted(ChecklistRunSubject, models.Model):
        class Meta:
            app_label = "workflows_checklists_testing"

    class Ruleless(ChecklistRunSubject, ChecklistMixin, models.Model):
        class Meta:
            app_label = "workflows_checklists_testing"

    assert {(error.obj, error.id) for error in check_checklist_run_subjects()} == {
        (Unlisted, "workflows_checklists.E001"),
        (Ruleless, "workflows_checklists.E002"),
        (Ruleless, "workflows_checklists.E003"),
    }


def test_a_question_whose_alternative_names_another_outcome_is_not_asked(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def resolve(self: Any, key: str, *, actor: Any) -> DecisionRequest | None:
        del actor
        if key != "owner":
            return None
        proposal = DecisionProposal(alternatives=(Alternative(key="other", label="Other", outcome="advanced"),))
        return DecisionRequest(kind="Confirm owner", records=(self,), proposal=proposal)

    monkeypatch.setattr(Survey, "checklist_resolve", resolve)
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": "error"}]
    with system_context(reason="tests.workflows_checklists.question"):
        assert not Decision.objects.for_records(survey).exists()
    assert _results(survey, "owner") == [("unresolved", UNCHECKED_DETAIL)]


def test_an_answer_is_applied_as_the_person_who_gave_it(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    _answer(world, survey, "harbour")
    survey.refresh_from_db()
    assert survey.owner_name == "Harbour Board"
    assert survey.updated_by == world.admin != world.workflow.user


def test_a_changed_record_hands_a_question_on_from_a_run_that_is_still_at_work(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    assert _execute_item(world, survey, "owner")
    asked = _open_question(survey)
    assert _runs(survey)[0].status == RunStatus.RUNNING

    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    asked.refresh_from_db()
    assert asked.is_open
    first, second = _runs(survey)
    assert (first.status, second.status) == (RunStatus.RUNNING, RunStatus.RUNNING)

    _execute(world, survey)
    first.refresh_from_db()
    # Its own title item ended stale at the new token; its question went to the newer run, and it was cancelled.
    assert first.status == RunStatus.CANCELED
    assert _open_question(survey).pk == asked.pk
    assert _results(survey, "title") == [("passed", "Title present.")]


def test_the_cap_counts_an_item_that_advanced_in_a_run_cancelled_for_its_write(world: Any, settings: Any) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS = 3
    survey = world.survey(restless="title")
    for _ in range(8):
        _refresh(world, survey)
        # The owner asks first; then the title's resolution writes, which moves the record under both.
        _execute_item(world, survey, "owner")
        _execute_item(world, survey, "title")
    survey.refresh_from_db()
    assert survey.churn == 3
    assert [run.status for run in _runs(survey)] == [RunStatus.CANCELED] * 3 + [RunStatus.WAITING]
    assert [run.get("title") for run in _history(survey)] == [ItemOutcome.ADVANCED] * 3 + [None]
    assert _results(survey, "title") == [("unresolved", UNCHECKED_DETAIL)]
    with system_context(reason="tests.workflows_checklists.questions"):
        questions = list(Decision.objects.order_by("pk"))
    # The owner's question was asked once and handed from run to run.
    assert [question.is_open for question in questions] == [True]


def _reviewer(survey_fields: dict[str, Any], world: Any, *relations: str) -> tuple[Any, Any]:
    """A person the owner question is put to, who is no administrator, and their survey."""
    with system_context(reason="tests.workflows_checklists.reviewer"):
        reviewer = get_user_model().objects.create_user(username="reviewer")
    survey = world.survey(reviewer=reviewer, **survey_fields)
    write_relationships([
        RelationshipTuple(to_object_ref(survey), relation, to_subject_ref(reviewer)) for relation in relations
    ])
    return reviewer, survey


def test_an_answer_that_changes_what_its_giver_may_not_change_is_refused_when_given(world: Any) -> None:
    reviewer, survey = _reviewer({}, world, "reader")
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)

    with pytest.raises(ValidationError, match="changes a record you may not change"):
        decide(decision, actor=reviewer, chosen=["harbour"])
    decision.refresh_from_db()
    assert decision.is_open
    survey.refresh_from_db()
    assert survey.owner_name == ""

    write_relationships([RelationshipTuple(to_object_ref(survey), "writer", to_subject_ref(reviewer))])
    with world.committing(execute=True):
        decide(decision, actor=reviewer, chosen=["harbour"])
    _wake(world, survey, decision)
    survey.refresh_from_db()
    assert (survey.owner_name, survey.updated_by) == ("Harbour Board", reviewer)


def test_an_answer_that_changes_nothing_needs_no_write_from_its_giver(world: Any) -> None:
    reviewer, survey = _reviewer({}, world, "reader")
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    with world.committing(execute=True):
        decide(decision, actor=reviewer, chosen=["unknown"])
    _wake(world, survey, decision)
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}]


def test_a_person_who_cannot_see_the_run_is_still_refused_once_the_record_has_moved(world: Any) -> None:
    reviewer, survey = _reviewer({}, world, "writer")
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    assert not WorkflowRun.objects.with_actor(reviewer).exists()
    _revise(survey, title="Harbour survey, second edition")
    with pytest.raises(ValidationError, match="changed after this question was asked"):
        decide(decision, actor=reviewer, chosen=["harbour"])


@pytest.mark.parametrize("woken", [False, True])
def test_a_refresh_leaves_a_run_whose_accepted_answer_is_not_applied_yet(world: Any, woken: bool) -> None:
    survey = world.survey(basis_note="first reading")
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    with world.committing(execute=True):
        decide(decision, actor=world.admin, chosen=["harbour"])
    if woken:
        # The wake arrived and no worker has picked the step up yet.
        with world.committing(execute=True):
            deliver_decision_wakes(world.sent, decision.pk)
    asking = StepRun.system_queryset().get(decision_id=decision.pk)
    assert asking.status == (StepRunStatus.READY if woken else StepRunStatus.WAITING)

    _revise(survey, title="Harbour survey, second edition")
    with pytest.raises(ChecklistRunBusy):
        _refresh(world, survey)
    first, second = _runs(survey)
    assert not first.is_terminal and second.status == RunStatus.RUNNING

    _wake(world, survey, decision)
    survey.refresh_from_db()
    assert survey.owner_name == "Harbour Board"
    assert _history(survey)[0] == {"title": ItemOutcome.DONE, "owner": ItemOutcome.ADVANCED}


def test_a_withdrawn_question_does_not_keep_its_run_from_being_cancelled(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    with world.committing(execute=True), system_context(reason="tests.workflows_checklists.withdraw"):
        decision.withdraw(actor=world.admin, reason="No longer needed.")

    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    first, second = _runs(survey)
    assert (first.status, second.status) == (RunStatus.CANCELED, RunStatus.RUNNING)


def test_an_answer_that_sets_a_field_its_giver_may_not_write_is_refused_when_given(world: Any) -> None:
    reviewer, survey = _reviewer({}, world, "writer")
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)

    with pytest.raises(ValidationError, match="changes a record you may not change"):
        decide(decision, actor=reviewer, chosen=["seal"])
    decision.refresh_from_db()
    assert decision.is_open

    with world.committing(execute=True):
        decide(decision, actor=world.admin, chosen=["seal"])
    _wake(world, survey, decision)
    survey.refresh_from_db()
    assert survey.sealed_note == "Owner unknown"


def test_a_start_that_another_refresh_made_with_other_items_is_taken_as_made(world: Any) -> None:
    survey = world.survey()
    token = _token(survey)
    refresh_module._start(world.workflow, survey, ["title"], token, unchecked=(), after=0)
    refresh_module._start(world.workflow, survey, ["title", "owner"], token, unchecked=(), after=0)
    (run,) = _runs(survey)
    assert [item["key"] for item in run.input["items"]] == ["title"]


def _run_lines(survey: Any, reader: Any) -> list[Any]:
    """The survey's timeline as ``reader`` sees it, its run lines only."""
    return [entry for entry in Timeline(survey, reader).page().entries if entry.kind == "workflows.run"]


def test_each_row_of_a_checklist_run_is_named_by_its_check(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    (run,) = _runs(survey)
    rows = list(StepRun.system_queryset().filter(run=run, node_key="items.body").order_by("map_index"))
    assert [(row.label, str(row)) for row in rows] == [
        ("Title present", "Title present"), ("Owner known", "Owner known"),
    ]
    assert rows[0].outcome_label == "Checked"


def test_a_record_reads_its_checklist_run_in_words_and_only_its_newest(world: Any) -> None:
    reviewer, survey = _reviewer({}, world, "writer")
    _refresh(world, survey)
    _execute(world, survey)
    (line,) = _run_lines(survey, world.admin)
    assert line.title == world.workflow.name
    assert line.detail == f"1 of 2 done · Waiting for {reviewer}: Owner known"
    assert line.children == [] or all(child.kind != "workflows.run" for child in line.children)

    for title in ("Harbour survey, second edition", "Harbour survey, third edition"):
        _revise(survey, title=title)
        _refresh(world, survey)
        _execute(world, survey)
    assert [run.status for run in _runs(survey)] == [RunStatus.CANCELED, RunStatus.CANCELED, RunStatus.WAITING]
    (line,) = _run_lines(survey, world.admin)
    assert line.detail == f"1 of 2 done · Waiting for {reviewer}: Owner known"
    assert [(child.kind, child.count) for child in line.children if child.kind == "workflows.run"] == [
        ("workflows.run", 2),
    ]

    _answer_as(world, survey, reviewer, "unknown")
    (line,) = _run_lines(survey, world.admin)
    assert line.detail == "Done"


def _answer_as(world: Any, survey: Any, person: Any, chosen: str) -> None:
    decision = _open_question(survey)
    with world.committing(execute=True):
        decide(decision, actor=person, chosen=[chosen])
    _wake(world, survey, decision)


def test_a_run_a_reader_opened_is_listed_whatever_its_age(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    for title in ("Harbour survey", "Dock survey", "Pier survey"):
        _revise(survey, title=title)
        _refresh(world, survey)
        _execute(world, survey)
    oldest, _middle, newest = _runs(survey)

    def listed(**named: Any) -> list[int]:
        selection = TimelineSelection([survey], world.admin, run_limit=1, **named)
        ((_target, runs, _decisions),) = selection.entries(list(selection.runs))
        return [run.pk for run in runs]

    assert listed() == [newest.pk]
    assert listed(run=oldest) == [oldest.pk, newest.pk]


def test_a_record_says_which_checks_wait_on_a_question_as_each_reader_may_know(world: Any) -> None:
    reviewer, survey = _reviewer({}, world, "writer")
    with system_context(reason="tests.workflows_checklists.outsider"):
        outsider = get_user_model().objects.create_user(username="outsider")
    write_relationships([RelationshipTuple(to_object_ref(survey), "reader", to_subject_ref(outsider))])
    assert survey.checklist_waiting(actor=world.admin) == {}

    _refresh(world, survey)
    _execute(world, survey)
    question = _open_question(survey)

    mine = survey.checklist_waiting(actor=reviewer)
    assert set(mine) == {"owner"}
    assert (mine["owner"].record, mine["owner"].people, mine["owner"].mine) == (question, (str(reviewer),), True)
    hidden = survey.checklist_waiting(actor=outsider)
    assert (hidden["owner"].record, hidden["owner"].people, hidden["owner"].mine) == (None, (), False)

    _answer_as(world, survey, reviewer, "unknown")
    assert survey.checklist_waiting(actor=reviewer) == {}


def test_a_page_of_records_reads_its_waiting_questions_in_a_flat_statement_budget(world: Any) -> None:
    """A list asks once for the rows it shows: runs, waiting rows, readable questions, answerable ones."""

    def waiting(count: int) -> tuple[int, dict[Any, dict[str, Any]]]:
        surveys = [world.survey(title=f"Survey {index}") for index in range(count)]
        for survey in surveys:
            _refresh(world, survey)
            _execute(world, survey)
        with CaptureQueriesContext(connection) as queries:
            waits = Survey.checklist_waiting_page(surveys, actor=world.admin)
        assert {pk: set(keys) for pk, keys in waits.items()} == {survey.pk: {"owner"} for survey in surveys}
        assert all(wait.mine and wait.record == _open_question(survey)
                   for survey in surveys for wait in waits[survey.pk].values())
        return len(queries), waits

    one, _ = waiting(1)
    many, _ = waiting(6)
    assert one == many
    with CaptureQueriesContext(connection) as none:
        assert Survey.checklist_waiting_page([], actor=world.admin) == {}
    assert len(none) == 0


def test_a_record_says_whether_its_checks_are_running_or_due(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Running while a run is open; pending between runs while an item lacks a result at its token; else nothing."""

    survey, closed = world.survey(owner_name="Harbour Board"), world.survey(basis_note="closed")
    monkeypatch.setattr(
        Survey, "checklist_sweep_records", classmethod(lambda cls: cls._base_manager.exclude(basis_note="closed")),
    )
    # Nothing recorded yet: a refresh is due for the offered survey, never for the one left out.
    assert Survey.checklist_in_flight_page([survey, closed]) == {survey.pk: "pending"}
    _refresh(world, survey)
    assert survey.checklist_in_flight() == "running"
    _execute(world, survey)
    assert survey.checklist_in_flight() is None
    _revise(survey, title="Harbour survey, second edition")
    # It reads the stored state, as the statuses beside it do: the change is pending once a refresh reaches it.
    assert survey.checklist_in_flight() is None
    ChecklistState.objects.refresh(Survey._base_manager.filter(pk=survey.pk))
    assert survey.checklist_in_flight() == "pending"
    with CaptureQueriesContext(connection) as queries:
        Survey.checklist_in_flight_page([survey, closed])
    # Two reads, whatever the number of records; the system reads leave their audit rows.
    assert len([query for query in queries if query["sql"].lstrip().upper().startswith("SELECT")]) == 2


def test_in_flight_page_bounds_result_reads_to_the_subject_type(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    survey = world.survey(owner_name="Harbour Board")
    # A pinned reader survives the bridge's existing system scope. Its result
    # admission must retain that reader and the known subject type.
    monkeypatch.setattr(Survey, "checklist_sweep_records", classmethod(
        lambda cls: cls.objects.with_actor(world.admin),
    ))
    with actor_context(world.admin), CaptureQueriesContext(connection) as queries:
        assert Survey.checklist_in_flight_page([survey]) == {survey.pk: "pending"}
    # Completion is the stored state's: no result is read, and the state is bound to the subject's own type.
    statements = [query["sql"] for query in queries if "checklists_checkliststate" in query["sql"]]
    assert len(statements) == 1
    assert "test_workflows_checklists_filing" not in statements[0]
    assert "checklists_checklistresult" not in statements[0]


def test_in_flight_page_admits_parents_but_keeps_system_completion(world: Any) -> None:
    from rebac.models import SchemaOverride, SchemaPermission

    from angee.iam.testing import create_user

    survey = world.survey(owner_name="Harbour Board")
    outsider = create_user("no-survey-parent")
    assert Survey.checklist_in_flight_page([survey], actor=outsider) == {}
    assert Survey.checklist_in_flight_page([survey], actor=world.admin) == {survey.pk: "pending"}
    with system_context(reason="tests.workflows_checklists.complete"):
        for item in survey.checklist().items:
            survey.checklist_record(item.key, "passed")
    assert Survey.checklist_in_flight_page([survey], actor=world.admin) == {}
    target = SchemaPermission.objects.get(definition__resource_type="checklists/result", name="read")
    override = SchemaOverride.objects.create(
        kind=SchemaOverride.KIND_TIGHTEN, target=target, expression="nil", reason="tests.workflows_checklists",
    )
    try:
        assert not ChecklistResult.objects.for_parents(Survey, [survey.pk], actor=world.admin).exists()
        # A reader-hidden result must not turn completed system work into pending work.
        assert Survey.checklist_in_flight_page([survey], actor=world.admin) == {}
    finally:
        override.delete()


def test_a_record_its_model_no_longer_offers_keeps_the_checks_it_was_decided_on(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    monkeypatch.setattr(
        Survey, "checklist_sweep_records", classmethod(lambda cls: cls._base_manager.exclude(basis_note="closed")),
    )
    # Left out of the checks (posted, say), its token moves: its last results stay as recorded.
    _revise(survey, basis_note="closed", title="Harbour survey, decided")
    with actor_context(world.admin):
        decided = Survey.objects.get(pk=survey.pk).checklist_assessment()
    assert decided.closed and not decided.stale
    assert {item.key: item.status for item in decided.items} == {"title": "passed", "owner": "passed"}


def _listed_status(survey: Any) -> str:
    """The summary a list shows for the survey: the stored state's."""
    rows = Survey._base_manager.filter(pk=survey.pk)
    with system_context(reason="tests.workflows_checklists.listed"):
        return rows.annotate(status=checklist_status(rows)).values_list("status", flat=True).get()


def _assessed_status(world: Any, survey: Any) -> str:
    with actor_context(world.admin):
        return Survey.objects.get(pk=survey.pk).checklist_assessment().status


def test_a_refresh_brings_the_stored_state_to_the_token_before_its_run_records(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    assert _listed_status(survey) == _assessed_status(world, survey) == "passed"
    _revise(survey, title="Harbour survey, second edition")
    # A list shows what was assessed until the refresh reaches the change; the record's assessment does not wait.
    assert (_listed_status(survey), _assessed_status(world, survey)) == ("passed", "unresolved")
    _refresh(world, survey)
    assert ChecklistState._base_manager.get(parent_object_id=survey.pk).revision == _token(survey)
    assert _listed_status(survey) == _assessed_status(world, survey) == "unresolved"
    _execute(world, survey)
    assert _listed_status(survey) == _assessed_status(world, survey) == "passed"


def test_a_sweep_reaches_the_state_of_a_record_its_model_no_longer_offers(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    monkeypatch.setattr(
        Survey, "checklist_sweep_records", classmethod(lambda cls: cls._base_manager.exclude(basis_note="closed")),
    )
    _revise(survey, basis_note="closed", title="Harbour survey, decided")
    assert ChecklistState._base_manager.get(parent_object_id=survey.pk).closed is False
    _ask_for_sweep(world)
    _sweep(world)
    state = ChecklistState._base_manager.get(parent_object_id=survey.pk)
    # Closed, its results read as recorded: the state says so without any run for it.
    assert (state.closed, state.revision, state.status) == (True, _token(survey), "passed")
    assert _listed_status(survey) == _assessed_status(world, survey) == "passed"
    assert len(_runs(survey)) == 1


# Sweeps: every record of a model whose checklist is out of date, and no other.


def _ask_for_sweep(world: Any, times: int = 1) -> None:
    with world.committing(execute=True):
        for _ in range(times):
            Survey.refresh_checklists()


def _sweeps_asked(world: Any) -> list[dict[str, Any]]:
    return [envelope for name, envelope in world.sent if name == SWEEP_TASK]


def _sweep(world: Any) -> None:
    """The task a sweep request sends, with its after-commit work done."""
    with world.committing(execute=True):
        sweep(Survey._meta.label)


def _sweep_due() -> bool:
    return bool(ChecklistSweep._base_manager.get(model_label=Survey._meta.label).due)


def _refreshed(monkeypatch: pytest.MonkeyPatch, fail: dict[int, Exception] | None = None) -> list[int]:
    """Note each record a sweep refreshes, raising for the ones in ``fail``."""
    seen: list[int] = []
    refresh_record = refresh_module.refresh_record

    def noting(record: Any, **options: Any) -> bool:
        seen.append(record.pk)
        if fail and record.pk in fail:
            raise fail[record.pk]
        return refresh_record(record, **options)

    monkeypatch.setattr(refresh_module, "refresh_record", noting)
    return seen


def test_the_selection_takes_the_records_a_refresh_would_act_on_in_one_statement(world: Any) -> None:
    new, running, moved, settled, revised = (
        world.survey(title=f"Survey {number}", owner_name="Harbour Board") for number in range(5)
    )
    for survey in (running, moved, settled, revised):
        _refresh(world, survey)
    for survey in (settled, revised):
        _execute(world, survey)
    # One run open at an earlier token, and one finished checklist whose record then changed.
    _revise(moved, title="Survey 2, second edition")
    _revise(revised, title="Survey 4, second edition")

    with CaptureQueriesContext(connection) as queries:
        taken = records_to_refresh(Survey._base_manager.all())
    assert set(taken) == {new.pk, moved.pk, revised.pk}
    # One statement reads every record, its stored state and its runs; the moved states are then assessed at the
    # tokens it read, and the others are REBAC's own guard and audit rows.
    statements = [query["sql"] for query in queries if '"rebac_' not in query["sql"]]
    (selection,) = (sql for sql in statements if WorkflowRun._meta.db_table in sql)
    assert Survey._meta.db_table in selection and "checklists_checkliststate" in selection
    # Each record's token is computed once, however many items and runs are compared with it.
    assert sum(sql.upper().count("SHA256(") for sql in statements) == 1
    # Only a record with results has a state: the revised one's moved to its token.
    states = ChecklistState._base_manager.filter(parent_object_id__in=[moved.pk, revised.pk])
    assert {state.parent_object_id: state.revision for state in states} == {revised.pk: _token(revised)}
    with CaptureQueriesContext(connection) as again:
        assert not records_to_refresh(Survey._base_manager.filter(pk__in=[running.pk, settled.pk]))
    # Nothing moved: the selection alone.
    assert len([query for query in again if '"rebac_' not in query["sql"]]) == 1


def test_a_burst_of_requests_sends_one_sweep_and_one_more_once_it_began(world: Any) -> None:
    world.survey()
    with system_context(reason="tests.workflows_checklists.editor"):
        editor = get_user_model().objects.create_user(username="editor")
    # Whoever changed the row asks: the mark is the bridge's bookkeeping, not that person's record.
    with actor_context(editor), world.committing(execute=True):
        for _ in range(3):
            Survey.refresh_checklists()
        assert _sweeps_asked(world) == []
    assert [envelope["kwargs"] for envelope in _sweeps_asked(world)] == [{"model_label": Survey._meta.label}]
    _ask_for_sweep(world)
    assert len(_sweeps_asked(world)) == 1

    _sweep(world)
    _ask_for_sweep(world, times=2)
    assert len(_sweeps_asked(world)) == 2


def test_a_sweep_refreshes_only_the_records_whose_checklist_is_out_of_date(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting, settled = world.survey(owner_name="Harbour Board"), world.survey(owner_name="Harbour Board")
    _refresh(world, settled)
    _execute(world, settled)
    refreshed = _refreshed(monkeypatch)

    _ask_for_sweep(world)
    _sweep(world)
    assert refreshed == [waiting.pk]
    assert (len(_runs(waiting)), len(_runs(settled))) == (1, 1)

    # No request since that sweep began: a second task drains what the stored states say, and the settled
    # record's state still says complete at the token it was assessed at.
    _revise(settled, title="Settled survey, second edition")
    _sweep(world)
    assert refreshed == [waiting.pk]

    _ask_for_sweep(world)
    _sweep(world)
    assert refreshed == [waiting.pk, settled.pk]
    assert len(_runs(settled)) == 2 and _runs(settled)[-1].status == RunStatus.RUNNING


def test_a_sweep_leaves_out_the_records_its_model_does_not_offer(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    offered, closed = world.survey(), world.survey(basis_note="closed")
    monkeypatch.setattr(
        Survey, "checklist_sweep_records", classmethod(lambda cls: cls._base_manager.exclude(basis_note="closed")),
    )
    _ask_for_sweep(world)
    _sweep(world)
    assert (len(_runs(offered)), len(_runs(closed))) == (1, 0)


def test_a_refresh_starts_nothing_for_a_record_its_model_no_longer_offers(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh asked for while the record was offered and run after it left: the population decides for both."""

    survey = world.survey()
    _refresh(world, survey)
    (first,) = _runs(survey)
    monkeypatch.setattr(
        Survey, "checklist_sweep_records", classmethod(lambda cls: cls._base_manager.exclude(basis_note="closed")),
    )
    _revise(survey, basis_note="closed", title="Harbour survey, closed")
    _refresh(world, survey)
    first.refresh_from_db()
    # The run at the token it left is ended; nothing is started at the new one, and nothing recorded.
    assert first.status == RunStatus.CANCELED and len(_runs(survey)) == 1
    assert ChecklistResult._base_manager.filter(parent_object_id=survey.pk).count() == 0

    _revise(survey, basis_note="", title="Harbour survey, reopened")
    _refresh(world, survey)
    assert len(_runs(survey)) == 2


@pytest.mark.parametrize("error", [RuntimeError("The record cannot be read."), ChecklistRunBusy("At work.")])
def test_one_record_a_sweep_cannot_refresh_does_not_stop_the_others(
    world: Any, monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    failing, others = world.survey(), [world.survey(), world.survey()]
    refreshed = _refreshed(monkeypatch, fail={failing.pk: error})
    _ask_for_sweep(world)
    _sweep(world)
    assert sorted(refreshed) == sorted([failing.pk, *(survey.pk for survey in others)])
    assert _runs(failing) == [] and all(len(_runs(survey)) == 1 for survey in others)


def test_a_sweep_waits_its_turn_while_another_is_at_work(world: Any) -> None:
    survey = world.survey()
    _ask_for_sweep(world)
    with task_lock(LockKey("workflows_checklists", ("sweep", Survey._meta.label_lower))):
        with pytest.raises(Retry):
            sweep(Survey._meta.label)
    assert _runs(survey) == [] and _sweep_due()

    _sweep(world)
    assert len(_runs(survey)) == 1 and not _sweep_due()


def test_a_sweep_out_of_time_asks_for_another(world: Any) -> None:
    surveys = [world.survey(), world.survey()]
    _ask_for_sweep(world)
    with world.committing(execute=True):
        assert sweep_records(Survey, until=monotonic() - 1)
    assert all(_runs(survey) == [] for survey in surveys)
    assert len(_sweeps_asked(world)) == 2 and _sweep_due()


def test_the_scheduled_sweep_drains_every_minute_and_makes_the_full_pass_every_hour(world: Any, settings) -> None:
    settled = world.survey(owner_name="Harbour Board")
    _refresh(world, settled)
    _execute(world, settled)
    subjects = [apps.get_model("referencepermissions", "Selection")._meta.label, Permit._meta.label, Survey._meta.label]
    assert settings.CELERY_BEAT_SCHEDULE[SWEEP_ALL_TASK] == {
        "task": SWEEP_ALL_TASK,
        "schedule": float(SWEEP_ALL_SECONDS),
        "options": {"expires": SWEEP_ALL_SECONDS},
    }
    assert settings.CELERY_BEAT_SCHEDULE[FULL_PASS_ENTRY] == {
        "task": SWEEP_ALL_TASK,
        "schedule": float(FULL_PASS_SECONDS),
        "kwargs": {"full_pass": True},
        "options": {"expires": FULL_PASS_SECONDS},
    }

    # Every minute: a drain of each model, which lapses with its tick and sets no model due.
    with world.committing(execute=True):
        sweep_all()
    assert [(envelope["kwargs"]["model_label"], envelope["expires"]) for envelope in _sweeps_asked(world)] == [
        (label, SWEEP_ALL_SECONDS) for label in subjects
    ]
    assert not ChecklistSweep._base_manager.filter(due=True).exists()
    # A change no request named waits for the full pass: the drain reads the stored state, complete.
    _revise(settled, title="Harbour survey, second edition")
    _sweep(world)
    assert len(_runs(settled)) == 1

    # Every hour: each model set due once, with the task behind the flag that never lapses.
    for _ in range(2):
        with world.committing(execute=True):
            sweep_all(full_pass=True)
    assert [(envelope["kwargs"]["model_label"], envelope["expires"]) for envelope in _sweeps_asked(world)][
        len(subjects):
    ] == [(label, None) for label in subjects]
    _sweep(world)
    assert len(_runs(settled)) == 2 and not _sweep_due()


def test_a_sweep_nobody_asked_for_drains_the_stored_backlog_without_reading_a_token(
    world: Any, settings: Any,
) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY = 1
    first, second = (world.survey(owner_name="Harbour Board", title=f"Survey {number}") for number in range(2))
    for survey in (first, second):
        _refresh(world, survey)
        _execute(world, survey)
        _revise(survey, title=f"{survey.title}, second edition")
    _ask_for_sweep(world)
    _sweep(world)
    # The full pass brought both states to their tokens; the one place went to the newest record.
    assert [len(_runs(survey)) for survey in (first, second)] == [1, 2]
    _execute(world, second)

    with CaptureQueriesContext(connection) as queries:
        assert ChecklistState.objects.incomplete(Survey._base_manager.all()) == [first.pk]
    assert not any("SHA256(" in query["sql"].upper() for query in queries)
    _sweep(world)
    assert [len(_runs(survey)) for survey in (first, second)] == [2, 2]
    _execute(world, first)

    # A model left due by a lost task gets its full pass from the next drain.
    _revise(second, title="Survey 1, third edition")
    assert ChecklistSweep.objects.request(Survey)
    _sweep(world)
    assert len(_runs(second)) == 3 and not _sweep_due()


def test_switching_an_item_off_marks_it_without_a_run_and_on_again_restores_its_result(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    token = _token(survey)

    _revise(survey, skipped={"owner": ["on_request"]})
    # Until a refresh reads the selection, the stored state shows what it was assessed at.
    assert survey.checklist_in_flight() is None
    assert list(records_to_refresh(Survey._base_manager.filter(pk=survey.pk))) == [survey.pk]
    assert survey.checklist_in_flight() == "pending"
    _refresh(world, survey)
    # Configuration, not content: the token stays, the title keeps its result, and no run starts.
    assert _token(survey) == token and len(_runs(survey)) == 1
    assert _results(survey, "owner") == [
        ("passed", "Owner on file."), ("not_applicable", "Switched off at the surveyor's request."),
    ]
    assert _results(survey, "title") == [("passed", "Title present.")]
    assert survey.checklist_in_flight() is None

    _revise(survey, skipped={})
    _refresh(world, survey)
    assert len(_runs(survey)) == 1
    assert [status for status, _detail in _results(survey, "owner")] == ["passed", "not_applicable", "passed"]
    assert survey.checklist_in_flight() is None


def test_a_switched_off_item_is_marked_again_at_new_content_and_one_switched_on_runs_alone(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board", skipped={"owner": []})
    _refresh(world, survey)
    # Switched off from the start: marked, and the run carries the title alone.
    assert [item["key"] for item in _runs(survey)[0].input["items"]] == ["title"]
    assert _results(survey, "owner") == [("not_applicable", "Switched off: the check did not run.")]
    _execute(world, survey)

    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    # New content: the mark is recorded again at the new token without being run, and the title is checked.
    assert [item["key"] for item in _runs(survey)[-1].input["items"]] == ["title"]
    assert [status for status, _detail in _results(survey, "owner")] == ["not_applicable", "not_applicable"]
    _execute(world, survey)

    _revise(survey, skipped={})
    _refresh(world, survey)
    # Switched on at content it was never checked at: its switched_on mark says so, and it runs, alone.
    assert _results(survey, "owner")[-1] == ("not_applicable", "Switched on: checked once the current check run ends.")
    assert len(_runs(survey)) == 3 and [item["key"] for item in _runs(survey)[-1].input["items"]] == ["owner"]
    assert survey.checklist_in_flight() == "running"
    _execute(world, survey)
    assert _results(survey, "owner")[-1] == ("passed", "Owner on file.")
    assert _results(survey, "title") == [("passed", "Title present."), ("passed", "Title present.")]


def test_an_item_switched_on_while_a_run_waits_on_a_question_is_applied_at_once(world: Any) -> None:
    # Checked, then switched off, while the run at the token waits on the owner question.
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    (run,) = _runs(survey)
    assert run.status == RunStatus.WAITING and _results(survey, "title") == [("passed", "Title present.")]
    _revise(survey, skipped={"title": []})
    _refresh(world, survey)
    assert _results(survey, "title")[-1] == ("not_applicable", "Switched off: the check did not run.")
    # Switched on with the question still open: its result at the unchanged token is restored at once, and the
    # run is left as it is.
    _revise(survey, skipped={})
    assert list(records_to_refresh(Survey._base_manager.filter(pk=survey.pk))) == [survey.pk]
    _refresh(world, survey)
    assert _results(survey, "title")[-1] == ("passed", "Title present.")
    assert [(row.pk, row.status) for row in _runs(survey)] == [(run.pk, RunStatus.WAITING)]
    assert _open_question(survey).is_open


def _switched_on_while_its_question_waits(world: Any) -> tuple[Any, Any]:
    """A survey whose title was switched off from the start and is switched on while the owner question waits."""
    survey = world.survey(skipped={"title": []})
    _refresh(world, survey)
    _execute(world, survey)
    (run,) = _runs(survey)
    assert run.status == RunStatus.WAITING and [item["key"] for item in run.input["items"]] == ["owner"]
    _revise(survey, skipped={})
    _refresh(world, survey)
    return survey, run


def test_an_item_switched_on_without_a_result_is_marked_at_once_and_checked_once_the_open_run_ends(
    world: Any,
) -> None:
    survey, run = _switched_on_while_its_question_waits(world)
    # Its switched_on mark is recorded at once, and no second run starts while this one is open.
    assert _results(survey, "title")[-1] == ("not_applicable", "Switched on: checked once the current check run ends.")
    assert len(_runs(survey)) == 1
    token = _token(survey)
    # The question is answered without changing the survey, and the run ends at the same token: its end asks
    # for the survey's refresh at once.
    ChecklistSweep.objects.take(Survey)
    world.sent.clear()
    _answer(world, survey, "unknown")
    run.refresh_from_db()
    assert run.is_terminal and _token(survey) == token
    assert [envelope["kwargs"] for name, envelope in world.sent if name == REFRESH_TASK] == [
        {"model_label": Survey._meta.label, "object_id": survey.pk},
    ]
    # The minute's drain, reading the stored state alone, takes it too, and starts the title's check alone.
    ChecklistSweep.objects.take(Survey)
    _sweep(world)
    assert [item["key"] for item in _runs(survey)[-1].input["items"]] == ["title"]
    _execute(world, survey)
    assert _results(survey, "title")[-1] == ("passed", "Title present.")


def test_a_state_kept_under_the_earlier_rule_says_check_once_refreshed_and_waits_for_the_open_run(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    survey, _run = _switched_on_while_its_question_waits(world)
    # As the earlier rule kept it: its standing switched_on mark read "on", under that rule's digest.
    monkeypatch.setattr(checklist_contracts, "CHECKLIST_RULE_VERSION", 1)
    earlier = Survey.checklist().digest
    monkeypatch.undo()
    with system_context(reason="tests.workflows_checklists.earlier_rule"):
        ChecklistState._base_manager.filter(parent_object_id=survey.pk).update(
            digest=earlier, unapplied={"title": "on"},
        )
    (answer,) = ChecklistState.objects.refresh(
        Survey._base_manager.filter(pk=survey.pk), opened_runs=refresh_module._open_runs(Survey),
    ).values()
    # Its digest is the earlier rule's, so it is assessed again: the mark stands, which the open run waits on.
    assert dict(answer.unapplied) == {"title": "check"} and not answer.applies_selection
    assert ChecklistState._base_manager.get(parent_object_id=survey.pk).unapplied == {"title": "check"}
    assert not refresh_module._acts(answer)
    assert list(records_to_refresh(Survey._base_manager.filter(pk=survey.pk))) == []


def test_a_saturated_sweep_applies_a_switch_on_and_leaves_a_standing_mark_to_wait(
    world: Any, settings: Any,
) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY = 1
    # Checked, switched off and marked: switched on again, its result needs restoring.
    restored = world.survey(owner_name="Harbour Board", title="Restored")
    _refresh(world, restored)
    _execute(world, restored)
    _revise(restored, skipped={"title": []})
    _refresh(world, restored)
    # Switched on with no run open: its switched_on mark stands, and its check needs a run.
    waiting = world.survey(owner_name="Harbour Board", title="Waiting", skipped={"title": []})
    _refresh(world, waiting)
    _execute(world, waiting)
    _revise(waiting, skipped={})
    ChecklistResult.objects.select(waiting, revision=_token(waiting))
    assert _results(waiting, "title")[-1][1] == "Switched on: checked once the current check run ends."
    # The one place is taken by another survey's running check.
    busy = world.survey(owner_name="Harbour Board", title="Busy")
    _refresh(world, busy)
    assert _runs(busy)[0].status == RunStatus.RUNNING
    _revise(restored, skipped={})
    _ask_for_sweep(world)
    _sweep(world)
    # The switch-on is applied without a place: the title's result restored, no run started. The standing mark
    # waits for a place.
    assert _results(restored, "title")[-1] == ("passed", "Title present.")
    assert (len(_runs(restored)), len(_runs(waiting))) == (1, 1)


def test_an_item_switched_off_while_its_run_is_open_ends_stale_and_is_marked(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _revise(survey, skipped={"owner": []})
    _execute(world, survey)
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.STALE}]
    assert _results(survey, "owner") == []

    _refresh(world, survey)
    assert _results(survey, "owner") == [("not_applicable", "Switched off: the check did not run.")]
    assert len(_runs(survey)) == 1


def test_switching_off_an_item_whose_question_is_open_withdraws_it_and_its_run_ends(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    (run,) = _runs(survey)
    assert run.status == RunStatus.WAITING and survey.checklist_in_flight() == "running"
    decision = _open_question(survey)

    _revise(survey, skipped={"owner": []})
    _refresh(world, survey)
    with system_context(reason="tests.workflows_checklists.question"):
        decision.refresh_from_db()
    assert not decision.is_open and decision.verdict == []
    _wake(world, survey, decision)
    run.refresh_from_db()
    # The withdrawn question ends its item stale, so the run ends and nothing waits.
    assert run.is_terminal and _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.STALE}]
    assert _results(survey, "owner")[-1] == ("not_applicable", "Switched off: the check did not run.")
    assert survey.checklist_in_flight() is None

    # Switched on again at the same token: its unresolved finding is not restored; it runs, alone, and asks again.
    _revise(survey, skipped={})
    _refresh(world, survey)
    assert _results(survey, "owner")[-1] == ("not_applicable", "Switched on: checked once the current check run ends.")
    assert [item["key"] for item in _runs(survey)[-1].input["items"]] == ["owner"]
    _execute(world, survey)
    assert _open_question(survey).pk != decision.pk


def test_an_item_switched_off_after_its_finding_recorded_asks_nothing(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    survey = world.survey()
    _refresh(world, survey)
    recording = Survey.checklist_record

    def record_then_switch_off(self: Any, key: str, *args: Any, **kwargs: Any) -> Any:
        result = recording(self, key, *args, **kwargs)
        if key == "owner":
            # The switch-off lands between the step's recording and its question.
            _revise(survey, skipped={"owner": []})
        return result

    monkeypatch.setattr(Survey, "checklist_record", record_then_switch_off)
    _execute(world, survey)
    with system_context(reason="tests.workflows_checklists.question"):
        assert not Decision.objects.for_records(survey).exists()
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}]
    monkeypatch.undo()
    _refresh(world, survey)
    assert _results(survey, "owner")[-1] == ("not_applicable", "Switched off: the check did not run.")


def test_an_answer_about_an_item_switched_off_is_refused_when_given_and_never_applied(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    _revise(survey, skipped={"owner": []})
    # The person is told at once: the question no longer stands.
    with pytest.raises(ValidationError, match="record changed"), world.committing(execute=True):
        decide(decision, actor=world.admin, chosen=["harbour"])

    # An answer given before the switch-off is not applied by its step, which ends the item stale.
    other = world.survey()
    _refresh(world, other)
    _execute(world, other)
    asked = _open_question(other)
    with world.committing(execute=True):
        decide(asked, actor=world.admin, chosen=["harbour"])
    _revise(other, skipped={"owner": []})
    _wake(world, other, asked)
    other.refresh_from_db()
    assert other.owner_name == "" and _history(other) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.STALE}]


def test_a_changed_selection_rule_reaches_its_records_by_a_requested_sweep(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    # The selection's value is unchanged; its rule now switches the owner check off.
    monkeypatch.setattr(Survey, "checklist_switched_off", classmethod(lambda cls, selection: {"owner": ()}))
    _ask_for_sweep(world)
    _sweep(world)
    assert _results(survey, "owner")[-1] == ("not_applicable", "Switched off: the check did not run.")
    assert len(_runs(survey)) == 1


def test_a_sweep_applies_a_changed_selection_without_taking_a_place_from_the_running_checks(
    world: Any, settings: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY = 1
    surveys = [world.survey(owner_name="Harbour Board", title=f"Survey {number}") for number in range(3)]
    for survey in surveys:
        _refresh(world, survey)
        _execute(world, survey)
    busy = world.survey(owner_name="Harbour Board")
    _refresh(world, busy)
    assert _runs(busy)[0].status == RunStatus.RUNNING
    for survey in surveys[:2]:
        _revise(survey, skipped={"owner": ["on_request"]})
    waiting = world.survey(owner_name="Harbour Board")
    refreshed = _refreshed(monkeypatch)

    _ask_for_sweep(world)
    _sweep(world)
    # The two whose selection moved are marked although the one place is taken; the new survey waits for it.
    assert refreshed == [surveys[1].pk, surveys[0].pk]
    assert [_results(survey, "owner")[-1][0] for survey in surveys] == ["not_applicable", "not_applicable", "passed"]
    assert [len(_runs(survey)) for survey in (*surveys, waiting)] == [1, 1, 1, 0]


def test_a_refresh_that_starts_no_run_takes_no_place_from_one_that_does(
    world: Any, settings: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY = 1
    needing = world.survey(owner_name="Harbour Board", title="Never checked")
    toggled = world.survey(owner_name="Harbour Board", title="Toggled")
    _refresh(world, toggled)
    _execute(world, toggled)
    _revise(toggled, skipped={"owner": []})
    refreshed = _refreshed(monkeypatch)

    _ask_for_sweep(world)
    _sweep(world)
    # The newest first: its mark starts no run, so the one place goes to the record that needs a check.
    assert refreshed == [toggled.pk, needing.pk]
    assert (len(_runs(toggled)), len(_runs(needing))) == (1, 1)
    assert _results(toggled, "owner")[-1][0] == "not_applicable"


def test_a_selection_is_marked_where_the_principal_reads_the_token_without_a_standing_write(world: Any) -> None:
    # The check workflow's user reads the survey, and writes only while a run it was admitted for is open.
    survey = _outside(world, reads=True, grants_write_on_run=True, owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    assert [status for status, _detail in _results(survey, "owner")] == ["passed"]
    assert not survey.with_actor(world.workflow.user).has_access("write")

    _revise(survey, skipped={"owner": []})
    _refresh(world, survey)
    # The mark is configuration the checklist owner records: no write of that user's, and no run.
    assert _results(survey, "owner")[-1] == ("not_applicable", "Switched off: the check did not run.")
    assert len(_runs(survey)) == 1
    assert not survey.with_actor(world.workflow.user).has_access("write")


def test_a_sweep_logs_a_selection_its_rule_refuses_and_goes_on_with_the_others(
    world: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    refused = world.survey(owner_name="Harbour Board", title="Refused", skipped={"no_such_check": []})
    accepted = world.survey(owner_name="Harbour Board", title="Accepted", skipped={"owner": []})
    with caplog.at_level("ERROR"):
        _ask_for_sweep(world)
        _sweep(world)
    assert f"{Survey._meta.label} {refused.pk}" in caplog.text
    assert _runs(refused) == []
    assert _results(accepted, "owner") == [("not_applicable", "Switched off: the check did not run.")]
    assert [item["key"] for item in _runs(accepted)[0].input["items"]] == ["title"]


def test_a_change_coalesced_from_the_checklist_state_names_it_and_a_nested_write_is_still_refreshed(
    world: Any,
) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    heard: list[str | None] = []

    def observe(sender: Any, *, payload: Any, **kwargs: Any) -> None:
        # A product observer: it asks for a sweep on a write of the record, and skips a change coalesced from
        # the record's checklist state. This one also writes a column the token reads when it sees one.
        del sender, kwargs
        heard.append(payload.coalesced_from)
        if payload.coalesced_from is None:
            Survey.refresh_checklists()
            return
        with system_context(reason="tests.workflows_checklists.nested"):
            Survey.objects.filter(pk=payload.instance.pk).update(churn=models.F("churn") + 1)
        publish_change(payload.instance, action="update", update_fields=["churn"])

    change_published.connect(observe, sender=Survey, weak=False, dispatch_uid="tests.workflows_checklists.nested")
    try:
        _revise(survey, title="Harbour survey, second edition")
        with world.committing(execute=True):
            assert list(records_to_refresh(Survey._base_manager.all())) == [survey.pk]
        # The state's publication names its batch's model and asks for nothing; the real write it caused does.
        assert heard == ["checklists.ChecklistState", None]
        assert len(_sweeps_asked(world)) == 1
    finally:
        change_published.disconnect(sender=Survey, dispatch_uid="tests.workflows_checklists.nested")


def test_a_refresh_with_no_run_to_end_or_start_takes_no_lock_and_reads_no_history(world: Any) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)

    # Blocking reacquisition of the same refresh lock would be refused.
    key = record_lock_key(Survey._meta.label_lower, survey.pk, "checklist")
    with task_lock(key) as acquired:
        assert acquired
        with CaptureQueriesContext(connection) as queries:
            _refresh(world, survey)
    # The due selector reads open runs in its survey query; no separate history lookup follows.
    (statement,) = (query["sql"] for query in queries if WorkflowRun._meta.db_table in query["sql"])
    assert Survey._meta.db_table in statement
    assert len(_runs(survey)) == 1


# A record outside the reach of its check workflow's user.


def _outside(world: Any, *, reads: bool, **fields: Any) -> Any:
    """Create a survey its check workflow's user may read at most, and never record on."""
    with system_context(reason="tests.workflows_checklists.outside"):
        survey = Survey.objects.create(**{"title": "Harbour survey", **fields})
    if reads:
        write_relationships([RelationshipTuple(to_object_ref(survey), "reader", to_subject_ref(world.workflow.user))])
    return survey


def _revoke(record: Any, relation: str, holder: Any) -> None:
    """Take a relation on ``record`` away from the user or workflow that held it."""
    target, subject = to_object_ref(record), to_subject_ref(holder).object
    delete_relationships(RelationshipFilter(
        resource_type=target.resource_type, resource_id=target.resource_id, relation=relation,
        subject_type=subject.resource_type, subject_id=subject.resource_id,
    ))


def _said(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What the addon logged, which is never a traceback here."""
    assert all(record.exc_info is None for record in caplog.records)
    return [record.getMessage() for record in caplog.records]


def test_refresh_admits_the_subject_before_requiring_result_create(world: Any) -> None:
    survey = _outside(world, reads=True, grants_write_on_run=True, owner_name="Harbour Board")
    assert not survey.with_actor(world.workflow.user).has_access("write")
    _refresh(world, survey)
    assert len(_runs(survey)) == 1
    assert survey.with_actor(world.workflow.user).has_access("write")
    _execute(world, survey)
    assert _runs(survey)[0].status == RunStatus.SUCCEEDED
    assert _results(survey, "owner") == [("passed", "Owner on file.")]
    assert not survey.with_actor(world.workflow.user).has_access("write")


def test_refresh_post_admission_denial_rolls_back_grants_work_and_dispatch(world: Any, monkeypatch) -> None:
    survey = _outside(world, reads=True, grants_write_on_run=True)
    seen = []

    def denied(manager, record):
        seen.append(record.with_actor(world.workflow.user).has_access("write"))
        return False

    monkeypatch.setattr(checklist_managers.ChecklistResultManager, "can_record", denied)
    world.sent.clear()
    _refresh(world, survey)
    assert seen == [True]
    assert not _runs(survey)
    assert not StepRun._base_manager.exists()
    assert not apps.get_model("workflows", "StepRecord")._base_manager.exists()
    assert not world.sent
    assert not survey.with_actor(world.workflow.user).has_access("write")


def test_exhausted_refresh_records_inside_an_admitted_run_and_settles_empty_work(world: Any, settings) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS = 1
    survey = _outside(world, reads=True, grants_write_on_run=True)
    first = WorkflowRun.objects.start(
        world.workflow, actor=world.workflow.user, subject=survey, by_record=True,
        input={"items": [{"key": key, "revision": _token(survey)} for key in Survey.checklist().keys]},
    )
    WorkflowRun.objects.cancel(first, actor=world.admin)
    assert not survey.with_actor(world.workflow.user).has_access("write")
    _refresh(world, survey)
    assert _results(survey, "title") == _results(survey, "owner") == [("unresolved", UNCHECKED_DETAIL)]
    assert [run.status for run in _runs(survey)] == [RunStatus.CANCELED, RunStatus.CANCELED]
    assert _runs(survey)[-1].input == {"items": []}
    assert not StepRun._base_manager.exclude(status__in=StepRunStatus.terminal_values()).exists()
    assert not survey.with_actor(world.workflow.user).has_access("write")
    _refresh(world, survey)
    assert len(_runs(survey)) == 2


def test_overlapping_admitted_runs_keep_the_writer_until_the_last_cancellation(world: Any) -> None:
    survey = _outside(world, reads=True, grants_write_on_run=True)
    _refresh(world, survey)
    [first] = _runs(survey)
    second = WorkflowRun.objects.start(
        world.workflow, actor=world.workflow.user, subject=survey, by_record=True, input=first.input,
    )
    WorkflowRun.objects.cancel(first, actor=world.admin)
    assert survey.with_actor(world.workflow.user).has_access("write")
    WorkflowRun.objects.cancel(second, actor=world.admin)
    assert not survey.with_actor(world.workflow.user).has_access("write")


def test_refused_subject_admission_leaves_no_grant_or_run(world: Any) -> None:
    survey = _outside(world, reads=True, grants_write_on_run=True, refuse_run=True)
    _refresh(world, survey)
    assert not _runs(survey)
    assert not survey.with_actor(world.workflow.user).has_access("write")


def test_exact_discard_settles_the_subjects_temporary_writer(world: Any) -> None:
    survey = _outside(world, reads=True, grants_write_on_run=True)
    _refresh(world, survey)
    [run] = _runs(survey)
    assert survey.with_actor(world.workflow.user).has_access("write")
    assert WorkflowRun.objects.discard_exact([run.pk], actor=world.admin) == 1
    assert not survey.with_actor(world.workflow.user).has_access("write")
    assert Survey._base_manager.filter(pk=survey.pk).exists()


@pytest.mark.parametrize("reads", [True, False], ids=["may-read", "may-not-read"])
def test_a_record_its_workflows_user_may_not_record_on_gets_no_run_and_no_result(
    world: Any, reads: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    survey = _outside(world, reads=reads, owner_name="Harbour Board")
    with caplog.at_level(logging.WARNING, logger="angee.workflows_checklists"):
        for _ in range(3):
            _refresh(world, survey)
    # Every item of a run would be refused the same way, and so would the result that says so.
    assert _runs(survey) == [] and not ChecklistResult._base_manager.exists()
    assert _said(caplog) == [
        f"{Survey._meta.label} {survey.pk} is outside the reach of workflow {Survey.checklist_workflow_key}'s user"
        " and was not checked.",
    ] * 3

    write_relationships([RelationshipTuple(to_object_ref(survey), "checker", to_subject_ref(world.workflow.user))])
    _refresh(world, survey)
    _execute(world, survey)
    assert _history(survey) == [{"title": ItemOutcome.DONE, "owner": ItemOutcome.DONE}]


def test_a_sweep_says_once_how_many_records_are_outside_reach_and_the_drain_leaves_them(
    world: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked = world.survey(owner_name="Harbour Board")
    outside = [_outside(world, reads=True), _outside(world, reads=False)]
    said = f"{Survey._meta.label} record(s) are outside the reach of workflow {Survey.checklist_workflow_key}'s user"
    with caplog.at_level(logging.WARNING, logger="angee.workflows_checklists"):
        _ask_for_sweep(world)
        _sweep(world)
        assert _said(caplog) == [f"2 {said} and were not checked."]
        # Kept with the token each was found at: the full pass takes them again and says nothing new, and the
        # minute's drain leaves them.
        caplog.clear()
        _ask_for_sweep(world)
        _sweep(world)
        refreshed = _refreshed(monkeypatch)
        _sweep(world)
        assert (_said(caplog), refreshed) == ([], [])
        # One's token moves: the drain takes it again, and says so once.
        _revise(outside[0], title="Harbour survey, second edition")
        _sweep(world)
        assert (_said(caplog), refreshed) == ([f"1 {said} and were not checked."], [outside[0].pk])
    assert len(_runs(checked)) == 1 and all(_runs(survey) == [] for survey in outside)


def test_a_changed_record_that_left_its_users_reach_has_its_open_run_ended(world: Any) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    asked = _open_question(survey)

    _revoke(survey, "checker", world.workflow.user)
    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    asked.refresh_from_db()
    # No token is that user's to check any more: the question goes with the run, and nothing follows it.
    assert not asked.is_open and asked.verdict == []
    assert [run.status for run in _runs(survey)] == [RunStatus.CANCELED]


# A subject that extends another model's table: its runs name the parent row, its rules live on the child.


def test_a_question_about_a_record_that_extends_another_table_is_answered_and_applied(world: Any) -> None:
    permit = world.permit()
    _refresh(world, permit)
    _execute(world, permit)
    (run,) = _runs(permit)
    assert type(run.subject) is Filing and type(run.declared_subject()) is Permit
    assert _history(permit) == [{"holder": str(StepRunStatus.WAITING)}]

    # The answer is tested against the permit's own rule and applied through its own method.
    _answer(world, permit, "assign")
    permit.refresh_from_db()
    assert permit.holder == "Harbour Board"
    assert _history(permit) == [{"holder": ItemOutcome.ADVANCED}]

    _refresh(world, permit)
    _execute(world, permit)
    assert _results(permit, "holder")[-1] == ("passed", "Holder on file.")


def test_a_late_answer_about_a_record_that_extends_another_table_is_refused_when_given(world: Any) -> None:
    permit = world.permit()
    _refresh(world, permit)
    _execute(world, permit)
    decision = _open_question(permit)
    with system_context(reason="tests.workflows_checklists.permit_revise"):
        Permit.objects.filter(pk=permit.pk).update(holder="Port Authority")
    with pytest.raises(ValidationError, match="changed after this question was asked"):
        decide(decision, actor=world.admin, chosen=["assign"])
    decision.refresh_from_db()
    assert decision.is_open

    with system_context(reason="tests.workflows_checklists.permit_delete"):
        Permit.objects.filter(pk=permit.pk).delete()
    with pytest.raises(ValidationError, match="changed after this question was asked"):
        decide(decision, actor=world.admin, chosen=["assign"])


def _permit_reviewer(world: Any, *relations: str) -> tuple[Any, Any]:
    """A person the holder question is put to, who may write the permit, and their permit."""
    with system_context(reason="tests.workflows_checklists.permit_reviewer"):
        reviewer = get_user_model().objects.create_user(username="permit-reviewer")
    permit = world.permit(reviewer=reviewer)
    write_relationships([
        RelationshipTuple(to_object_ref(permit.filing_ptr), relation, to_subject_ref(reviewer))
        for relation in ("writer", *relations)
    ])
    return reviewer, permit


def test_an_answer_whose_method_refuses_its_giver_is_refused_when_given_and_stays_open(world: Any) -> None:
    reviewer, permit = _permit_reviewer(world)
    _refresh(world, permit)
    _execute(world, permit)
    decision = _open_question(permit)

    # The method's own guard is asked as the person answering, and its sentence is theirs to read.
    with pytest.raises(ValidationError, match="You may not name this permit's holder"):
        decide(decision, actor=reviewer, chosen=["assign"])
    decision.refresh_from_db()
    permit.refresh_from_db()
    assert decision.is_open and decision.answered_by_id is None and permit.holder == ""

    # Nothing was spent: the same question takes the answer of someone who holds the right.
    write_relationships([RelationshipTuple(to_object_ref(permit.filing_ptr), "assigner", to_subject_ref(reviewer))])
    _answer_as(world, permit, reviewer, "assign")
    permit.refresh_from_db()
    assert permit.holder == "Harbour Board"


def test_a_right_lost_between_an_answer_and_its_application_leaves_the_item_unchecked(world: Any) -> None:
    reviewer, permit = _permit_reviewer(world, "assigner")
    _refresh(world, permit)
    _execute(world, permit)
    decision = _open_question(permit)
    with world.committing(execute=True):
        decide(decision, actor=reviewer, chosen=["assign"])
    _revoke(permit.filing_ptr, "assigner", reviewer)
    _wake(world, permit, decision)

    # The answer was taken. Applying it as that person is refused by the guard before the method
    # runs: nothing was written, the item failed and the collecting step recorded it. The answer is
    # spent and the question is not asked again.
    decision.refresh_from_db()
    permit.refresh_from_db()
    (run,) = _runs(permit)
    assert not decision.is_open and decision.verdict == ["assign"]
    assert permit.holder == "" and (run.status, run.outcome) == (RunStatus.SUCCEEDED, "failed")
    assert _results(permit, "holder")[-1] == ("unresolved", UNCHECKED_DETAIL)
    for _ in range(2):
        _refresh(world, permit)
    assert len(_runs(permit)) == 1


# Review fixes: a NULL token is never due, a run subject keeps its state, a sweep progresses in batches.


def test_a_record_whose_token_is_null_is_never_pending(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep never acts on a record without a token, so in-flight never says it is due."""

    survey = world.survey(owner_name="Harbour Board")
    monkeypatch.setattr(Survey, "checklist_revision_expression", classmethod(
        lambda cls: models.Value(None, output_field=models.CharField()),
    ))
    assert not records_to_refresh(Survey._base_manager.filter(pk=survey.pk))
    # Never checked: its current token says it is not due.
    assert Survey.checklist_in_flight_page([survey]) == {}
    with system_context(reason="tests.workflows_checklists.null_token"):
        for key in Survey.checklist().keys:
            survey.checklist_record(key, "passed")
    # Checked under no token: its stored state is incomplete but its token says it is not due either.
    state = ChecklistState._base_manager.get(parent_object_id=survey.pk)
    assert (state.revision, state.complete) == (None, False)
    assert Survey.checklist_in_flight_page([survey]) == {}


def test_the_check_refuses_a_run_subject_that_keeps_no_checklist_state(
    db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Survey, "checklist_state_kept", False)
    assert [error.id for error in check_checklist_run_subjects() if error.obj is Survey] == [
        "workflows_checklists.E004",
    ]


def test_a_sweep_out_of_time_keeps_the_states_it_assessed_and_asks_for_another(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checklist_managers, "REBUILD_BATCH", 1)
    surveys = [world.survey(owner_name="Harbour Board", title=f"Survey {index}") for index in range(3)]
    for survey in surveys:
        _refresh(world, survey)
        _execute(world, survey)
    for survey in surveys:
        _revise(survey, title=f"{survey.title}, second edition")
    _ask_for_sweep(world)
    with world.committing(execute=True):
        assert sweep_records(Survey, until=monotonic() - 1)
    # One batch was assessed and committed before the budget stopped the sweep, which asked for another.
    moved = [survey for survey in surveys
             if ChecklistState._base_manager.get(parent_object_id=survey.pk).revision == _token(survey)]
    assert len(moved) == 1
    assert _sweep_due()


# A new version of the check logic: every record still checked is checked again, a few at a time, history kept.


def test_a_new_logic_version_checks_every_offered_record_again_and_keeps_the_earlier_results(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    surveys = [world.survey(owner_name="Harbour Board", title=f"Survey {index}") for index in range(2)]
    closed, permit = world.survey(owner_name="Harbour Board", title="Survey decided"), world.permit(holder="Quay")
    for record in (*surveys, closed, permit):
        _refresh(world, record)
        _execute(world, record)
    monkeypatch.setattr(
        Survey, "checklist_sweep_records", classmethod(lambda cls: cls._base_manager.exclude(basis_note="closed")),
    )
    _revise(closed, basis_note="closed")
    earlier = {survey.pk: _token(survey) for survey in surveys}

    # The survey's rules changed, so their addon raised its version: every survey's results read stale at once.
    monkeypatch.setattr(testing_models, "CHECK_LOGIC_VERSION", 2)
    assert all(_token(survey) != earlier[survey.pk] for survey in surveys)
    assert _assessed_status(world, surveys[0]) == "unresolved"

    _ask_for_sweep(world)
    _sweep(world)
    with world.committing(execute=True):
        Permit.refresh_checklists()
    with world.committing(execute=True):
        sweep(Permit._meta.label)
    for survey in surveys:
        _execute(world, survey)
        (_first, again) = _runs(survey)
        assert [item["key"] for item in again.input["items"]] == ["title", "owner"]
        # Each item was checked again at the new token; what it found before stays, at the token it was found at.
        assert _results(survey, "owner") == [("passed", "Owner on file.")] * 2
        revisions = ChecklistResult._base_manager.filter(parent_object_id=survey.pk, key="owner").order_by("pk")
        assert list(revisions.values_list("revision", flat=True)) == [earlier[survey.pk], _token(survey)]
        assert _listed_status(survey) == _assessed_status(world, survey) == "passed"
    # A record no longer checked keeps the results it was decided on, and another checklist type is untouched.
    assert (len(_runs(closed)), len(_runs(permit))) == (1, 1)
    assert _results(closed, "owner") == [("passed", "Owner on file.")]
    assert _results(permit, "holder") == [("passed", "Holder on file.")]


def test_a_sweep_starts_no_more_runs_while_its_models_checks_are_running(world: Any, settings: Any) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY = 2
    asking = world.survey()
    _refresh(world, asking)
    _execute(world, asking)
    assert _runs(asking)[0].status == RunStatus.WAITING
    surveys = [world.survey(owner_name="Harbour Board", title=f"Survey {index}") for index in range(3)]

    _ask_for_sweep(world)
    _sweep(world)
    # A run waiting on a person holds no place. The newest are started first, and the rest wait for the next sweep,
    # which this one does not ask for.
    assert [len(_runs(survey)) for survey in surveys] == [0, 1, 1]
    assert not _sweep_due() and len(_sweeps_asked(world)) == 1

    _ask_for_sweep(world)
    _sweep(world)
    assert [len(_runs(survey)) for survey in surveys] == [0, 1, 1]

    for survey in surveys[1:]:
        _execute(world, survey)
    _ask_for_sweep(world)
    _sweep(world)
    assert [len(_runs(survey)) for survey in surveys] == [1, 1, 1]
