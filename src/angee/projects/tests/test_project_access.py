"""Regression coverage for projects-owned container access inheritance."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
import strawberry_django
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from graphql import GraphQLEnumType, GraphQLObjectType, get_named_type
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    actor_context,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.testing import assert_decisions

from angee.base.testing.permissions import grant_test_relation as grant
from angee.base.testing.permissions import seat_cells
from angee.graphql.capabilities import permissions_field
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.node import AngeeNode
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_platform_admin, create_user

ActivityType = apps.get_model("projects", "ActivityType")
Backend = apps.get_model("storage", "Backend")
Channel = apps.get_model("messaging", "Channel")
Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Folder = apps.get_model("storage", "Folder")
Group = apps.get_model("spaces", "Group")
Integration = apps.get_model("integrate", "Integration")
Link = apps.get_model("projects", "Link")
Membership = apps.get_model("spaces", "Membership")
Message = apps.get_model("messaging", "Message")
Milestone = apps.get_model("projects", "Milestone")
Page = apps.get_model("knowledge", "Page")
Participant = apps.get_model("projects", "Participant")
Person = apps.get_model("parties", "Person")
Project = apps.get_model("projects", "Project")
ProjectBinding = apps.get_model("projects", "ProjectBinding")
RecordBinding = apps.get_model("knowledge", "RecordBinding")
Tag = apps.get_model("tags", "Tag")
TagAssignment = apps.get_model("tags", "TagAssignment")
Task = apps.get_model("projects", "Task")
TaskRelation = apps.get_model("projects", "TaskRelation")
Thread = apps.get_model("messaging", "Thread")
ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
Vault = apps.get_model("knowledge", "Vault")
Vendor = apps.get_model("integrate", "Vendor")


@strawberry_django.type(Task)
class TaskPermissionsType(AngeeNode):
    """Exercise the shared field on the real project/work permission graph."""

    permissions = permissions_field(("write", "share", "delete"))


_TASK_PERMISSIONS_RESOURCE = hasura_model_resource(
    TaskPermissionsType,
    model=Task,
    name="permission_tasks",
    filterable=["id"],
    sortable=["id"],
    aggregatable=["id"],
    insert=False,
    update=False,
    delete=False,
)


def test_project_ladders_keep_native_owners_and_navigation_independent(db: Any) -> None:
    """Closed ladders, independent containers, and trash listing have positive and negative witnesses."""

    del db
    seats = {name: create_user(f"projects-policy-{name}") for name in (
        "owner", "editor", "reader", "team-member", "team-moderator", "task-owner", "assignee",
        "task-reader", "vault-owner", "outsider",
    )}
    seats.update(admin=create_platform_admin("projects-policy-admin"), anonymous=AnonymousUser())
    owner = seats["owner"]
    with system_context(reason="fixtures.load"):
        team = Group.objects.create(name="Project team", slug="projects-policy-team")
        for seat, role in (("team-member", "member"), ("team-moderator", "moderator")):
            Membership.objects.create(
                group=team, party=Person.objects.for_user(seats[seat]), role=role, status="confirmed",
            )
        backend_row = Backend.objects.create(slug="projects-policy", label="Policy", backend_class="local")
        drive = Drive.objects.create(backend=backend_row, slug="projects-policy", name="Bound", owner=owner)
        home = Folder.objects.create(drive=drive, name="Home", owner=owner)
        bound_folder = Folder.objects.create(drive=drive, name="Bound folder", owner=owner)
        project = Project.objects.create(title="Policy project", owner=owner, team=team, folder=home)
        milestone = Milestone.objects.create(project=project, name="Phase", sort_order=1024)
        task = Task.objects.create(project=project, title="Inherited", owner=seats["task-owner"],
                                   assignee=seats["assignee"])
        private = Task.objects.create(project=project, title="Restricted", owner=seats["task-owner"],
                                      visibility="restricted")
        trashed = Task.objects.create(project=project, title="Trashed", owner=seats["task-owner"])
        trashed.trash(reason="Withdrawn")
        vault = Vault.objects.create(name="Bound vault", owner=seats["vault-owner"])
        promoted_from = Task.objects.create(title="Promoted", owner=seats["task-owner"])
        Project.objects.create(title="Promoted project", owner=owner, converted_from=promoted_from)
        activity = ActivityType.objects.create(key="projects-policy-call", name="Call")
        relation = TaskRelation.objects.create(task=task, related_task=private, kind="relates")
        participant = Participant.objects.create(project=project, party=Person.objects.for_user(seats["outsider"]))
        task_participant = Participant.objects.create(task=private, party=participant.party)
        task_link = Link.objects.create(parent=task, url="https://example.test/spec")
        project_link = Link.objects.create(parent=project, url="https://example.test/home")
        vendor = Vendor.objects.create(slug="projects-policy", display_name="Policy channel")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        bound_thread = Thread.objects.create()
        record_file = File.objects.create(
            drive=drive,
            filename="record.txt",
            content_hash="a" * 64,
            parent=private,
            owner=None,
        )
        assert record_file.occurrence(private).pk == record_file.pk
        project_chatter = Thread.objects.ensure_chatter(project)
        private_chatter = Thread.objects.ensure_chatter(private)
        for target in (drive, bound_folder, channel, bound_thread, vault):
            ProjectBinding.objects.bind(project=project, target=target)
        page = Page.objects.create(vault=Vault.objects.create(name="Notes", owner=owner), title="Spec")
        record_binding = RecordBinding.objects.upsert(page=page, target=task)
        tag = TagAssignment.objects.create(
            tag=Tag.objects.create(name="Policy"), content_type=ContentType.objects.get_for_model(Task),
            object_id=task.pk,
        )
    grant(project, "editor", seats["editor"])
    grant(project, "viewer", seats["reader"])
    grant(private, "viewer", seats["task-reader"])
    integration = Integration._base_manager.get(pk=channel.pk)

    project_readers = "owner editor reader team-member team-moderator admin"
    task_writers = "owner editor team-moderator task-owner assignee admin"
    managers = "owner task-owner admin"
    cells = seat_cells(
        seats.__getitem__,
        (project, "create", "outsider", "anonymous"),
        (project, "read", project_readers, "outsider anonymous"),
        (project, "write", "owner editor team-moderator admin", "reader team-member"),
        *((project, action, "owner admin", "editor team-moderator reader")
          for action in ("manage", "share", "delete", "write__owner", "write__owns_items", "write__team")),
        (milestone, "read", "reader", "outsider"),
        *((milestone, action, "editor", "reader") for action in ("create", "write", "delete")),
        (task, "create", "editor", "outsider anonymous"),
        (task, "read", f"{project_readers} task-owner assignee", "outsider anonymous"),
        (private, "read", "task-reader task-owner admin", "reader"),
        (task, "write", task_writers, "reader team-member"),
        *((task, action, managers, "editor assignee reader")
          for action in ("manage", "share", "delete", "write__owner", "write__assignee")),
        (task, "comment", "assignee editor", "reader"),
        (trashed, "read", project_readers, "outsider"),
        (trashed, "delete", managers, "reader"),
        (activity, "read", "outsider", "anonymous"),
        *((activity, action, "admin", "owner") for action in ("create", "write", "delete")),
        (relation, "read", "task-owner reader", "outsider"),
        *((relation, action, "assignee", "reader") for action in ("create", "write", "delete")),
        (participant, "read", "reader", "outsider"),
        *((participant, action, "editor", "reader") for action in ("create", "write", "delete")),
        (task_participant, "read", "task-reader task-owner", "reader"),
        *((task_participant, action, "task-owner", "task-reader") for action in ("create", "write", "delete")),
        (task_link, "read", "reader", "outsider"),
        (task_link, "write", "assignee", "reader"),
        (project_link, "read", "reader", "outsider"),
        *((project_link, action, "editor", "reader") for action in ("create", "write", "delete")),
        # D18: navigation never lends project membership to another container.
        *((row, action, "owner", "editor reader outsider")
          for row in (drive, bound_folder, home, integration)
          for action in ("read", "write", "share")),
        (vault, "read", "vault-owner", "owner editor reader outsider"),
        (record_file, "read", "task-reader task-owner", "reader"),
        (record_file, "write", "task-owner", "task-reader"),
        (record_file, "share", "task-owner", "task-reader"),
        (bound_thread, "read", "admin", "reader editor outsider"),
        (project_chatter, "read", "reader", "outsider"),
        (private_chatter, "read", "task-reader", "reader"),
        (record_binding, "read", "owner", "reader outsider"),
        (tag, "read", "reader", "outsider"),
        (tag, "write", "assignee", "reader"),
    )
    assert_decisions(
        checks=cells,
        accessible=(
            (seats["reader"], "read", Task, (task, trashed)),
            (seats["task-reader"], "read", Task, (private,)),
            (seats["reader"], "read", Project, (project,)),
        ),
    )
    assert list(Task.objects.with_actor(seats["reader"]).values_list("pk", flat=True)) == [task.pk]


def test_task_permissions_are_typed_actor_scoped_and_batched(db: Any) -> None:
    """Three permission answers remain one list projection at 1, 10 and 50 rows."""

    schema = GraphQLSchemas(
        [
            SchemaAddon({"public": {"query": (_TASK_PERMISSIONS_RESOURCE.query,)}}),
        ]
    ).build("public")
    graphql_type = schema._schema.get_type("TaskPermissionsType")
    assert isinstance(graphql_type, GraphQLObjectType)
    enum = get_named_type(graphql_type.fields["permissions"].type)
    assert isinstance(enum, GraphQLEnumType)
    assert set(enum.values) == {"write", "share", "delete"}
    owner = create_user("permission-owner")
    assignee = create_user("permission-assignee")
    reader = create_user("permission-reader")
    with system_context(reason="tests.projects.permissions.seed"):
        project = Project.objects.create(title="Permission project", owner=owner)
        # A hierarchy row derives its path on save, so the batch inserts one by one.
        for _ in range(50):
            Task.objects.create(project=project, owner=owner, assignee=assignee)
        write_relationships([RelationshipTuple(to_object_ref(project), "viewer", to_subject_ref(reader))])
    document = """
        query Permissions($limit: Int!) {
          permission_tasks(order_by: [{id: asc}], limit: $limit) { id permissions }
        }
    """
    for actor, expected in (
        (owner, ["delete", "share", "write"]),
        (assignee, ["write"]),
        (reader, []),
    ):
        result_data(execute_schema(schema, document, {"limit": 1}, user=actor))
        counts = []
        for limit in (1, 10, 50):
            with (
                patch(
                    "angee.graphql.capabilities.permission_annotations",
                    side_effect=AssertionError("Per-row permission fallback"),
                ),
                CaptureQueriesContext(connection) as queries,
            ):
                rows = result_data(execute_schema(schema, document, {"limit": limit}, user=actor))[
                    "permission_tasks"
                ]
            assert len(rows) == limit
            assert all(row["permissions"] == expected for row in rows)
            counts.append(len(queries))
        assert counts[0] == counts[1] == counts[2], counts


def test_project_binding_preserves_navigation_without_granting_container_access(db: Any) -> None:
    """Binding and unbinding do not change the independently shared container ladder."""

    del db
    owner, editor = create_user("project-owner"), create_user("project-editor")
    with actor_context(owner):
        project = Project.objects.create(title="Navigation")
        project.grant_record_access("editor", editor)
    with system_context(reason="fixtures.load"):
        vendor = Vendor.objects.create(slug="project-channel", display_name="Project Channel")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        thread = Thread.objects.create(channel=channel)
        message = Message.objects.create(thread=thread)
    with actor_context(owner):
        binding = ProjectBinding.objects.bind(project=project, target=channel)
        assert ProjectBinding.objects.bind(project=project, target=channel).pk == binding.pk
    with actor_context(editor):
        assert ProjectBinding.objects.readable().filter(pk=binding.pk).exists()
    for row in (channel, thread, message):
        assert not row.with_actor(editor).has_access("read")
        assert not row.with_actor(editor).has_access("write")
    with actor_context(owner):
        Integration.objects.with_actor(owner).get(pk=channel.pk).grant_record_access("editor", editor)
    for row in (channel, thread, message):
        assert row.with_actor(editor).has_access("read")
    with actor_context(owner):
        ProjectBinding.objects.unbind(project=project, target=channel)
        with pytest.raises(RuntimeError, match="rollback"):
            with transaction.atomic():
                ProjectBinding.objects.bind(project=project, target=channel)
                raise RuntimeError("rollback")
    assert not ProjectBinding._base_manager.filter(pk=binding.pk).exists()
    for row in (channel, thread, message):
        assert row.with_actor(editor).has_access("read")


def test_binding_edits_and_deletes_require_authority(db: Any) -> None:
    """Binding persistence cannot move or revoke access around either side's policy owner."""

    del db
    user_model = apps.get_model("iam", "User")
    owner = user_model.objects.create_user(username="binding-owner", audience="member")
    outsider = user_model.objects.create_user(username="binding-outsider", audience="member")
    with actor_context(owner):
        project = Project.objects.create(title="Protected")
    with system_context(reason="tests.project_access.targets"):
        storage_backend = Backend.objects.create(
            slug="binding-targets",
            label="Binding targets",
            backend_class="local",
        )
        drive = Drive.objects.create(
            backend=storage_backend,
            slug="binding-targets",
            name="Binding targets",
        )
        first = Folder.objects.create(drive=drive, name="First", owner=owner)
        second = Folder.objects.create(drive=drive, name="Second", owner=owner)
    with actor_context(owner):
        binding = ProjectBinding.objects.bind(project=project, target=first)
    with actor_context(outsider):
        with pytest.raises(PermissionDenied):
            ProjectBinding.objects.unbind(project=project, target=first)
        with pytest.raises(PermissionDenied):
            ProjectBinding.objects.filter(pk=binding.pk).delete()
    with system_context(reason="test project binding scoped deletion"):
        stored = ProjectBinding.objects.get(pk=binding.pk)
        assert stored.project_id == project.pk
        assert stored.target == first
    with actor_context(outsider), pytest.raises(PermissionDenied):
        binding.with_actor(outsider).delete()
    with actor_context(outsider), pytest.raises(PermissionDenied):
        binding.target = second
        binding.with_actor(outsider).save()


def test_projects_app_ready_does_not_require_composed_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """Native deletion dispatch enumerates installed models without named lookups."""

    def refuse_model_lookup(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Project startup must not look up composed models.")

    monkeypatch.setattr(apps, "get_model", refuse_model_lookup)
    apps.get_app_config("projects").ready()
