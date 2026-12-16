"""Spaces addon models, roster-derived access, and messaging extension tests."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from rebac import PermissionDenied, actor_context, system_context, to_object_ref, to_subject_ref
from rebac.backends import backend
from rebac.models import SchemaRelation, active_relationship_model

from angee.base.build import (
    render_zed,
)
from angee.base.rebac_schema import declared_rebac_schema
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import assert_private_hasura_insert_access, execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from angee.messaging import schema as messaging_schema
from angee.parties import schema as parties_schema

Fragment = apps.get_model("messaging", "Fragment")
Group = apps.get_model("spaces", "Group")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Membership = apps.get_model("spaces", "Membership")
Page = apps.get_model("knowledge", "Page")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
Queue = apps.get_model("work", "Queue")
Thread = apps.get_model("messaging", "Thread")
Vault = apps.get_model("knowledge", "Vault")

# These concrete test models register after Django's app population. The lazy
# string relation resolves when ``Party`` registers, but Django may already have
# cached ``related_model`` while the source models were inspected during setup.
Membership._meta.get_field("party").__dict__.pop("related_model", None)
spaces_schema = importlib.import_module("angee.spaces.schema")


ROLE_RELATIONS = {"owner": "manager", "moderator": "editor", "member": "commenter", "viewer": "viewer"}


def _role_relations(group: Group, user: Any) -> set[str]:
    """Return roster roles resolved live for ``user`` on ``group``."""

    # The fixture may still be inside system_context; dispatching an explicit
    # subject to the backend evaluates policy without an ambient sudo bypass.
    return {
        role
        for role, relation in ROLE_RELATIONS.items()
        if backend().check_access(
            subject=to_subject_ref(user), action=relation, resource=to_object_ref(group),
        ).allowed
    }


def _group_relationship_count(group: Group) -> int:
    """Return every relationship whose resource is ``group``."""

    return active_relationship_model().objects.filter(
        resource_type="spaces/group",
        resource_id=str(group.pk),
    ).count()


def _person_for(username: str) -> tuple[Any, Person]:
    """Create one platform user and its canonical parties Person."""

    user = create_user(username)
    with system_context(reason="fixtures.load"):
        person = Person.objects.for_user(user)
    return user, person


def _schema() -> Any:
    """Build the composed console schema used by spaces."""

    modules = (
        parties_schema,
        messaging_schema,
        spaces_schema,
    )
    addons = [
        SchemaAddon(
            {
                "console": {
                    key: tuple(module.schemas["console"].get(key, ()))
                    for key in SCHEMA_PART_KEYS
                }
            }
        )
        for module in modules
    ]
    return GraphQLSchemas(addons).build("console")


def test_group_create_ignores_roster_backings_unused_by_create(db: None) -> None:
    """The authenticated create arm needs none of the filtered reverse roster paths."""

    del db
    actor = create_user("spaces-unused-roster")
    result = execute_schema(
        _schema(),
        'mutation { insert_space_groups_one(object: {name: "No roster"}) { id } }',
        user=actor,
    )
    public_id = result_data(result)["insert_space_groups_one"]["id"]
    group = Group._base_manager.get(sqid=public_id)
    assert group.created_by_id == actor.pk
    assert not Membership._base_manager.filter(group=group).exists()


def test_group_console_insert_establishes_private_owner_access(
    db: None,
) -> None:
    """The new group's owner can read and write it; an outsider cannot read it."""

    del db
    creator = create_user("spaces-group-creator")
    outsider = create_user("spaces-group-outsider")
    schema = _schema()

    created, readable, updated = assert_private_hasura_insert_access(
        schema,
        creator=creator,
        outsider=outsider,
        create_mutation="""
            mutation CreateGroup {
              insert_space_groups_one(object: {name: "Private"}) {
                id
                name
                slug
              }
            }
            """,
        create_root="insert_space_groups_one",
        detail_query="""
            query Group($id: String!) {
              space_groups_by_pk(id: $id) { id name description }
            }
            """,
        detail_root="space_groups_by_pk",
        update_mutation="""
            mutation UpdateGroup($id: String!) {
              update_space_groups_by_pk(
                pk_columns: {id: $id}
                _set: {description: "Creator write"}
              ) { id description }
            }
            """,
        update_root="update_space_groups_by_pk",
    )
    assert created["name"] == "Private"
    assert created["slug"] == "private"
    assert readable == {"id": created["id"], "name": "Private", "description": ""}
    assert updated == {"id": created["id"], "description": "Creator write"}


def test_membership_console_insert_inherits_group_owner_access(
    db: None,
) -> None:
    """A group's owner can create, read and write roster rows; an outsider cannot."""

    del db
    creator = create_user("spaces-membership-creator")
    outsider = create_user("spaces-membership-outsider")
    with system_context(reason="fixtures.load"):
        group = Group._base_manager.create(
            name="Private",
            slug="private-membership",
            created_by=creator,
        )
        party = Party._base_manager.create(display_name="Member", created_by=creator)
    schema = _schema()

    created, readable, updated = assert_private_hasura_insert_access(
        schema,
        creator=creator,
        outsider=outsider,
        create_mutation="""
            mutation CreateMembership($group: ID!, $party: ID!) {
              insert_space_memberships_one(
                object: {group: $group, party: $party, role: "member"}
              ) { id role }
            }
            """,
        create_root="insert_space_memberships_one",
        create_variables={"group": group.sqid, "party": party.sqid},
        detail_query="""
            query Membership($id: String!) {
              space_memberships_by_pk(id: $id) { id role }
            }
            """,
        detail_root="space_memberships_by_pk",
        update_mutation="""
            mutation UpdateMembership($id: String!) {
              update_space_memberships_by_pk(
                pk_columns: {id: $id}
                _set: {role: "moderator"}
              ) { id role }
            }
            """,
        update_root="update_space_memberships_by_pk",
    )
    assert created["role"] == "MEMBER"
    assert readable == {"id": created["id"], "role": "MEMBER"}
    assert updated == {"id": created["id"], "role": "MODERATOR"}


def test_group_crud_slug_uniqueness_and_unscoped_hierarchy(db: None) -> None:
    """Groups support hierarchy and share ownership and audience with concrete children."""

    del db
    owner, person = _person_for("spaces-child-owner")
    with system_context(reason="fixtures.load"):
        queue = Queue.objects.create(name="Dispatch", key="DSP", created_by=owner)
        Membership.objects.create(group=queue, party=person, is_confirmed=True)
        assert Queue._meta.get_field("owner").model is Group
        assert queue.owner_id == owner.pk
        assert [entry.party_id for entry in queue.thread_audience()] == [person.pk]
        queue.delete()

        root = Group.objects.create(name="Community")
        sibling = Group.objects.create(name="Community")
        child = Group.objects.create(name="Moderators", parent=root)

        assert root.slug == "community"
        assert sibling.slug == "community-2"
        assert child.slug == "moderators"
        assert child.parent == root
        assert child.path.startswith(root.path)

        root.description = "Shared customer community"
        root.save(update_fields=["description", "updated_at"])
        root.refresh_from_db()
        assert root.description == "Shared customer community"

        with pytest.raises(IntegrityError), transaction.atomic():
            Group.objects.create(name="Duplicate", slug="community")

        child.delete()
        sibling.delete()
        root.delete()
        assert Group.objects.count() == 0


def test_membership_crud_and_pair_uniqueness(db: None) -> None:
    """A roster has one mutable role-bearing row per group/party pair."""

    del db
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Community", slug="community")
        party = Party.objects.create(display_name="Guest")
        membership = Membership.objects.create(group=group, party=party)

        assert membership.role == Membership.MembershipRole.MEMBER
        membership.role = Membership.MembershipRole.MODERATOR
        membership.save(update_fields=["role", "updated_at"])
        membership.refresh_from_db()
        assert membership.role == Membership.MembershipRole.MODERATOR

        with pytest.raises(IntegrityError), transaction.atomic():
            Membership.objects.create(group=group, party=party)

        membership.delete()
        assert Membership.objects.count() == 0


def test_membership_lifecycle_filters_live_roles(
    db: None,
) -> None:
    """Pending, dismissed and unrelated roles deny in direct and queryset checks."""

    del db
    user, person = _person_for("spaces-member")
    other_user, other_person = _person_for("spaces-other-member")

    for role, relation in ROLE_RELATIONS.items():
        persisted = SchemaRelation.objects.get(definition__resource_type="spaces/group", name=relation)
        assert persisted.backing == {
            "kind": "fk",
            "path": "memberships__party__person__user",
            "filters": {
                "memberships__is_confirmed": True,
                "memberships__is_dismissed": False,
                "memberships__role": role,
            },
        }

    def assert_roles(group: Group, expected: set[str]) -> None:
        assert _role_relations(group, user) == expected
        for role, relation in ROLE_RELATIONS.items():
            scoped = Group.objects.with_actor(user).with_action(relation).filter(pk=group.pk)
            assert scoped.exists() == (role in expected), str(scoped.query)

    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Community", slug="community")
        membership = Membership.objects.create(
            group=group,
            party=person,
            role=Membership.MembershipRole.OWNER,
        )
        other_membership = Membership.objects.create(
            group=group, party=other_person, role=Membership.MembershipRole.VIEWER,
        )
        other_membership.confirm()
        assert_roles(group, set())
        assert _role_relations(group, other_user) == {"viewer"}

        membership.confirm()
        assert_roles(group, {"owner"})

        membership.dismiss()
        assert_roles(group, set())

        membership.confirm()
        membership.role = Membership.MembershipRole.MODERATOR
        membership.save(update_fields=["role", "updated_at"])
        assert_roles(group, {"moderator"})

        Membership.objects.filter(pk=membership.pk).delete()
        assert_roles(group, set())


def test_membership_repoint_changes_the_live_holder(db: None) -> None:
    """Moving a confirmed roster row makes its new user's live role replace the old one."""

    del db
    old_user, old_person = _person_for("spaces-old-member")
    new_user, new_person = _person_for("spaces-new-member")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Community", slug="community")
        membership = Membership.objects.create(group=group, party=old_person)
        membership.confirm()
        membership.party = new_person
        with pytest.raises(ValidationError):
            membership.save(update_fields=["party", "updated_at"])
        with system_context(reason="merge"):
            membership.save(update_fields=["party", "updated_at"])

    assert _role_relations(group, old_user) == set()
    assert _role_relations(group, new_user) == {"member"}


def test_confidence_only_save_leaves_pending_membership_without_roles(db: None) -> None:
    """Changing confidence does not grant a pending member any roster role."""

    del db
    _user, person = _person_for("spaces-unchanged-member")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Community", slug="community")
        membership = Membership.objects.create(group=group, party=person)

        membership.confidence = 0.5
        membership.save(update_fields=["confidence", "updated_at"])
        assert _role_relations(group, _user) == set()


def test_person_user_change_changes_the_live_roster_holder(db: None) -> None:
    """Changing Person.user immediately changes who holds each confirmed roster role."""

    del db
    old_user, person = _person_for("spaces-person-old-user")
    new_user = create_user("spaces-person-new-user")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Community", slug="community")
        membership = Membership.objects.create(
            group=group,
            party=person,
            role=Membership.MembershipRole.MODERATOR,
        )
        membership.confirm()
        person.user = new_user
        person.save(update_fields=["user", "updated_at"])

    assert _role_relations(group, old_user) == set()
    assert _role_relations(group, new_user) == {"moderator"}


def test_provisioned_seat_requires_system_context_and_is_idempotent(db: None) -> None:
    """System provisioning confirms one attributed seat and repeats as a no-op."""

    del db
    holder, person = _person_for("spaces-provisioned-holder")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Provisioned", slug="provisioned")
        suggestion = Membership.objects.create(group=group, party=person, is_dismissed=True)
    with actor_context(holder), pytest.raises(PermissionDenied):
        Membership.objects.provision_confirmed(
            group=group, party=person, role=Membership.MembershipRole.OWNER, provisioned_by=holder
        )
    with system_context(reason="fixtures.load"):
        seat = Membership.objects.provision_confirmed(
            group=group, party=person, role=Membership.MembershipRole.OWNER, provisioned_by=holder
        )
        assert seat.pk == suggestion.pk
        confirmed = Membership._base_manager.get(pk=seat.pk)
        assert (confirmed.role, confirmed.is_confirmed, confirmed.is_dismissed, confirmed.confidence) == (
            Membership.MembershipRole.OWNER, True, False, 1.0
        )
        again = Membership.objects.provision_confirmed(
            group=group, party=person, role=Membership.MembershipRole.OWNER, provisioned_by=holder
        )
    assert again.pk == seat.pk
    assert Membership._base_manager.get(pk=seat.pk).updated_at == confirmed.updated_at
    with system_context(reason="fixtures.load"):
        _newcomer, newcomer_person = _person_for("spaces-provisioned-newcomer")
        created = Membership.objects.provision_confirmed(
            group=group, party=newcomer_person, role="member", provisioned_by=holder
        )
    assert (created.created_by_id, created.updated_by_id, created.is_confirmed) == (holder.pk, holder.pk, True)


def test_visibility_reads_persisted_facts_including_bulk_writes(db: None) -> None:
    """Dirty and deferred values do not replace the persisted visibility column."""

    reader = to_subject_ref(create_user("spaces-persisted-reader"))
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Community", visibility=Group.GroupVisibility.PUBLIC)
        group.visibility = Group.GroupVisibility.PRIVATE
        group.description = "Only content changed"
        group.save(update_fields=["description"])
        assert backend().check_access(subject=reader, action="read", resource=to_object_ref(group)).allowed

        group = Group.objects.defer("visibility").get(pk=group.pk)
        group.description = "Deferred policy"
        group.save(update_fields=["description"])
        assert backend().check_access(subject=reader, action="read", resource=to_object_ref(group)).allowed
        group.visibility = Group.GroupVisibility.PRIVATE
        group.save(update_fields=["visibility"])
        assert not backend().check_access(subject=reader, action="read", resource=to_object_ref(group)).allowed

        Group.objects.filter(pk=group.pk).update(visibility=Group.GroupVisibility.PUBLIC)
        assert backend().check_access(subject=reader, action="read", resource=to_object_ref(group)).allowed
        for path in ("", group.path):
            with pytest.raises(ValidationError, match="saved-row owner"):
                Group.objects.bulk_create([
                    Group(name="Public", slug="public", visibility=Group.GroupVisibility.PUBLIC, path=path),
                ])
            assert not Group.objects.filter(slug="public").exists()
        inserted = Group.objects.create(name="Public", slug="public", visibility=Group.GroupVisibility.PUBLIC)
        assert inserted.path == f"/{inserted.pk:0{Group.path_segment_width}d}/"
        assert backend().check_access(subject=reader, action="read", resource=to_object_ref(inserted)).allowed
        assert _group_relationship_count(group) == _group_relationship_count(inserted) == 0


def test_group_delete_removes_roster_rows(db: None) -> None:
    """Deleting a public group removes its canonical roster rows."""

    del db
    user, person = _person_for("spaces-delete-member")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(
            name="Community",
            slug="community",
            visibility=Group.GroupVisibility.PUBLIC,
        )
        membership = Membership.objects.create(
            group=group,
            party=person,
            role=Membership.MembershipRole.OWNER,
        )
        membership.confirm()
        assert _role_relations(group, user) == {"owner"}
        assert _group_relationship_count(group) == 0

        resource_id = str(group.pk)
        membership_id = membership.pk
        group.delete()
        assert not Membership.objects.filter(pk=membership_id).exists()

    assert not active_relationship_model().objects.filter(
        resource_type="spaces/group",
        resource_id=resource_id,
    ).exists()


def test_spaces_thread_manager_selects_readable_group_bound_threads(db: None) -> None:
    """``Thread.spaces`` keeps the actor scope and the caller's filters; ``objects`` stays the default manager."""

    del db
    member, person = _person_for("spaces-bound-member")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Bound", slug="bound")
        Membership.objects.create(group=group, party=person).confirm()
        other = Group.objects.create(name="Other", slug="other")
        bound = Thread.objects.create(modality=Thread.Modality.GROUP)
        bound.groups.add(group)
        bound.grant_record_access("viewer", member)
        twice = Thread.objects.create(modality=Thread.Modality.GROUP)
        twice.groups.add(group, other)
        twice.grant_record_access("viewer", member)
        unreadable = Thread.objects.create(modality=Thread.Modality.GROUP)
        unreadable.groups.add(other)
        Thread.objects.create(modality=Thread.Modality.GROUP)
        Thread.objects.create(modality=Thread.Modality.DIRECT).groups.add(group)

    assert Thread._default_manager.name == "objects"
    with actor_context(member):
        assert sorted(Thread.spaces.bound_to_groups().values_list("pk", flat=True)) == sorted([bound.pk, twice.pk])
        assert list(Thread.spaces.filter(pk=twice.pk).bound_to_groups().values_list("pk", flat=True)) == [twice.pk]


def test_narrow_space_thread_labels_have_constant_queries(db: None) -> None:
    """A narrow space-thread page loads its label fields with the page, never per row."""

    del db
    member, person = _person_for("spaces-label-member")
    at = datetime(2026, 9, 1, tzinfo=UTC)
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Labels", slug="labels")
        Membership.objects.create(group=group, party=person).confirm()
        rows = []
        for index in range(25):
            thread = Thread.objects.create(
                modality=Thread.Modality.GROUP,
                last_message_at=at - timedelta(minutes=index),
                title=None if index == 1 else Fragment.objects.upsert(text=f"Group thread {index:02}"),
            )
            thread.groups.add(group)
            thread.grant_record_access("viewer", member)
            rows.append(thread)
        expected = [{"id": str(row.sqid), "display_name": str(row)} for row in rows]
        assert expected[1]["display_name"] == f"thread:{rows[1].sqid}"

    schema = _schema()
    query = """
        query Labels($limit: Int!) {
          space_threads(limit: $limit, order_by: [{last_message_at: desc}]) { id display_name }
        }
    """
    # Measured warm: the first read resolves the policy's content types once per process.
    result_data(execute_schema(schema, query, {"limit": 1}, user=member))
    counts = []
    for size in (1, 25):
        with CaptureQueriesContext(connection) as captured:
            payload = result_data(execute_schema(schema, query, {"limit": size}, user=member))
        assert payload["space_threads"] == expected[:size]
        counts.append(len(captured))
    assert counts[0] == counts[1], f"Narrow space-thread labels must not refetch deferred fields per row: {counts}"


def test_team_member_clones_an_ownerless_template_vault(db: None) -> None:
    """A template vault reachable only through its team is cloned by a member, not by an outsider."""

    del db
    member, person = _person_for("spaces-template-member")
    outsider = create_user("spaces-template-outsider")
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Managers", slug="managers")
        Membership.objects.create(group=group, party=person, is_confirmed=True)
        template = Vault.objects.create(name="Intake template", team=group)
        MarkdownPage.objects.create(vault=template, title="Checklist", kind=Page.PageKind.TEMPLATE)
    assert template.owner_id is None

    with actor_context(member):
        clone = Vault.objects.create_from(template, name="Intake 12")
    assert (clone.owner_id, clone.team_id) == (member.pk, None)
    assert [row.title for row in Page.objects.as_user(member).filter(vault=clone)] == ["Checklist"]
    with actor_context(outsider), pytest.raises(Vault.DoesNotExist):
        Vault.objects.create_from(template, name="Taken")


def test_spaces_fragment_binds_the_vault_to_its_team_roster() -> None:
    """The composed vault reads and writes through its team; delete and share stay the owner's."""

    knowledge = declared_rebac_schema(apps.get_app_config("knowledge"))
    assert knowledge is not None
    definition = knowledge.get_definition("knowledge/vault")
    assert definition is not None
    assert "space" in {relation.name for relation in definition.relations}

    rendered = render_zed("angee.knowledge", knowledge)
    assert "relation space: spaces/group // rebac:field=team" in rendered
    block = rendered.split("definition knowledge/vault {", maxsplit=1)[1].split("\n}", maxsplit=1)[0]
    permissions = {
        line.split("=", maxsplit=1)[0].split()[1]: line
        for line in block.splitlines()
        if line.strip().startswith("permission ")
    }
    assert "space->member" in permissions["read"]
    assert "space->write" in permissions["write"]
    assert "manage" in permissions["write__team"]
    assert "team" not in permissions["delete"]
    assert "team" not in permissions["share"]


