"""Record activity assignment, immutable roots, and own-row listing."""

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, ValidationError
from rebac import (
    PermissionDenied,
    actor_context,
    backend,
    generic_target,
    system_context,
    to_object_ref,
    to_subject_ref,
)

from angee.base.testing.permissions import grant_test_relation
from angee.iam.testing import stable_user_factory as stable_user_factory

Activity = apps.get_model("projects", "Activity")
Project = apps.get_model("projects", "Project")
Task = apps.get_model("projects", "Task")
pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("activity_catalog")]


@pytest.mark.parametrize(
    "seat, action, allowed",
    [
        ("reader", "write", True),
        ("reader", "comment", True),
        ("writer", "comment", True),
        ("writer", "create", False),
    ],
    ids=["assignee-write", "assignee-comment", "home-writer-comment", "create-needs-comment"],
)
def test_chatter_activity_matches_native_policy(
    stable_user_factory: Any,
    seat: str,
    action: str,
    allowed: bool,
) -> None:
    owner, reader, writer = (stable_user_factory(name) for name in ("owner", "reader", "writer"))
    with system_context(reason="fixtures.load"):
        record = apps.get_model("chatterdemo", "ChatterDoc").objects.create(title="Record")
        for role, actor in (("manager", owner), ("reader", reader), ("writer", writer)):
            grant_test_relation(record, role, actor)
    with actor_context(owner):
        row = Activity.objects.schedule(record, title="Follow up", assignee=reader)
    actor = reader if seat == "reader" else writer
    native = backend().check_access(subject=to_subject_ref(actor), resource=to_object_ref(row), action=action)
    assert native.allowed is allowed
    assert row.with_actor(actor).has_access(action) is allowed
    assert Activity.objects.with_actor(actor).with_action(action).filter(pk=row.pk).exists() is allowed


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
    assert row.parent_object_id == record.pk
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
                Activity.objects.bulk_create(
                    [
                        Activity(
                            title="Forged", assignee=stranger, **generic_target(record).lookups(Activity, "parent")
                        ),
                    ]
                )
            elif path == "update":
                Activity._base_manager.filter(pk=row.pk).update(assignee=stranger)
            else:
                row.assignee = stranger
                if path == "save":
                    row.save(update_fields=["assignee"])
                else:
                    Activity.objects.bulk_update([row], ["assignee"])


def test_activity_parent_is_bound_and_task_has_no_record_subject(stable_user_factory: Any) -> None:
    owner = stable_user_factory("owner")
    with system_context(reason="tests.activity.parent"):
        first = Project.objects.create(title="First", owner=owner)
        second = Project.objects.create(title="Second", owner=owner)
        row = Activity.objects.schedule(first, title="Bound", assignee=owner)
        with pytest.raises(ValidationError, match="binding"):
            Activity._base_manager.filter(pk=row.pk).update(parent_object_id=second.pk)
    for field in ("subject", "subject_content_type", "subject_object_id", "activity_type"):
        with pytest.raises(FieldDoesNotExist):
            Task._meta.get_field(field)
