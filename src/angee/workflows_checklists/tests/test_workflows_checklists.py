"""Checklist items run as workflow steps, on an invented survey.

Every run in this module acts as the check workflow's own service user, which
is no administrator: its reach on the survey is the ``checker`` relation the
test host's ``permissions.zed`` declares. The tests play the worker themselves:
``_refresh`` is one pass, ``_execute`` runs whatever is ready.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.checklists.models import ChecklistMixin
from angee.checklists.signals import checklist_completed
from angee.workflows.states import RunOrigin, RunStatus, StepRunStatus
from angee.workflows.testing.drivers import decide, deliver_decision_wakes, load_workflow, run_until
from angee.workflows_checklists import subjects
from angee.workflows_checklists.refresh import UNCHECKED_DETAIL
from angee.workflows_checklists.subjects import (
    REFRESH_TASK,
    ChecklistRunSubject,
    ItemOutcome,
    check_checklist_run_subjects,
)
from angee.workflows_checklists.tasks import refresh
from angee.workflows_checklists.testing.models import Survey

ChecklistResult = apps.get_model("checklists", "ChecklistResult")
Decision = apps.get_model("decisions", "Decision")
StepRun = apps.get_model("workflows", "StepRun")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

DEFINITION = {"nodes": {"evaluate": {"step": "checklist_item"}}}


class World:
    """The administrator who installs and answers, the workflow, and what the worker was sent."""

    def __init__(self, admin: Any, sent: list[Any], committing: Any) -> None:
        self.admin = admin
        self.sent = sent
        self.committing = committing
        self.workflow = load_workflow(
            DEFINITION, key=Survey.checklist_workflow_key, actor=admin, subject_model=Survey._meta.label,
        )

    def survey(self, **fields: Any) -> Any:
        """Create a survey its check workflow's principal can read and write."""
        with system_context(reason="tests.workflows_checklists.survey"):
            survey = Survey.objects.create(**{"title": "Harbour survey", **fields})
        write_relationships([RelationshipTuple(to_object_ref(survey), "checker", to_subject_ref(self.workflow))])
        return survey


@pytest.fixture
def world(execution: tuple[Any, list[Any]], django_capture_on_commit_callbacks: Any) -> World:
    return World(*execution, django_capture_on_commit_callbacks)


def _revise(survey: Any, **fields: Any) -> None:
    with system_context(reason="tests.workflows_checklists.revise"):
        Survey.objects.filter(pk=survey.pk).update(**fields)


def _refresh(world: World, survey: Any) -> None:
    """One pass, as the worker runs it from the task, with its after-commit work done."""
    with world.committing(execute=True):
        refresh(Survey._meta.label, survey.pk)


def _passes_asked(world: World, survey: Any) -> int:
    """How many passes for the survey were sent to the worker."""
    wanted = {"model_label": Survey._meta.label, "object_id": survey.pk}
    return sum(name == REFRESH_TASK and envelope["kwargs"] == wanted for name, envelope in world.sent)


def _runs(survey: Any, key: str | None = None) -> list[Any]:
    runs = WorkflowRun.system_queryset().for_subject(survey).order_by("pk")
    return [run for run in runs if key is None or run.input["key"] == key]


def _execute(world: World, survey: Any) -> None:
    """Run every ready step of the survey's open runs, with its after-commit work done."""
    with world.committing(execute=True):
        for run in _runs(survey):
            if not run.is_terminal:
                run_until(run)


def _outcomes(survey: Any, key: str) -> list[str]:
    """How each of the item's runs ended, oldest first; an open or failed run reads its status."""
    ended = []
    for run in _runs(survey, key):
        step = StepRun.system_queryset().get(run=run)
        ended.append(step.outcome if step.status == StepRunStatus.SUCCEEDED else str(run.status))
    return ended


def _results(survey: Any, key: str) -> list[tuple[str, str]]:
    rows = ChecklistResult._base_manager.filter(object_id=survey.pk, key=key).order_by("created_at", "pk")
    return [(row.status, row.detail) for row in rows]


def _token(survey: Any) -> str:
    return Survey._base_manager.filter(pk=survey.pk).annotate(
        token=Survey.checklist_revision_expression(),
    ).values_list("token", flat=True).get()


def _open_question(survey: Any) -> Any:
    with system_context(reason="tests.workflows_checklists.question"):
        return Decision.objects.open_for(survey).get()


def _answer(world: World, survey: Any, chosen: str) -> None:
    """Answer the open question and deliver its wake, as the worker would."""
    decision = _open_question(survey)
    with world.committing(execute=True):
        decide(decision, actor=world.admin, chosen=[chosen])
    _wake(world, survey, decision)


def _wake(world: World, survey: Any, decision: Any) -> None:
    """Deliver a closed question's wake and run the step it resumes."""
    with world.committing(execute=True):
        deliver_decision_wakes(world.sent, decision.pk)
    _execute(world, survey)


def test_a_pass_starts_each_item_as_the_workflow_principal_and_records_at_the_token(world: World) -> None:
    survey = world.survey()
    principal = world.workflow.user
    assert not principal.is_superuser and principal != world.admin

    _refresh(world, survey)
    runs = _runs(survey)
    assert [run.input for run in runs] == [
        {"key": "title", "revision": _token(survey)}, {"key": "owner", "revision": _token(survey)},
    ]
    assert {run.run_as for run in runs} == {principal}
    assert {run.origin for run in runs} == {RunOrigin.MANUAL}

    _execute(world, survey)
    assert _outcomes(survey, "title") == [ItemOutcome.DONE]
    assert _results(survey, "title") == [("passed", "Title present.")]
    assert _outcomes(survey, "owner") == [str(RunStatus.WAITING)]
    assert _results(survey, "owner") == [("unresolved", "Owner unknown.")]
    assert _open_question(survey).kind == "Confirm owner"
    assert {row.revision for row in ChecklistResult._base_manager.filter(object_id=survey.pk)} == {_token(survey)}

    _refresh(world, survey)
    assert len(_runs(survey)) == 2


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


def test_asking_for_a_pass_sends_one_task_after_commit(world: World) -> None:
    survey = world.survey()
    with world.committing(execute=True):
        survey.refresh_checklist()
        assert _passes_asked(world, survey) == 0
    assert _passes_asked(world, survey) == 1


def test_an_answer_that_moves_the_token_ends_advanced_and_the_next_pass_finishes(
    world: World, completions: list[str],
) -> None:
    survey = world.survey()
    first = _token(survey)
    _refresh(world, survey)
    _execute(world, survey)
    asked = _passes_asked(world, survey)
    # Complete with one open question: every item has a result at the first token.
    assert completions == [first]

    _answer(world, survey, "harbour")
    survey.refresh_from_db()
    assert survey.owner_name == "Harbour Board"
    assert _outcomes(survey, "owner") == [ItemOutcome.ADVANCED]
    assert _results(survey, "owner") == [("unresolved", "Owner unknown.")]
    assert _passes_asked(world, survey) == asked + 1
    assert completions == [first]

    _refresh(world, survey)
    _execute(world, survey)
    assert _token(survey) != first
    assert _outcomes(survey, "owner") == [ItemOutcome.ADVANCED, ItemOutcome.DONE]
    assert _outcomes(survey, "title") == [ItemOutcome.DONE, ItemOutcome.DONE]
    assert _results(survey, "owner")[-1] == ("passed", "Owner on file.")
    assert completions[0] == first and set(completions[1:]) == {_token(survey)}


def test_an_answer_that_changes_nothing_finishes_at_its_token_and_is_not_asked_again(world: World) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    _answer(world, survey, "unknown")
    assert _outcomes(survey, "owner") == [ItemOutcome.DONE]
    assert _results(survey, "owner") == [("unresolved", "Owner unknown.")] * 2
    with system_context(reason="tests.workflows_checklists.question"):
        assert not Decision.objects.open_for(survey).exists()

    _refresh(world, survey)
    _execute(world, survey)
    assert len(_runs(survey)) == 2


def test_a_done_run_asks_for_no_pass_and_an_unfinished_one_does(world: World) -> None:
    survey = world.survey(owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    assert _outcomes(survey, "title") == _outcomes(survey, "owner") == [ItemOutcome.DONE]
    assert _passes_asked(world, survey) == 0

    stale = world.survey()
    _refresh(world, stale)
    _revise(stale, title="Dock survey")
    _execute(world, stale)
    assert _outcomes(stale, "title") == _outcomes(stale, "owner") == [ItemOutcome.STALE]
    assert _results(stale, "title") == _results(stale, "owner") == []
    assert _passes_asked(world, stale) == 2


def test_a_resolution_that_writes_ends_advanced_without_asking(world: World) -> None:
    survey = world.survey(suggested_owner="Port Authority")
    _refresh(world, survey)
    _execute(world, survey)
    survey.refresh_from_db()
    assert survey.owner_name == "Port Authority"
    assert _outcomes(survey, "owner") == [ItemOutcome.ADVANCED]
    assert _results(survey, "owner") == []
    with system_context(reason="tests.workflows_checklists.question"):
        assert not Decision.objects.for_records(survey).exists()

    _refresh(world, survey)
    _execute(world, survey)
    assert _outcomes(survey, "owner") == [ItemOutcome.ADVANCED, ItemOutcome.DONE]
    assert _results(survey, "owner") == [("passed", "Owner on file.")]


def test_a_changed_record_withdraws_the_waiting_question_and_asks_once_more(world: World) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    asked = _open_question(survey)

    _revise(survey, title="Harbour survey, second edition")
    _refresh(world, survey)
    asked.refresh_from_db()
    assert not asked.is_open and asked.verdict == []
    assert _runs(survey, "owner")[0].status == RunStatus.CANCELED

    _execute(world, survey)
    assert _open_question(survey).pk != asked.pk
    assert _outcomes(survey, "owner") == [str(RunStatus.CANCELED), str(RunStatus.WAITING)]


def test_a_failed_item_is_recorded_once_and_started_again_only_by_a_new_token(world: World) -> None:
    survey = world.survey(broken=True, owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    assert _outcomes(survey, "title") == [str(RunStatus.FAILED)]
    assert _results(survey, "title") == []

    for _ in range(3):
        _refresh(world, survey)
        _execute(world, survey)
    assert _outcomes(survey, "title") == [str(RunStatus.FAILED)]
    assert _results(survey, "title") == [("unresolved", UNCHECKED_DETAIL)]

    _revise(survey, broken=False, title="Harbour survey, repaired")
    _refresh(world, survey)
    _execute(world, survey)
    assert _outcomes(survey, "title") == [str(RunStatus.FAILED), ItemOutcome.DONE]
    assert _results(survey, "title")[-1] == ("passed", "Title present.")


def test_a_resolution_that_never_converges_stops_at_the_cap(world: World, settings: Any) -> None:
    settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES = 3
    survey = world.survey(restless=True)
    for _ in range(8):
        _refresh(world, survey)
        _execute(world, survey)
    assert _outcomes(survey, "owner") == [ItemOutcome.ADVANCED] * 3
    assert _results(survey, "owner") == [("unresolved", UNCHECKED_DETAIL)]
    survey.refresh_from_db()
    assert survey.churn == 3

    _revise(survey, restless=False, owner_name="Harbour Board")
    _refresh(world, survey)
    _execute(world, survey)
    assert _outcomes(survey, "owner")[-1] == ItemOutcome.DONE


def test_a_record_back_at_earlier_content_runs_its_items_again(world: World, completions: list[str]) -> None:
    survey = world.survey(owner_name="Harbour Board")
    first = _token(survey)
    for title in ("Harbour survey", "Dock survey", "Harbour survey"):
        _revise(survey, title=title)
        _refresh(world, survey)
        _execute(world, survey)
    assert _token(survey) == first
    assert _outcomes(survey, "title") == [ItemOutcome.DONE] * 3
    tokens = [run.input["revision"] for run in _runs(survey, "title")]
    assert tokens[0] == tokens[2] == first != tokens[1]
    assert len({run.request_key for run in _runs(survey)}) == 6
    latest = ChecklistResult._base_manager.filter(object_id=survey.pk, key="title").order_by("-created_at", "-pk")[0]
    assert latest.revision == first


def test_an_item_recorded_another_way_at_the_token_is_left_alone(world: World) -> None:
    survey = world.survey(owner_name="Harbour Board")
    with system_context(reason="tests.workflows_checklists.other_path"):
        survey.checklist_record("title", "risk", "Recorded by another path.", revision=_token(survey))
    _refresh(world, survey)
    _execute(world, survey)
    assert _runs(survey, "title") == []
    assert _outcomes(survey, "owner") == [ItemOutcome.DONE]
    assert _results(survey, "title") == [("risk", "Recorded by another path.")]


def test_an_answer_is_refused_when_given_once_the_record_has_moved(world: World) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    _revise(survey, title="Harbour survey, second edition")
    with pytest.raises(ValidationError, match="changed after this question was asked"):
        decide(decision, actor=world.admin, chosen=["harbour"])
    decision.refresh_from_db()
    assert decision.is_open


def test_a_question_with_a_basis_outlives_another_change_until_its_basis_moves(world: World) -> None:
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
    assert _outcomes(survey, "owner") == [ItemOutcome.STALE]


def test_a_question_with_an_unchanged_basis_is_applied_after_another_change(world: World) -> None:
    survey = world.survey(basis_note="first reading")
    _refresh(world, survey)
    _execute(world, survey)
    _revise(survey, title="Harbour survey, second edition")
    _answer(world, survey, "harbour")
    survey.refresh_from_db()
    assert survey.owner_name == "Harbour Board"
    assert _outcomes(survey, "owner") == [ItemOutcome.ADVANCED]


def test_a_withdrawn_question_ends_its_run_stale(world: World) -> None:
    survey = world.survey()
    _refresh(world, survey)
    _execute(world, survey)
    decision = _open_question(survey)
    with world.committing(execute=True), system_context(reason="tests.workflows_checklists.withdraw"):
        decision.withdraw(actor=world.admin, reason="No longer needed.")
    _wake(world, survey, decision)
    assert _outcomes(survey, "owner") == [ItemOutcome.STALE]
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


def test_the_record_side_module_imports_only_the_engines_subject_contract() -> None:
    """A product's models import this module, so it must not pull the engine in."""
    tree = ast.parse(Path(subjects.__file__).read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    engine = {name for name in imported if name.split(".")[:2] == ["angee", "workflows"] and name != subjects.__name__}
    assert engine == {"angee.workflows.subjects"}
