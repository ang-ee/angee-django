"""A need converts into one triage task, once; a refused conversion leaves it on its project."""

from typing import Any
from unittest.mock import Mock

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import PermissionDenied, WildcardSubject, actor_context, backend, system_context, to_subject_ref

from angee.iam.testing import create_user

Need = apps.get_model("intake", "Need")
Project = apps.get_model("projects", "Project")
Queue = apps.get_model("work", "Queue")
Task = apps.get_model("projects", "Task")


def _project_need(username: str, **queue: Any) -> tuple[Any, Any, Any]:
    """An owner's project carrying one captured need, and a queue to convert it into."""

    owner = create_user(username)
    with actor_context(owner):
        project = Project.objects.create(title="Website")
        need = Need.objects.capture(target=project, body=" The contact form\n bounces ")
    with system_context(reason="tests.intake.conversion"):
        return owner, need, Queue.objects.create(key="DESK", name="Desk", slug="desk", **queue)


def test_converting_a_need_files_one_triage_task_and_retargets_the_need(db: None) -> None:
    owner, need, queue = _project_need("need-converter")
    project = need.project
    with actor_context(owner):
        task = need.convert_to_task(queue)
        assert need.convert_to_task(queue) == task
    assert (need.task, need.project) == (task, None)
    assert (task.queue, task.stage.category, task.project, task.owner_id) == (queue, "triage", project, None)
    assert (task.title, task.note, task.created_by) == ("The contact form bounces", need.body, owner)
    assert list(Task._base_manager.all()) == [task]


def test_conversion_refuses_a_queue_without_triage_and_an_unsaved_need(db: None) -> None:
    owner, need, queue = _project_need("need-refused", provision_stages=False)
    project = need.project
    with actor_context(owner):
        with pytest.raises(ValidationError, match="triage"):
            need.convert_to_task(queue)
        with pytest.raises(ValidationError, match="saved need"):
            Need(project=project).convert_to_task(queue)
    need.refresh_from_db()
    assert (need.project, need.task) == (project, None)
    assert not Task._base_manager.exists()


def test_capture_refuses_a_caller_who_may_not_write_the_target_before_validating(
    db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller without the project's write gets the need save's refusal; the need's validators never run."""

    owner, outsider = create_user("capture-owner"), create_user("capture-outsider")
    with actor_context(owner):
        project = Project.objects.create(title="Website")
    spy = Mock(side_effect=ValidationError("Not a body.", code="invalid"))
    monkeypatch.setattr(Need._meta.get_field("body"), "validators", [spy])

    with actor_context(outsider), pytest.raises(PermissionDenied):
        Need.objects.capture(target=project, body="Refused request")

    spy.assert_not_called()
    assert not Need._base_manager.exists()


def test_access_question_assigns_named_sharers_without_expanding_a_wildcard(db, monkeypatch):
    owner, outsider = create_user("need-named-sharer"), create_user("need-unnamed-reader")
    with actor_context(owner):
        project = Project.objects.create(title="Synthetic access request")
    monkeypatch.setattr(backend(), "lookup_subjects", lambda **_kwargs: (
        WildcardSubject("auth/user", frozenset({to_subject_ref(outsider)})), to_subject_ref(owner),
    ))
    with actor_context(owner):
        need = Need.objects.capture(target=project, body="Please review access.")
    with system_context(reason="test.intake.named_sharers"):
        assert list(need.access_decision.assignees.all()) == [owner]
