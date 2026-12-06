"""Record activity assignment, immutable roots, and own-row listing."""

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, ValidationError
from rebac import PermissionDenied, actor_context, generic_target, system_context

from angee.iam.testing import stable_user_factory as stable_user_factory

Activity = apps.get_model("projects", "Activity")
Project = apps.get_model("projects", "Project")
Task = apps.get_model("projects", "Task")
pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("activity_catalog")]


def test_activity_assignment_requires_record_read_and_never_lends_it(stable_user_factory: Any) -> None:
    owner, peer, stranger = (stable_user_factory(name) for name in ("owner", "peer", "stranger"))
    with system_context(reason="tests.activity.record"):
        record = Project.objects.create(title="Record", owner=owner)
    with system_context(reason="fixtures.load"):
        record.system_grant_record_access("viewer", peer)
    with actor_context(owner):
        row = Activity.objects.schedule(record, title="Follow up", assignee=peer)
        with pytest.raises(ValidationError, match="read the record"):
            Activity.objects.schedule(record, title="Hidden", assignee=stranger)
    assert row.root_object_id == record.pk
    assert list(Activity.objects.assigned_to(peer)) == [row]
    assert list(Activity.objects.assigned_to(stranger)) == []
    with actor_context(peer):
        assert list(Activity.objects.for_record(record)) == [row]
    with actor_context(stranger), pytest.raises(PermissionDenied):
        Activity.objects.schedule(record, title="No comment access", assignee=owner)
    with system_context(reason="fixtures.load"):
        record.system_revoke_record_access("viewer", peer)
    assert list(Activity.objects.assigned_to(peer)) == []


@pytest.mark.parametrize("path", ["save", "update", "bulk_update", "bulk_create"])
def test_assignee_read_precondition_covers_collection_writers(stable_user_factory: Any, path: str) -> None:
    owner, stranger = stable_user_factory("owner"), stable_user_factory("stranger")
    with system_context(reason="tests.activity.assignment"):
        record = Project.objects.create(title="Record", owner=owner)
        row = Activity.objects.schedule(record, title="Work", assignee=owner)
        with pytest.raises(ValidationError, match="read the record"):
            if path == "bulk_create":
                Activity.objects.bulk_create([
                    Activity(title="Forged", assignee=stranger, **generic_target(record).lookups(Activity, "root")),
                ])
            elif path == "update":
                Activity._base_manager.filter(pk=row.pk).update(assignee=stranger)
            else:
                row.assignee = stranger
                if path == "save":
                    row.save(update_fields=["assignee"])
                else:
                    Activity.objects.bulk_update([row], ["assignee"])


def test_activity_root_is_bound_and_task_has_no_record_subject(stable_user_factory: Any) -> None:
    owner = stable_user_factory("owner")
    with system_context(reason="tests.activity.root"):
        first = Project.objects.create(title="First", owner=owner)
        second = Project.objects.create(title="Second", owner=owner)
        row = Activity.objects.schedule(first, title="Bound", assignee=owner)
        with pytest.raises(ValidationError, match="binding"):
            Activity._base_manager.filter(pk=row.pk).update(root_object_id=second.pk)
    for field in ("subject", "subject_content_type", "subject_object_id", "activity_type"):
        with pytest.raises(FieldDoesNotExist):
            Task._meta.get_field(field)
