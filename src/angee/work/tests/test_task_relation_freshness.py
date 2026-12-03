"""Task writes use persisted stage and milestone facts on the composed host."""

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import system_context

Milestone = apps.get_model("projects", "Milestone")
Project = apps.get_model("projects", "Project")
Queue = apps.get_model("work", "Queue")
Stage = apps.get_model("work", "Stage")
Task = apps.get_model("projects", "Task")


@pytest.fixture
def queue(db):
    with system_context(reason="tests.task_relation_freshness.setup"):
        return Queue.objects.create(
            key="FRESH", name="Freshness", slug="freshness", provision_stages=False, triage_enabled=True,
        )


def test_unsaved_stage_category_edit_cannot_allow_system_stage_entry(queue) -> None:
    with system_context(reason="tests.task_relation_freshness.system_stage"):
        stage = Stage.objects.create(queue=queue, name="Triage", category="triage")
    task = Task(title="Must use triage verb", queue=queue, estimate=1)
    stage.category = "started"
    task.stage = stage

    with pytest.raises(ValidationError, match="Use capture to move a task into the system triage stage"):
        task.save()

    assert not Task._base_manager.exists()
    assert Stage._base_manager.get(pk=stage.pk).category == "triage"


def test_cached_stage_recategorization_projects_current_lifecycle(queue) -> None:
    with system_context(reason="tests.task_relation_freshness.lifecycle"):
        stage = Stage.objects.create(queue=queue, name="Active", category="started")
        task = Task.objects.create(
            title="In progress",
            queue=queue,
            stage=stage,
            estimate=1,
        )
        changed_stage = Stage._base_manager.get(pk=stage.pk)
        changed_stage.category = "completed"
        changed_stage.save(update_fields=("category",))
        assert task.stage.category == "started"

        task.title = "Now complete"
        task.save(update_fields=("title",))
        persisted = Task._base_manager.get(pk=task.pk)
        assert persisted.status == task.TaskStatus.OPEN
        assert persisted.done_at is None
        # Lifecycle belongs to a stage write; its projection must still ignore
        # the cached Stage object's old category.
        assert task.stage.category == "started"
        task.save(update_fields=("stage",))

    task.refresh_from_db()
    assert task.title == "Now complete"
    assert task.status == task.TaskStatus.DONE
    assert task.done_at is not None
    assert task.dropped_reason is None
    assert task.dropped_at is None


def test_cached_milestone_reassignment_rejects_old_project(db) -> None:
    with system_context(reason="tests.task_relation_freshness.milestone"):
        original_project = Project.objects.create(title="Original project")
        new_project = Project.objects.create(title="New project")
        milestone = Milestone.objects.create(project=original_project, name="Delivery")
        changed_milestone = Milestone._base_manager.get(pk=milestone.pk)
        changed_milestone.project = new_project
        changed_milestone.save(update_fields=("project",))
        task = Task(title="Old project", project=original_project, milestone=milestone)
        assert task.milestone.project_id == original_project.pk

        with pytest.raises(ValidationError, match="Milestone must belong to the task's project"):
            task.save()

    assert not Task._base_manager.exists()
