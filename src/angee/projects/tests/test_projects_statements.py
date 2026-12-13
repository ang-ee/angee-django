"""Systems of record state projects, milestones and tasks with survivorship."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import ProtectedError
from django.utils import timezone
from rebac import (
    PermissionDenied,
    actor_context,
    system_context,
)

from angee.base.fields.ordering import FractionalRankField
from angee.graphql.deletion import DeletePreview
from angee.integrate.states import StreamKind
from angee.integrate.testing.records import current_stream, make_integration
from angee.messaging.backends import ManualChannelBackend
from angee.projects.events import project_status_changed
from angee.projects.mappings import ProjectFieldMapping, ProjectMappingConfig, TaskFieldMapping, TaskMappingConfig
from angee.provenance.context import changeset
from angee.provenance.schema import RecordHistory
from angee.provenance.statements import SourceKind

Channel = apps.get_model("messaging", "Channel")
Message = apps.get_model("messaging", "Message")
Milestone = apps.get_model("projects", "Milestone")
Organization = apps.get_model("parties", "Organization")
Participant = apps.get_model("projects", "Participant")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
Project = apps.get_model("projects", "Project")
Queue = apps.get_model("work", "Queue")
RecordLink = apps.get_model("integrate", "RecordLink")
Stage = apps.get_model("work", "Stage")
SyncStream = apps.get_model("integrate", "SyncStream")
Task = apps.get_model("projects", "Task")

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def system_of_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """A channel on the manual protocol asserts as a system of record, as a connector's channel does."""

    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.SYSTEM_OF_RECORD)


class Source:
    """One system-of-record integration stating rows through one record stream, as a connector does."""

    def __init__(self, slug: str, *, authoritative: bool = False) -> None:
        with system_context(reason="tests.projects.statements.source"):
            channel = make_integration(f"{slug}-source", model=Channel)
            # Rows admit the channel's Integration row, the principal a connector asserts as.
            self.integration = channel.integration_ptr
            self.stream = current_stream(
                channel, "records", kind=StreamKind.RECORD_REPLICA, authoritative=authoritative
            )

    def link(self, row: models.Model) -> Any:
        with system_context(reason="tests.projects.statements.link"):
            return RecordLink.objects.observe(self.stream, f"{row._meta.model_name}:{row.pk}", target=row)

    def state(self, row: Any, aspect: str, **values: Any) -> Any:
        """Assert one aspect through the row's link, as a connector's ``assert_source`` does."""

        link = self.link(row)
        with system_context(reason="tests.projects.statements.state"):
            statement = row.statements_for(aspect).set(
                aspect=aspect, values=values, asserted_by=self.integration, link=link
            )
        row.refresh_from_db()
        return statement


def _person(username: str) -> Any:
    return get_user_model().objects.create_user(username=username, email=f"{username}@example.test", audience="member")


def _project(owner: Any, **values: Any) -> Any:
    with system_context(reason="tests.projects.statements.project"):
        return Project.objects.create(title="Local project", owner=owner, **values)


def _task(owner: Any, **values: Any) -> Any:
    with system_context(reason="tests.projects.statements.task"):
        return Task.objects.create(**{"title": "Local task", "owner": owner, **values})


def _stance(row: Any, aspect: str, kind: SourceKind) -> Any:
    """The row's current stance on ``aspect`` from the one source of ``kind``, read unscoped."""

    return row.statements.model._base_manager.current().get(subject=row, aspect=aspect, source_kind=kind)


@pytest.fixture
def status_changes() -> Iterator[list[tuple[str, str]]]:
    changes: list[tuple[str, str]] = []

    def record(*, previous_status: str, status: str, **kwargs: Any) -> None:
        changes.append((str(previous_status), str(status)))

    project_status_changed.connect(record, weak=False, dispatch_uid="tests.projects.statements")
    yield changes
    project_status_changed.disconnect(dispatch_uid="tests.projects.statements")


def test_a_system_of_record_states_every_project_aspect(status_changes: list[tuple[str, str]]) -> None:
    """Each aspect applies; the lifecycle changes, stamps and announces through the status owner."""

    owner, lead = _person("stated-project-owner"), _person("stated-project-lead")
    project = _project(owner)
    source = Source("stated-projects")

    source.state(project, "identity", title="Imported project", body="From the ledger")
    source.state(
        project,
        "schedule",
        start_date=date(2026, 1, 1),
        start_date_resolution=Project.ProjectDateResolution.MONTH,
        target_date=date(2026, 6, 30),
        target_date_resolution=Project.ProjectDateResolution.QUARTER,
    )
    source.state(project, "assignment", lead=lead)
    source.state(project, "lifecycle", status=Project.ProjectStatus.PAUSED)

    assert (project.title, project.body, project.lead_id) == ("Imported project", "From the ledger", lead.pk)
    assert (project.start_date, project.start_date_resolution) == (date(2026, 1, 1), "month")
    assert (project.target_date, project.target_date_resolution) == (date(2026, 6, 30), "quarter")
    assert project.status == Project.ProjectStatus.PAUSED and project.status_changed_at is not None
    assert status_changes == [("open", "paused")]
    stance = _stance(project, "lifecycle", SourceKind.SYSTEM_OF_RECORD)
    assert (stance.stated_status, stance.status, stance.applied) == ("paused", "asserted", True)

    closed_at = timezone.now() - timedelta(days=30)
    source.state(project, "lifecycle", status=Project.ProjectStatus.DONE, status_changed_at=closed_at)
    assert (project.status, project.status_changed_at) == (Project.ProjectStatus.DONE, closed_at)
    assert status_changes == [("open", "paused"), ("paused", "done")]
    assert project.with_actor(owner).provenance("status").get().stated_status == "done"


def test_a_system_of_record_states_every_milestone_aspect() -> None:
    """A stated receipt stamps through ``mark_reached`` at the stated time and is never withdrawn."""

    owner = _person("stated-milestone-owner")
    project = _project(owner)
    with system_context(reason="tests.projects.statements.milestone"):
        milestone = Milestone.objects.create(project=project, name="Local phase")
    source = Source("stated-milestones")

    source.state(milestone, "identity", name="Delivery", description="Second instalment")
    source.state(milestone, "schedule", start_date=date(2026, 2, 1), target_date=date(2026, 3, 1))
    reached_at = timezone.now() - timedelta(days=3)
    source.state(milestone, "lifecycle", reached_at=reached_at)

    assert (milestone.name, milestone.description) == ("Delivery", "Second instalment")
    assert (milestone.start_date, milestone.target_date) == (date(2026, 2, 1), date(2026, 3, 1))
    assert (milestone.reached_at, milestone.reached_by_id) == (reached_at, None)

    # A stamped receipt is historical: a stance that it is unreached never competes, so it is never applied.
    source.state(milestone, "lifecycle", reached_at=None)
    assert milestone.reached_at == reached_at
    assert not _stance(milestone, "lifecycle", SourceKind.SYSTEM_OF_RECORD).applied
    assert not milestone.with_actor(owner).provenance("reached_at").exists()


def test_a_system_of_record_states_every_task_aspect() -> None:
    """A queue-less task takes each aspect; its lifecycle runs the base verbs with the stated stamps."""

    owner, assignee = _person("stated-task-owner"), _person("stated-task-assignee")
    project = _project(owner)
    with system_context(reason="tests.projects.statements.structure"):
        milestone = Milestone.objects.create(project=project, name="Build")
    parent = _task(owner, project=project, title="Parent")
    task = _task(owner, project=project)
    assert task.queue_id is None
    source = Source("stated-tasks")

    source.state(task, "identity", title="Imported task", note="Body")
    source.state(task, "schedule", due_date=date(2026, 4, 1))
    source.state(task, "priority", priority=Task.TaskPriority.HIGH)
    source.state(task, "assignment", assignee=assignee)
    source.state(task, "structure", project=project, milestone=milestone, parent=parent)
    assert (task.title, task.note, task.due_date, task.priority) == ("Imported task", "Body", date(2026, 4, 1), "high")
    assert (task.assignee_id, task.project_id, task.milestone_id, task.parent_id) == (
        assignee.pk, project.pk, milestone.pk, parent.pk,
    )

    done_at = timezone.now() - timedelta(days=2)
    source.state(task, "lifecycle", status=Task.TaskStatus.DONE, done_at=done_at)
    assert (task.status, task.done_at, task.dropped_at) == (Task.TaskStatus.DONE, done_at, None)

    source.state(task, "lifecycle", status=Task.TaskStatus.DROPPED, dropped_reason=Task.TaskDroppedReason.DECLINED)
    assert (task.status, task.dropped_reason, task.done_at) == (Task.TaskStatus.DROPPED, "declined", None)
    assert task.dropped_at is not None

    source.state(task, "lifecycle", status=Task.TaskStatus.OPEN)
    assert (task.status, task.done_at, task.dropped_at, task.dropped_reason) == (Task.TaskStatus.OPEN, None, None, None)


def test_a_stated_lifecycle_moves_a_queued_task_to_the_stage_that_projects_it() -> None:
    """Work projects status from the stage, so a stated lifecycle enters the matching stage; they never disagree."""

    owner = _person("stated-queue-owner")
    with system_context(reason="tests.projects.statements.queue"):
        queue = Queue.objects.create(name="Imports", key="IMP", owner=owner)
    task = _task(owner, queue=queue)
    source = Source("stated-queue")
    projected = {
        "open": {"triage", "backlog", "unstarted", "started"},
        "done": {"completed"},
        "dropped": {"canceled", "duplicate"},
    }

    def lifecycle() -> tuple[str, str, str | None]:
        task.refresh_from_db()
        assert task.stage is not None and task.stage.category in projected[task.status]
        return task.status, task.stage.category, task.dropped_reason

    assert lifecycle() == ("open", "unstarted", None)
    done_at = timezone.now() - timedelta(hours=5)
    source.state(task, "lifecycle", status=Task.TaskStatus.DONE, done_at=done_at)
    assert lifecycle() == ("done", "completed", None) and task.done_at == done_at
    source.state(task, "lifecycle", status=Task.TaskStatus.DROPPED, dropped_reason=Task.TaskDroppedReason.DECLINED)
    assert lifecycle() == ("dropped", "canceled", "declined")
    source.state(task, "lifecycle", status=Task.TaskStatus.DROPPED, dropped_reason=Task.TaskDroppedReason.DUPLICATE)
    assert lifecycle() == ("dropped", "duplicate", "duplicate")
    source.state(task, "lifecycle", status=Task.TaskStatus.OPEN)
    assert lifecycle() == ("open", "unstarted", None) and task.stage_id == queue.default_stage_id


def test_a_source_states_and_reads_only_the_rows_it_links() -> None:
    """Trusted evidence admits only its persisted target and grants no ordinary row access."""

    owner = _person("lent-owner")
    project = _project(owner)
    task, other = _task(owner, project=project), _task(owner, title="Other")
    with system_context(reason="tests.projects.statements.lent"):
        milestone = Milestone.objects.create(project=project, name="Phase")
    source = Source("lent")
    source.state(project, "identity", title="Remote project", body="")
    for row, aspect, values, link in (
        (task, "identity", {"title": "Foreign", "note": ""}, source.link(project)),
        (milestone, "identity", {"name": "Foreign", "description": ""}, source.link(project)),
        (task, "identity", {"title": "Foreign", "note": ""}, source.link(other)),
    ):
        with system_context(reason="tests.projects.statements.lent"), pytest.raises(PermissionDenied):
            row.statements_for(aspect).set(aspect=aspect, values=values, asserted_by=source.integration, link=link)
    task.refresh_from_db()
    assert task.title == "Local task" and not task.carries_statements() and not milestone.carries_statements()
    for model, row in ((Project, project), (Task, task), (Milestone, milestone)):
        assert not model.objects.with_actor(source.integration).filter(pk=row.pk).exists()


@pytest.mark.parametrize("mismatch", ("source", "unsaved-target", "untrusted-context"))
def test_source_assertions_require_matching_persisted_evidence_and_audited_context(mismatch: str) -> None:
    owner = _person("evidence-owner")
    project, other = _project(owner), _project(owner, body="Other")
    source, foreign = Source("evidence"), Source("foreign-evidence")
    link = source.link(project)
    asserted_by = source.integration
    if mismatch == "source":
        asserted_by = foreign.integration
    elif mismatch == "unsaved-target":
        link = source.link(other)
        link.target = project
    boundary = (
        actor_context(source.integration) if mismatch == "untrusted-context"
        else system_context(reason="tests.projects.statements.evidence")
    )
    with boundary, pytest.raises(PermissionDenied):
        project.statements_for("identity").set(
            aspect="identity", values={"title": "Forged", "body": ""}, asserted_by=asserted_by, link=link,
        )
    assert not project.carries_statements()


def test_a_person_edit_on_a_local_row_stays_an_ordinary_deletable_save() -> None:
    """Until a source states a row, a person's edit records no stance and the row deletes natively."""

    owner = _person("local-editor")
    project = _project(owner)
    task = _task(owner, project=project)
    with actor_context(owner):
        milestone = Milestone.objects.create(project=project, name="Phase", target_date=date(2026, 5, 1))
        for model, row, field in ((Project, project, "title"), (Task, task, "title"), (Milestone, milestone, "name")):
            edited = model.objects.get(pk=row.pk)
            setattr(edited, field, "Edited")
            edited.save()
    assert Task._base_manager.get(pk=task.pk).title == "Edited"
    assert not any(row.carries_statements() for row in (project, task, milestone))
    with system_context(reason="tests.projects.statements.delete"):
        Milestone.objects.get(pk=milestone.pk).delete()
        Task.objects.get(pk=task.pk).delete()
        Project.objects.get(pk=project.pk).delete()
    assert not Project._base_manager.filter(pk=project.pk).exists()


def test_a_persons_edit_on_a_stated_row_is_a_stance_ranked_by_stream_authority() -> None:
    """A person outranks a plain stream; an authoritative stream outranks the person; a confirm stays on top."""

    owner = _person("stated-editor")
    task = _task(owner)
    source = Source("stated-reference")
    source.state(task, "identity", title="Remote", note="")

    with actor_context(owner):
        edited = Task.objects.get(pk=task.pk)
        edited.title = "Mine"
        edited.save()
    task.refresh_from_db()
    assert task.title == "Mine" and _stance(task, "identity", SourceKind.PERSON).applied

    source.state(task, "identity", title="Remote, renamed", note="")
    assert task.title == "Mine"

    SyncStream.objects.set_authoritative(source.stream, True)
    task.refresh_from_db()
    assert task.title == "Remote, renamed"
    with actor_context(owner):
        edited = Task.objects.get(pk=task.pk)
        edited.title = "Mine again"
        edited.save()
    task.refresh_from_db()
    assert task.title == "Remote, renamed"
    assert _stance(task, "identity", SourceKind.PERSON).title == "Mine again"

    task.with_actor(owner).confirm_statement(aspect="identity", values={"title": "Decided", "note": ""})
    task.refresh_from_db()
    assert task.title == "Decided"


def test_a_persons_lifecycle_verb_on_a_stated_task_yields_to_an_authoritative_stream() -> None:
    """A person's verb is a lifecycle stance; the authoritative source's stance applies through the stage owner."""

    owner = _person("stated-closer")
    with system_context(reason="tests.projects.statements.queue"):
        queue = Queue.objects.create(name="Replica", key="RPL", owner=owner)
    task = _task(owner, queue=queue)
    source = Source("stated-authority", authoritative=True)
    source.state(task, "lifecycle", status=Task.TaskStatus.OPEN)

    with actor_context(owner):
        Task.objects.get(pk=task.pk).complete()
    task.refresh_from_db()
    assert (task.status, task.stage.category) == ("open", "unstarted")
    assert _stance(task, "lifecycle", SourceKind.PERSON).stated_status == "done"

    SyncStream.objects.set_authoritative(source.stream, False)
    task.refresh_from_db()
    assert (task.status, task.stage.category) == ("done", "completed")

    # Confirming the source's stance takes its stated status, held beside the stance's own.
    confirmed = _stance(task, "lifecycle", SourceKind.SYSTEM_OF_RECORD).with_actor(owner).confirm()
    task.refresh_from_db()
    assert (confirmed.stated_status, confirmed.is_confirmed) == ("open", True)
    assert (task.status, task.stage.category) == ("open", "unstarted")


def test_a_tombstone_withdraws_the_sources_statements_and_the_persons_stance_applies() -> None:
    """Withdrawal keeps operational values a source alone stated and lets the surviving stance apply."""

    owner = _person("tombstone-owner")
    project = _project(owner)
    task = _task(owner, project=project)
    source = Source("tombstone", authoritative=True)
    source.state(project, "identity", title="Remote project", body="")
    source.state(task, "identity", title="Remote task", note="")
    with actor_context(owner):
        edited = Task.objects.get(pk=task.pk)
        edited.title = "Local task title"
        edited.save()
    task.refresh_from_db()
    assert task.title == "Remote task"

    with system_context(reason="tests.projects.statements.tombstone"):
        for row in (project, task):
            link = RecordLink.objects.tombstone(source.link(row))
            assert link.withdraw_statements() == 1
    project.refresh_from_db()
    task.refresh_from_db()
    assert project.title == "Remote project"
    assert _stance(project, "identity", SourceKind.SYSTEM_OF_RECORD).status == "withdrawn"
    assert task.title == "Local task title"
    assert _stance(task, "identity", SourceKind.PERSON).applied


@pytest.mark.django_db(transaction=True)
def test_record_history_projects_a_stated_status_under_its_field_name() -> None:
    """The stance keeps its own ``status``; history reads the stated one from its ``stated_status`` column."""

    owner = _person("history-reader")
    source = Source("history")
    with changeset(fresh=True, change_reason="Import task"):
        task = _task(owner)
        source.state(task, "lifecycle", status=Task.TaskStatus.DONE)
    lifecycle = next(
        statement
        for entry in RecordHistory(task, actor=owner).page(25, 0).entries
        for statement in entry.statements
        if statement.aspect == "lifecycle"
    )
    assert (lifecycle.values["status"], str(lifecycle.status)) == ("done", "asserted")



def test_a_persons_pause_on_an_authoritative_project_announces_only_the_surviving_change(
    status_changes: list[tuple[str, str]],
) -> None:
    """The pause is a person's stance; survivorship re-applies the source's and only that change is announced."""

    owner = _person("pausing-owner")
    project = _project(owner)
    source = Source("pausing", authoritative=True)
    source.state(project, "lifecycle", status=Project.ProjectStatus.OPEN)

    with actor_context(owner):
        Project.objects.get(pk=project.pk).pause()
    project.refresh_from_db()
    assert project.status == Project.ProjectStatus.OPEN
    assert status_changes == [("paused", "open")]
    assert _stance(project, "lifecycle", SourceKind.PERSON).stated_status == "paused"

    # A plain stream ranks below the person, whose pause then stands.
    SyncStream.objects.set_authoritative(source.stream, False)
    project.refresh_from_db()
    assert project.status == Project.ProjectStatus.PAUSED
    assert status_changes == [("paused", "open"), ("open", "paused")]


@pytest.mark.usefixtures("activity_catalog")
@pytest.mark.parametrize("queued", [True, False])
def test_task_completion_does_not_post_record_activity_messages(queued: bool) -> None:
    """Statement-backed tasks keep their lifecycle without emitting activity completion messages."""

    owner = _person("record-closer")
    project = _project(owner)
    with actor_context(owner) if queued else system_context(reason="tests.projects.statements.schedule"):
        task = Task.objects.create(project=project, title="Call the client", assignee=owner, owner=owner)
    assert (task.queue_id is not None) == queued
    source = Source("record-closer", authoritative=True)
    source.state(task, "lifecycle", status=Task.TaskStatus.OPEN)
    posts = Message._base_manager.filter(subtype__key="activity_done")

    with actor_context(owner):
        Task.objects.get(pk=task.pk).complete()
    task.refresh_from_db()
    assert task.status == Task.TaskStatus.OPEN and not posts.exists()

    SyncStream.objects.set_authoritative(source.stream, False)
    task.refresh_from_db()
    assert task.status == Task.TaskStatus.DONE and not posts.exists()


@pytest.mark.usefixtures("activity_catalog")
def test_a_stated_row_and_every_row_its_statements_name_are_retained() -> None:
    """Deletion retains a stated row and every record its source statements name."""

    owner = _person("retained-owner")
    project = _project(owner)
    task = _task(owner, project=project)
    source = Source("retained")
    source.state(task, "structure", project=project, milestone=None, parent=None)
    stated = Task._base_manager.get(pk=task.pk)
    assert stated.delete_blocker() == "This task carries source statements and is retained."
    with actor_context(owner):
        preview = DeletePreview.from_instance(stated, owner)
    assert preview.has_blockers and preview.refusals == ["This task carries source statements and is retained."]
    with system_context(reason="tests.projects.statements.delete"):
        with pytest.raises(ProtectedError):
            Task._base_manager.get(pk=task.pk).delete()
        # The project carries no statement of its own; the task's structure stance names it.
        assert Project._base_manager.get(pk=project.pk).delete_blocker() is None
        with pytest.raises(ProtectedError):
            Project._base_manager.get(pk=project.pk).delete()



def test_a_plain_streams_first_assertion_overwrites_an_earlier_local_edit() -> None:
    """Known debt (backend guidelines): an unstated row holds no person stance, so a plain stream's first value wins."""

    owner = _person("first-plain-owner")
    task = _task(owner)
    with actor_context(owner):
        edited = Task.objects.get(pk=task.pk)
        edited.title = "Mine"
        edited.save()
    Source("first-plain").state(task, "identity", title="Remote", note="")
    assert task.title == "Remote"
    assert not task.statements.model._base_manager.filter(subject=task, source_kind=SourceKind.PERSON).exists()


def test_a_lifecycle_its_owner_refuses_is_not_recorded() -> None:
    """A queue without a completed stage cannot hold a done task: the verb refuses and the statement rolls back."""

    owner = _person("refused-owner")
    with system_context(reason="tests.projects.statements.bare_queue"):
        queue = Queue.objects.create(name="Bare", key="BAR", owner=owner, provision_stages=False)
        todo = Stage.objects.create(queue=queue, name="Todo", category="unstarted", position=0)
    task = _task(owner, queue=queue, stage=todo)
    with pytest.raises(ValidationError, match="no completed stage"):
        Source("refused").state(task, "lifecycle", status=Task.TaskStatus.DONE)
    task.refresh_from_db()
    assert task.status == Task.TaskStatus.OPEN and not task.carries_statements()


def test_a_dismissed_lifecycle_reopens_the_task_and_stays_on_top() -> None:
    owner = _person("dismissing-owner")
    task = _task(owner)
    source = Source("dismissed", authoritative=True)
    source.state(task, "lifecycle", status=Task.TaskStatus.DONE)

    task.with_actor(owner).dismiss_statement(aspect="lifecycle")
    task.refresh_from_db()
    assert (task.status, task.done_at) == (Task.TaskStatus.OPEN, None)
    assert _stance(task, "lifecycle", SourceKind.PERSON).is_dismissed

    source.state(task, "lifecycle", status=Task.TaskStatus.DONE, done_at=timezone.now())
    assert task.status == Task.TaskStatus.OPEN




def test_pull_mapping_resolves_optional_relations_and_preserves_local_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    owner = _person("mapping-owner")
    project_mapper = ProjectFieldMapping()
    project_config = ProjectMappingConfig(status_map={"planning": "open"})
    task_mapper = TaskFieldMapping()
    task_config = TaskMappingConfig.model_validate({
        "status_map": {
            "closed": {"done_if_completed": True},
        },
        "priority_map": {"important": "high"},
        "date_only_zone": "America/Halifax",
        "project_source": {"key": "projects", "partition": "sample-projects"},
        "parent_source": {"key": "tasks", "partition": "sample-tasks"},
    })
    with system_context(reason="tests.projects.mappings"):
        channel = make_integration("mapping-source", model=Channel)
        projects = current_stream(channel, "projects", partition="sample-projects", kind=StreamKind.RECORD_REPLICA)
        tasks = current_stream(channel, "tasks", partition="sample-tasks", kind=StreamKind.RECORD_REPLICA)
        project_link = RecordLink.objects.observe(projects, "project")
        task_link = RecordLink.objects.observe(tasks, "child")
        project_values = project_mapper.project(
            {
                "title": "Imported project",
                "status": {"id": "planning"},
                "dates": {"start": "2026-02-03", "end": "2026-03-06"},
                "source_url": "https://example.test/project",
            },
            integration=channel, external_key="project", config=project_config,
        )
        project = project_mapper.apply_record(
            project_values.values, link=project_link, owner=owner, config=project_config
        )
        row = {
            "title": "Imported task",
            "status": {"id": "closed"},
            "priority": {"id": "important"},
            "completed": {"start": "2026-02-10"},
            "project": ["project", "another-project"],
            "parent": ["parent"],
            "assignee": ["external-account"],
        }
        initial = task_mapper.project(row, integration=channel, external_key="child", config=task_config)
        assert initial.values["review"] == [
            {"field": "project", "reason": "multiple", "source_keys": ["another-project", "project"]},
            {"field": "parent", "reason": "missing", "source_keys": ["parent"]},
        ]
        task = task_mapper.apply_record(initial.values, link=task_link, owner=owner, config=task_config)
        task.refresh_from_db()
        project.refresh_from_db()
        assert project.target_date == date(2026, 3, 6)
        source_url = project.links.get()
        assert source_url.url == "https://example.test/project"
        source_url.title = "My source"
        source_url.metadata = {"local": True}
        source_url.save(update_fields=("title", "metadata", "updated_at"))
        project_mapper.apply_record(project_values.values, link=project_link, owner=owner, config=project_config)
        source_url.refresh_from_db()
        assert (source_url.title, source_url.metadata) == ("My source", {"local": True})
        assert task.status == Task.TaskStatus.DONE
        assert task.done_at.isoformat() == "2026-02-10T04:00:00+00:00"
        timed = task_mapper.project(
            {**row, "completed": {"start": "2026-02-10T08:30:00.123456+01:00"}},
            integration=channel, external_key="child", config=task_config,
        )
        assert timed.values["aspects"]["lifecycle"]["done_at"] == "2026-02-10T08:30:00.123456+01:00"
        assert task.assignee_id is None
        assert initial.values["people"]["assignee"] == ["external-account"]
        assert task.parent_id is None
        assert task.project_id is None

        parent_link = RecordLink.objects.observe(tasks, "parent")
        parent_values = task_mapper.project(
            {"title": "Imported parent"}, integration=channel, external_key="parent", config=task_config
        )
        parent = task_mapper.apply_record(parent_values.values, link=parent_link, owner=owner, config=task_config)
        resolved = task_mapper.project(
            {**row, "project": ["project"]}, integration=channel, external_key="child", config=task_config
        )
        assert resolved.dependency_digest != initial.dependency_digest
        assert not resolved.values["review"]
        assert task_mapper.apply_record(resolved.values, link=task_link, owner=owner, config=task_config).pk == task.pk
        task.refresh_from_db()
        assert (task.project_id, task.parent_id) == (project.pk, parent.pk)
        assert task.priority == Task.TaskPriority.HIGH

    with actor_context(owner):
        task.with_actor(owner).confirm_statement(aspect="identity", values={"title": "Local title", "note": ""})
    with system_context(reason="tests.projects.mappings.withdraw"):
        task_mapper.withdraw_record(task_link)
        task.refresh_from_db()
        assert task.title == "Local title"
        assert task_link.target.pk == task.pk


def test_pull_mapping_names_the_parties_a_task_involves_and_withdraws_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    owner = _person("party-mapping-owner")
    mapper = TaskFieldMapping()
    config = TaskMappingConfig.model_validate({"party_source": {"key": "parties", "partition": "suppliers"}})
    with system_context(reason="tests.projects.mapping_parties"):
        channel = make_integration("party-mapping-source", model=Channel)
        parties = current_stream(channel, "parties", partition="suppliers", kind=StreamKind.RECORD_REPLICA)
        tasks = current_stream(channel, "tasks", kind=StreamKind.RECORD_REPLICA)
        plumber, roofer, closed = (
            Organization.objects.create(display_name=name, owner=owner) for name in ("Plumber", "Roofer", "Closed")
        )
        for key, party in (("plumber", plumber), ("roofer", roofer), ("closed", closed)):
            RecordLink.objects.observe(parties, key, target=party)
        closed.trash(reason="Closed down")
        link = RecordLink.objects.observe(tasks, "task")
        row = {"title": "Fix the leak", "parties": ["roofer", "plumber", "electrician", "closed"]}

        initial = mapper.project(row, integration=channel, external_key="task", config=config)
        assert initial.values["members"] == {"participant": [{"party": plumber.pk}, {"party": roofer.pk}]}
        assert initial.values["review"] == [
            {"field": "parties", "reason": "missing", "source_keys": ["closed", "electrician"]},
        ]
        task = mapper.apply_record(initial.values, link=link, owner=owner, config=config)
        participants = Participant.objects.filter(task=task)
        assert set(participants.values_list("party_id", "project_id")) == {(plumber.pk, None), (roofer.pk, None)}

        electrician = Organization.objects.create(display_name="Electrician", owner=owner)
        RecordLink.objects.observe(parties, "electrician", target=electrician)
        changed = mapper.project(
            {**row, "parties": ["electrician", "plumber"]}, integration=channel, external_key="task", config=config,
        )
        assert changed.dependency_digest != initial.dependency_digest
        assert mapper.apply_record(changed.values, link=link, owner=owner, config=config).pk == task.pk
        assert set(participants.values_list("party_id", flat=True)) == {plumber.pk, electrician.pk}
        stances = Task.statements.model._base_manager.current().filter(subject=task, aspect="participant")
        assert stances.get(party=roofer).status == "withdrawn"

    with actor_context(owner):
        task.with_actor(owner).dismiss_statement(aspect="participant", party=plumber)
    with system_context(reason="tests.projects.mapping_parties.withdraw"):
        mapper.apply_record(changed.values, link=link, owner=owner, config=config)
        assert set(participants.values_list("party_id", flat=True)) == {electrician.pk}
        mapper.withdraw_record(link)
        assert not participants.exists()
        imported = stances.filter(source_kind=SourceKind.IMPORT)
        assert set(imported.values_list("status", flat=True)) == {"withdrawn"}


def test_merging_two_parties_a_task_names_leaves_one_participation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    owner = _person("party-merge-owner")
    mapper = TaskFieldMapping()
    config = TaskMappingConfig.model_validate({"party_source": {"key": "parties", "partition": "suppliers"}})
    with system_context(reason="tests.projects.mapping_party_merge"):
        channel = make_integration("party-merge-source", model=Channel)
        parties = current_stream(channel, "parties", partition="suppliers", kind=StreamKind.RECORD_REPLICA)
        tasks = current_stream(channel, "tasks", kind=StreamKind.RECORD_REPLICA)
        kept, duplicate = (Organization.objects.create(display_name="Supplier", owner=owner) for _ in range(2))
        for key, party in (("kept", kept), ("duplicate", duplicate)):
            RecordLink.objects.observe(parties, key, target=party)
        link = RecordLink.objects.observe(tasks, "task")
        projected = mapper.project(
            {"title": "Repair", "parties": ["kept", "duplicate"]}, integration=channel, external_key="task",
            config=config,
        )
        task = mapper.apply_record(projected.values, link=link, owner=owner, config=config)
    with actor_context(owner):
        Party.objects.get(pk=kept.pk).merge(records=[duplicate.public_id])
    with system_context(reason="tests.projects.mapping_party_merge.withdraw"):
        participants = Participant.objects.filter(task=task)
        assert list(participants.values_list("party_id", flat=True)) == [kept.pk]
        mapper.withdraw_record(link)
        assert not participants.exists()


def test_multiple_replica_tasks_append_in_their_destination_project_and_sibling_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    owner = _person("rank-import-owner")
    mapper = TaskFieldMapping()
    config = TaskMappingConfig()
    step = FractionalRankField.STEP
    with system_context(reason="tests.projects.replica_task_ranks"), transaction.atomic():
        source = make_integration("rank-import-source", model=Channel)
        stream = current_stream(source, "tasks", kind=StreamKind.RECORD_REPLICA)
        project = _project(owner)
        unassigned = _task(owner)
        parent = _task(owner, project=project)
        sibling = _task(owner, project=project, parent=parent)
        values = {
            "aspects": {
                "identity": {"title": "Imported task", "note": ""},
                "structure": {"project": project.pk, "parent": parent.pk, "milestone": None},
            },
            "tags": [],
            "url": None,
        }
        mapper.prepare_records(stream, ((None, values), (None, values)))
        rows = []
        for key in ("first", "second"):
            link = RecordLink.objects.observe(stream, key)
            rows.append((link, mapper.apply_record(values, link=link, owner=owner, config=config)))
        for link, row in rows:
            mapper.apply_record(values, link=link, owner=owner, config=config)
            row.refresh_from_db()

        assert [(row.sort_order, row.sub_sort_order) for _, row in rows] == [(3 * step, 2 * step), (4 * step, 3 * step)]
        assert all((row.project_id, row.parent_id) == (project.pk, parent.pk) for _, row in rows)
        sibling.refresh_from_db()
        assert (sibling.sort_order, sibling.sub_sort_order) == (2 * step, step)

        link, returning = rows[0]
        unassigned_values = {
            **values,
            "aspects": {
                **values["aspects"],
                "structure": {"project": None, "parent": None, "milestone": None},
            },
        }
        for _ in range(2):
            mapper.apply_record(unassigned_values, link=link, owner=owner, config=config)
            returning.refresh_from_db()
            assert (returning.project_id, returning.parent_id) == (None, None)
            assert (returning.sort_order, returning.sub_sort_order) == (unassigned.sort_order + step, step)


def test_withdrawing_structure_appends_to_the_current_fallback_groups() -> None:
    owner = _person("fallback-rank-owner")
    fallback = Source("rank-fallback")
    primary = Source("rank-primary", authoritative=True)
    with system_context(reason="tests.projects.replica_task_fallback"), transaction.atomic():
        first, second = _project(owner), _project(owner)
        first_parent, second_parent = _task(owner, project=first), _task(owner, project=second)
        child = _task(owner)
        fallback.state(child, "structure", project=first, parent=first_parent, milestone=None)
        first_ranks = child.sort_order, child.sub_sort_order
        primary.state(child, "structure", project=second, parent=second_parent, milestone=None)
        assert child.project_id == second.pk
        occupant = _task(owner, project=first, parent=first_parent)
        assert (occupant.sort_order, occupant.sub_sort_order) == first_ranks

        TaskFieldMapping().withdraw_record(primary.link(child))
        child.refresh_from_db()
        step = FractionalRankField.STEP
        assert (child.project_id, child.parent_id) == (first.pk, first_parent.pk)
        assert (child.sort_order, child.sub_sort_order) == (occupant.sort_order + step, occupant.sub_sort_order + step)


def test_replica_retains_invalid_optional_url_evidence_and_attaches_its_valid_backlink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    backlink = "https://notion.example/task"
    monkeypatch.setattr(ManualChannelBackend, "source_url", lambda _backend, _link: backlink)

    owner = _person("url-import-owner")
    mapper = TaskFieldMapping()
    config = TaskMappingConfig()
    original_url = "file:///tmp/example.txt"
    with system_context(reason="tests.projects.replica_optional_url"), transaction.atomic():
        source = make_integration("url-import-source", model=Channel)
        stream = current_stream(source, "tasks", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "task", source_payload={"url": original_url})
        projected = mapper.project(
            {"title": "Imported task", "source_url": original_url},
            integration=source, external_key="task", config=config,
        )
        assert projected.values["url"] is None
        assert projected.values["review"] == [
            {"field": "source_url", "reason": "invalid_url", "codes": ["invalid"]},
        ]
        task = mapper.apply_record(projected.values, link=link, owner=owner, config=config)
        assert task.links.get().url == backlink
        link.refresh_from_db()
        assert link.source_payload["url"] == original_url
        assert link.target.pk == task.pk
