"""Activity lifecycle verbs remain visible through the live union and assignment predicate."""

from __future__ import annotations

import pytest
from django.apps import apps
from rebac import actor_context

from angee.base.signals import mute_changes
from angee.iam.testing import create_platform_admin, create_user
from angee.knowledge.testing import vault_for
from angee.projects.timeline import ActivityKind
from angee.timeline.testing import read_timeline, timeline_entries

ActivityType = apps.get_model('projects', 'ActivityType')
Activity = apps.get_model('projects', 'Activity')

pytestmark = [
    pytest.mark.django_db, pytest.mark.usefixtures("activity_catalog"),
]


@pytest.fixture(autouse=True)
def kinds(settings):
    settings.ANGEE_TIMELINE_KINDS = ["angee.projects.timeline.timeline_kinds"]


@pytest.fixture
def activity_actors():
    writer = create_platform_admin("activity-timeline-writer")
    assignee = create_user("activity-timeline-assignee")
    record = vault_for(writer)
    record.with_actor(writer).grant_record_access("viewer", assignee)
    return record, assignee, writer


def test_activity_assignment_and_lifecycle_drive_needs_me_and_delete_removes_the_line(activity_actors) -> None:
    record, author, writer = activity_actors
    with actor_context(writer):
        activity = Activity.objects.schedule(record.with_actor(writer), title="Call the supplier", assignee=author)
    event, = timeline_entries(record, author)
    assert event.title == activity.title
    data = read_timeline(record, author, needsMe=True)
    assert data["timeline_attention"] == data["timeline"]["needs_me"] == 1
    assert data["timeline"]["entries"][0]["needs_me"]
    assert read_timeline(record, writer, needsMe=True)["timeline"]["entries"] == []
    with actor_context(writer):
        activity.with_actor(writer).complete()
    assert read_timeline(record, author)["timeline_attention"] == 0
    event, = timeline_entries(record, author)
    assert "Done" in event.detail
    with actor_context(writer):
        cancelled = Activity.objects.schedule(record.with_actor(writer), title="No longer needed", assignee=author)
    assert read_timeline(record, author)["timeline_attention"] == 1
    with actor_context(writer):
        cancelled.with_actor(writer).drop()
    assert read_timeline(record, author)["timeline_attention"] == 0
    with actor_context(writer):
        activity.with_actor(writer).delete()
        cancelled.with_actor(writer).delete()
    assert timeline_entries(record, writer) == []


def test_muted_deletion_needs_no_repair(activity_actors) -> None:
    record, _, writer = activity_actors
    with actor_context(writer):
        activity = Activity.objects.schedule(record.with_actor(writer), title="Muted deletion")
        with mute_changes():
            activity.with_actor(writer).delete()
    assert timeline_entries(record, writer) == []


def test_attention_uses_the_same_eligible_kinds_as_the_page(activity_actors, monkeypatch) -> None:
    record, _, writer = activity_actors
    with actor_context(writer):
        Activity.objects.schedule(record.with_actor(writer), title="Waiting", assignee=writer)
    assert read_timeline(record, writer)["timeline_attention"] == 1
    monkeypatch.setattr(ActivityKind, "eligible", lambda self, model: False)
    data = read_timeline(record, writer)
    assert data["timeline"]["entries"] == data["timeline"]["kinds"] == []
    assert data["timeline"]["needs_me"] == data["timeline_attention"] == 0


def test_record_without_activity_capability_has_an_empty_activity_timeline(activity_actors) -> None:
    record = ActivityType.system_queryset().get(key="todo")
    assert not Activity.declares_target(type(record))
    data = read_timeline(record, activity_actors[2])
    assert data["timeline"]["entries"] == data["timeline"]["kinds"] == []
    assert data["timeline"]["needs_me"] == data["timeline_attention"] == 0
