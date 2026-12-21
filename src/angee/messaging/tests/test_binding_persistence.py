"""Access bindings and collector writes through real composed addon models."""

from importlib import import_module

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from rebac import PermissionDenied, actor_context, system_context

from angee.base.testing.permissions import grant_test_relation
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.knowledge.testing import vault_for
from angee.provenance.context import changeset
from angee.storage.models import UploadState
from angee.storage.testing import drive as storage_drive  # noqa: F401 - shared fixture

Folder = apps.get_model("storage", "Folder")
File = apps.get_model("storage", "File")
Drive = apps.get_model("storage", "Drive")
Page = apps.get_model("knowledge", "Page")
Message = apps.get_model("messaging", "Message")
Thread = apps.get_model("messaging", "Thread")

pytestmark = pytest.mark.django_db
WRITES = ("save", "save_base", "base_manager_update", "bulk_update")


@pytest.fixture
def drive(storage_drive):  # noqa: F811 -- imported shared fixture
    """A workspace member can create the private roots these binding tests use."""

    with system_context(reason="fixtures.load"):
        storage_drive.alice.audience = "member"
        storage_drive.alice.save(update_fields=("audience",))
    return storage_drive


def write(row, field, value, path):
    setattr(row, field, value)
    if path == "save":
        row.save(update_fields=[field])
    elif path == "save_base":
        row.save_base(update_fields=[field])
    elif path == "bulk_update":
        type(row)._base_manager.bulk_update([row], [field])
    elif path == "owner_update":
        type(row).objects.filter(pk=row.pk).owner_update(**{field: value})
    else:
        type(row)._base_manager.filter(pk=row.pk).update(**{field: value})


@pytest.mark.parametrize("path", WRITES)
def test_folder_cannot_move_its_inherited_files_into_another_private_drive(drive, path):
    bob = get_user_model().objects.create_user(audience="member", username="binding-bob")
    with system_context(reason="fixtures.load"):
        private = Drive._base_manager.create(
            backend=drive.backend, slug="private", name="Private", prefix="private", created_by=bob,
        )
        folder = Folder._base_manager.create(drive=drive, name="Moved")
        file = File._base_manager.create(
            drive=drive, folder=folder, filename="Inherited", content_hash="inherited",
            storage_path="inherited", upload_state=UploadState.READY,
        )
    with actor_context(bob):
        assert not Folder.objects.filter(pk=folder.pk).exists()
        assert not File.objects.filter(pk=file.pk).exists()
    with actor_context(drive.alice):
        assert not Drive.objects.filter(pk=private.pk).exists()
        row = Folder.objects.get(pk=folder.pk)
        with pytest.raises((ValidationError, PermissionDenied)):
            write(row, "drive_id", private.pk, path)
    folder.refresh_from_db()
    file.refresh_from_db()
    assert folder.drive_id == file.drive_id == drive.pk
    with actor_context(bob):
        assert not Folder.objects.filter(pk=folder.pk).exists()
        assert not File.objects.filter(pk=file.pk).exists()


@pytest.mark.parametrize("path", (*WRITES, "owner_update"))
def test_folder_refuses_independent_lineage_on_every_writer(drive, path):
    with actor_context(drive.alice):
        first = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="First")
        second = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Second")
        before = second.path
        with pytest.raises(ValidationError):
            write(second, "path", first.path + second.path.lstrip("/"), path)
    second.refresh_from_db()
    assert second.path == before and second.parent_id is None


@pytest.mark.parametrize("path", WRITES)
@pytest.mark.parametrize("kind,field", [
    ("file", "drive_id"), ("file", "folder_id"), ("file", "owner_id"),
    ("folder", "parent_id"), ("folder", "owner_id"),
    ("page", "vault_id"), ("page", "parent_id"),
    ("message", "thread_id"), ("message", "channel_id"),
])
def test_access_relations_are_bindings_even_for_a_system_writer(drive, path, kind, field):
    with system_context(reason="fixtures.load"):
        folder = Folder._base_manager.create(drive=drive, name="Destination")
        if kind == "file":
            row = File._base_manager.create(
                drive=drive, filename="File", content_hash="file", storage_path="file",
            )
            value = folder.pk
            if field == "drive_id":
                value = None
            elif field == "owner_id":
                value = drive.alice.pk
        elif kind == "folder":
            row = Folder._base_manager.create(drive=drive, name="Source")
            value = drive.alice.pk if field == "owner_id" else folder.pk
        elif kind == "page":
            vault = vault_for(drive.alice)
            row = Page.objects.create_in(vault, title="Source", kind=Page.PageKind.FOLDER)
            target = Page.objects.create_in(vault, title="Target", kind=Page.PageKind.FOLDER)
            value = None if field == "vault_id" else target.pk
        else:
            thread = Thread.objects.create(owner=drive.alice)
            row = Message.objects.create(thread=thread)
            value = None if field == "thread_id" else 999999
        before = getattr(row, field)
        with pytest.raises(ValidationError):
            write(row, field, value, path)
        row.refresh_from_db()
        assert getattr(row, field) == before


def test_page_writer_cannot_move_a_page_to_a_private_vault(drive):
    bob = get_user_model().objects.create_user(username="binding-vault-bob", audience="member")
    source, destination = vault_for(drive.alice), vault_for(bob)
    with actor_context(drive.alice):
        page = Page.objects.create_in(source, title="Private", kind=Page.PageKind.FOLDER)
        with pytest.raises(ValidationError):
            write(page, "vault_id", destination.pk, "save")
    page.refresh_from_db()
    assert page.vault_id == source.pk


def test_message_editor_cannot_reroot_a_message(drive):
    bob = get_user_model().objects.create_user(audience="member", username="binding-thread-bob")
    with system_context(reason="fixtures.load"):
        source = Thread.objects.create(owner=drive.alice)
        destination = Thread.objects.create(owner=bob)
        message = Message.objects.create(thread=source)
    with actor_context(drive.alice):
        row = Message.objects.get(pk=message.pk)
        assert row.has_access("write")
        with pytest.raises(ValidationError):
            write(row, "thread_id", destination.pk, "save")
    message.refresh_from_db()
    assert message.thread_id == source.pk


def test_declared_storage_moves_preserve_the_scope_and_derive_paths(drive):
    with actor_context(drive.alice):
        source = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Source")
        target = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Target")
        source.reparent(target)
        assert source.parent_id == target.pk and source.path.startswith(target.path)
        file = File.objects.draft(filename="File", drive_id=str(drive.sqid))
        file.move(target)
        assert file.folder_id == target.pk and file.drive_id == drive.pk


def test_page_reparent_requires_source_share_and_destination_write(drive):
    writer = get_user_model().objects.create_user(audience="member", username="binding-page-writer")
    vault = vault_for(drive.alice)
    with actor_context(drive.alice):
        grant_test_relation(vault, "editor", writer)
        source = Page.objects.create_in(vault, title="Source", kind=Page.PageKind.FOLDER)
        target = Page.objects.create_in(vault, title="Target", kind=Page.PageKind.FOLDER)
    with actor_context(writer), pytest.raises(PermissionDenied):
        Page.objects.get(pk=source.pk).reparent(target)
    with actor_context(drive.alice):
        source.reparent(target)
    assert source.parent_id == target.pk


@pytest.mark.parametrize("kind", ["folder", "file", "page"])
def test_graphql_moves_dispatch_to_the_authorized_binding_verb(drive, kind):
    with actor_context(drive.alice):
        if kind == "page":
            vault = vault_for(drive.alice)
            source = Page.objects.create_in(vault, title="Source", kind=Page.PageKind.FOLDER)
            target = Page.objects.create_in(vault, title="Target", kind=Page.PageKind.FOLDER)
        else:
            target = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Target")
            source = (
                File.objects.draft(filename="Source", drive_id=str(drive.sqid))
                if kind == "file" else Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Source")
            )
    field = "folder" if kind == "file" else "parent"
    module = import_module("angee.knowledge.schema" if kind == "page" else "angee.storage.schema")
    schema = addon_schema(module.schemas, "console")
    mutation = (
        """mutation Move($id: ID!, $target: ID!) {
          move_file(id: $id, folder: $target) { ok }
        }"""
        if kind == "file" else f"""mutation Move($id: String!, $target: ID!) {{
          update_{kind}s_by_pk(pk_columns: {{id: $id}}, _set: {{{field}: $target}}) {{ id }}
        }}"""
    )
    result_data(execute_schema(
        schema, mutation, {"id": source.public_id, "target": target.public_id}, user=drive.alice,
    ))
    source.refresh_from_db()
    assert getattr(source, f"{field}_id") == target.pk


def test_graphql_file_updates_cannot_relocate(drive):
    with actor_context(drive.alice):
        source = File.objects.draft(filename="Source", drive_id=str(drive.sqid))
        target = Folder.objects.create_in_drive(drive_id=str(drive.sqid), name="Target")
    schema = addon_schema(import_module("angee.storage.schema").schemas, "console")
    refused = execute_schema(
        schema,
        """mutation Move($id: String!, $target: ID!) {
          update_files_by_pk(pk_columns: {id: $id}, _set: {folder: $target}) { id }
        }""",
        {"id": source.public_id, "target": target.public_id}, user=drive.alice,
    )
    assert refused.errors and any("unknown field 'folder'" in error.message for error in refused.errors)
    updated = result_data(execute_schema(
        schema,
        """mutation Rename($id: String!) {
          update_files_by_pk(pk_columns: {id: $id}, _set: {title: "Renamed"}) { id title }
        }""",
        {"id": source.public_id}, user=drive.alice,
    ))
    assert updated["update_files_by_pk"] == {"id": source.public_id, "title": "Renamed"}
    source.refresh_from_db()
    assert source.title == "Renamed"
    assert source.folder_id is None and source.drive_id == drive.pk


@pytest.mark.parametrize("queryset", [False, True])
def test_system_user_delete_clears_milestone_receipt_and_folder_owner(queryset):
    Project = apps.get_model("projects", "Project")
    Milestone = apps.get_model("projects", "Milestone")
    Folder = apps.get_model("parties", "Folder")
    owner = get_user_model().objects.create_user(username="retained-project-owner", audience="member")
    user = get_user_model().objects.create_user(audience="member", username="retained-reacher")
    with actor_context(owner):
        project = Project.objects.create(title="Project")
        milestone = Milestone.objects.create(project=project, name="Reached")
    with system_context(reason="fixtures.load"):
        milestone.reached_by = user
        milestone.allow_immutable_save("reached_by_id")
        milestone.save(update_fields=["reached_by"])
        folder = Folder._base_manager.create(name="Folder", created_by=user)
    with actor_context(owner):
        with pytest.raises(ValidationError):
            Milestone._base_manager.filter(pk=milestone.pk).update(reached_by=None)
        with pytest.raises(PermissionDenied):
            Folder._base_manager.filter(pk=folder.pk).update(owner=None)
    with system_context(reason="iam.users.delete"):
        target = get_user_model().objects.filter(pk=user.pk) if queryset else user
        target.delete()
    milestone.refresh_from_db()
    folder.refresh_from_db()
    assert milestone.reached_by_id is None and folder.owner_id is None
    assert not get_user_model()._base_manager.filter(pk=user.pk).exists()


def test_membership_refuses_an_unlisted_sudo_reason(drive):
    Group = apps.get_model("spaces", "Group")
    Membership = apps.get_model("spaces", "Membership")
    Person = apps.get_model("parties", "Person")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Group", owner=drive.alice)
        person = Person.objects.create(display_name="Member")
        membership = Membership.objects.create(group=group, party=person)
    with pytest.raises(PermissionDenied):
        membership.sudo(reason="unrelated").save()
    membership.sudo(reason="spaces.membership.confirm").save()


def test_trusted_membership_provisioning_uses_its_declared_writer(drive):
    Group = apps.get_model("spaces", "Group")
    Membership = apps.get_model("spaces", "Membership")
    Person = apps.get_model("parties", "Person")
    with system_context(reason="work.group.provision"):
        group = Group.objects.create(name="Provisioned", owner=drive.alice)
        person = Person.objects.create(display_name="Provisioned member")
        membership = Membership.objects.provision_confirmed(
            group=group, party=person, role=Membership.MembershipRole.MEMBER, provisioned_by=drive.alice,
        )
    assert membership.status == Membership.MembershipStatus.CONFIRMED


def test_history_replay_uses_its_declared_writer_without_rebinding(drive, django_capture_on_commit_callbacks):
    Group = apps.get_model("spaces", "Group")
    Membership = apps.get_model("spaces", "Membership")
    Person = apps.get_model("parties", "Person")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="History", owner=drive.alice)
        person = Person.objects.create(display_name="Historic member")
        membership = Membership.objects.create(group=group, party=person)
    with actor_context(drive.alice), django_capture_on_commit_callbacks(execute=True):
        with changeset(fresh=True):
            membership.confirm()
    with actor_context(drive.alice):
        boundary = Membership.history.filter(id=membership.pk).order_by("-history_id").first().changeset
        boundary.with_actor(drive.alice).revert()
    membership.refresh_from_db()
    assert membership.status == "suggested" and membership.group_id == group.pk and membership.party_id == person.pk
