"""Parties' roles: a contact reader, manager and admin hold on every party what a per-record grant holds on one.

The decision table runs every kind of actor (each role, a manager through a group,
the owner, a per-record editor, a directory's contact reader, a platform admin and
nobody) against every row the roles reach: a person and their party, an
organization, a handle, an address, a relationship, a folder, a circle and its
membership, the people vault and a page in it, a record activity about the party and
the directory. A directory's contact readers keep exactly what they read before
roles existed, and each actor's read of a person and an organization projects
what the table holds.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import PermissionDenied, SubjectRef, actor_context, system_context, to_object_ref
from rebac.roles import grant as grant_role

from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.parties.tests.test_parties_directory_readers import _allowed, _grant, _scoped
from angee.parties.tests.test_parties_directory_readers import contacts as contacts  # noqa: F401 -- the shared contacts world

Circle = apps.get_model("parties", "Circle")
CircleMember = apps.get_model("parties", "CircleMember")
Directory = apps.get_model("parties", "Directory")
Folder = apps.get_model("parties", "Folder")
Group = apps.get_model("iam", "Group")
Handle = apps.get_model("parties", "Handle")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
RecordBinding = apps.get_model("knowledge", "RecordBinding")
Resource = apps.get_model("resources", "Resource")
Activity = apps.get_model("projects", "Activity")
Vault = apps.get_model("knowledge", "Vault")

ROLES = ("contact_reader", "contact_manager", "contact_admin")
parties_schema = importlib.import_module("angee.parties.schema")


@pytest.fixture
def world(contacts: SimpleNamespace) -> SimpleNamespace:
    """The contacts world, a holder of each role (and a manager through a group), a per-record editor, a user
    with no role, the people vault, an address-book folder, a circle with a membership, a record activity and a
    colleague's own person with a handle and a activity about them."""

    users = get_user_model()
    c = contacts
    holders = {role: users.objects.create_user(username=f"role-{role}") for role in ROLES}
    editor = users.objects.create_user(username="role-per-record-editor")
    nobody = users.objects.create_user(username="role-nobody")
    group_manager = users.objects.create_user(username="role-group-manager")
    with system_context(reason="tests.parties_roles.seed"):
        for role, user in holders.items():
            grant_role(actor=user, role=f"parties/role:{role}")
        _grant(c.person, "editor", editor)
        _grant(c.person_party, "editor", editor)
        group = Group.objects.create(name="Contact managers")
        group.add_member(str(SubjectRef(to_object_ref(group_manager))))
        grant_role(actor=SubjectRef.of("auth/group", str(group.pk), "member"), role="parties/role:contact_manager")
        book = Folder.objects.create(name="Book", owner=c.owner, created_by=c.owner)
        circle = Circle.objects.create(name="Close", owner=c.owner, created_by=c.owner)
        membership = CircleMember.objects.create(circle=circle, party=c.person_party, created_by=c.owner)
        activity = Activity.objects.create(root=c.person_party, title="About Ada")
        # A colleague's own person, which the contacts' owner keeps, with a handle the owner asserted.
        account = Person.objects.create(
            display_name="Lin Colleague", created_by=c.owner, user=users.objects.create_user(username="role-colleague")
        )
        account_handle = Handle.objects.create(platform="phone", value="+15550199", created_by=c.owner)
        Party.objects.assert_handle(Party.objects.get(pk=account.pk), account_handle, asserted_by=c.owner)
        account_activity = Activity.objects.create(
            root=Party.objects.get(pk=account.pk), title="About Lin"
        )
    Resource.objects.load_addons((apps.get_app_config("knowledge"),), tiers=[Resource.Tier.INSTALL])
    with system_context(reason="tests.parties_roles.vault"):
        vault = Vault.objects.for_resource(Vault.PEOPLE)
        folder = RecordBinding.objects.party_folder(c.unlinked, vault=vault, title="Grace Unlinked (folder)")
        note = Page.objects.create_in(vault, parent=folder, title="Grace Unlinked: notes", body="Likes jazz.")
    return SimpleNamespace(
        **vars(c),
        holders=holders,
        editor=editor,
        nobody=nobody,
        group_manager=group_manager,
        vault=vault,
        folder=folder,
        note=note,
        book=book,
        circle=circle,
        membership=membership,
        activity=activity,
        account=account,
        account_handle=account_handle,
        account_activity=account_activity,
    )


def _actors(w: SimpleNamespace) -> dict[str, Any]:
    return {
        "nobody": w.nobody,
        "reader": w.holders["contact_reader"],
        "manager": w.holders["contact_manager"],
        "admin": w.holders["contact_admin"],
        "group manager": w.group_manager,
        "owner": w.owner,
        "editor": w.editor,
        "dir reader": w.reader,
        "platform": w.admin,
    }


def _rows(w: SimpleNamespace) -> dict[str, Any]:
    return {
        "person": w.person,
        "party": w.person_party,
        "organization": w.organization,
        "handle": w.own_handle,
        "address": w.address,
        "relationship": w.edge,
        "folder": w.book,
        "circle": w.circle,
        "circle member": w.membership,
        "vault": w.vault,
        "vault page": w.note,
        "activity": w.activity,
        "directory": w.directory,
        "account person": w.account,
        "account party": Party.objects.sudo(reason="tests.parties_roles.rows").get(pk=w.account.pk),
        "account handle": w.account_handle,
        "account activity": w.account_activity,
        "account user": w.account.user,
    }


# Who holds each action on each row, across every kind of actor: the roles, a member of a group the manager
# role is granted to, the person's owner, a per-record editor of the person, a directory's contact reader and a
# platform admin. Every actor not listed is denied.
EVERY = ("reader", "manager", "admin", "group manager", "owner", "editor", "dir reader", "platform")
ROLE_HOLDERS = ("reader", "manager", "admin", "group manager")
WRITERS = ("manager", "admin", "group manager", "owner", "platform")
ADMINS = ("admin", "owner", "platform")
MATRIX: dict[str, dict[str, tuple[str, ...]]] = {
    "person": {
        "read": EVERY,
        "read_private": (*ROLE_HOLDERS, "owner", "editor", "platform"),
        "read__notes": (*ROLE_HOLDERS, "owner", "editor", "platform"),
        "read__birthday": (*ROLE_HOLDERS, "owner", "editor", "platform"),
        "write": (*WRITERS, "editor"),
        # Merging away retires to the trash: through the roles, the contact admin's.
        "merge_away": (*ADMINS, "editor"),
        "delete": ADMINS,
        # Sharing a person writes the grant on its party: the person's share is its party's.
        "share": (*ADMINS, "editor"),
        # The person's owner column moves with its party's transfer.
        "write__owner": ADMINS,
        # Adoption runs through the roles' own members, never a platform admin's reach of every role.
        "adopt": ("manager", "admin", "group manager", "owner", "editor"),
    },
    "party": {
        "read": EVERY,
        "read_private": (*ROLE_HOLDERS, "owner", "editor", "platform"),
        "read__notes": (*ROLE_HOLDERS, "owner", "editor", "platform"),
        "write": (*WRITERS, "editor"),
        "merge_away": (*ADMINS, "editor"),
        # Granting a per-record read outlives the granter's role: through the roles, the contact admin's.
        "share": (*ADMINS, "editor"),
        # A batch merge is an active person's who may merge the party away (merge_away).
        "batch_merge": (*ADMINS, "editor"),
        "delete": ADMINS,
        "transfer": ADMINS,
    },
    "organization": {
        "read": (*ROLE_HOLDERS, "owner", "dir reader", "platform"),
        "read_private": (*ROLE_HOLDERS, "owner", "platform"),
        "read__notes": (*ROLE_HOLDERS, "owner", "platform"),
        "write": WRITERS,
        "merge_away": ADMINS,
        "delete": ADMINS,
        # An organization's owner column moves with its party's transfer, and sharing it is its party's share.
        "write__owner": ADMINS,
        "share": ADMINS,
    },
    "handle": {"read": (*ROLE_HOLDERS, "owner", "platform"), "write": WRITERS, "share": ADMINS, "delete": ADMINS},
    "address": {"read": (*ROLE_HOLDERS, "owner", "dir reader", "platform"), "write": WRITERS, "delete": ADMINS},
    "relationship": {"read": (*ROLE_HOLDERS, "owner", "dir reader", "platform"), "write": WRITERS, "delete": ADMINS},
    "folder": {"read": (*ROLE_HOLDERS, "owner", "platform"), "write": WRITERS, "delete": ADMINS, "transfer": ADMINS},
    "circle": {"read": (*ROLE_HOLDERS, "owner", "platform"), "write": WRITERS, "delete": ADMINS, "transfer": ADMINS},
    "circle member": {"read": (*ROLE_HOLDERS, "owner", "platform"), "write": WRITERS, "delete": ADMINS},
    "vault": {
        "read": (*ROLE_HOLDERS, "platform"),
        "write": ("manager", "admin", "group manager", "platform"),
        # A contact admin removes the vault's pages, never the vault (knowledge/vault#page_delete).
        "delete": ("platform",),
        "share": ("platform",),
        "transfer": ("platform",),
    },
    # A person's note in the people vault, written by the system: the vault lends it.
    "vault page": {
        "read": (*ROLE_HOLDERS, "platform"),
        "write": ("manager", "admin", "group manager", "platform"),
        "delete": ("admin", "platform"),
    },
    # An ownerless activity about the party: the party lends its per-record holders what
    # they hold on it, and the roles read it but write none (parties/party#role_write_as_subject).
    "activity": {
        "read": (*ROLE_HOLDERS, "owner", "editor", "platform"),
        "write": ("owner", "editor", "platform"),
        "share": ("owner", "editor", "platform"),
        "delete": ("owner", "editor", "platform"),
        "transfer": ("owner", "editor", "platform"),
    },
    # A colleague's own person (the contacts' owner keeps it): the roles read their identity and no more
    # (parties/party#role_withheld).
    "account person": {
        "read": (*ROLE_HOLDERS, "owner", "platform"),
        "read_private": ("owner", "platform"),
        "read__birthday": ("owner", "platform"),
        "write": ("owner", "platform"),
        "merge_away": ("owner", "platform"),
        "delete": ("owner", "platform"),
        "share": ("owner", "platform"),
        "write__owner": ("owner", "platform"),
        # The roles lend no adoption of an account's own person, which adoption refuses anyway.
        "adopt": ("owner",),
    },
    "account party": {
        "read": (*ROLE_HOLDERS, "owner", "platform"),
        "read_private": ("owner", "platform"),
        "write": ("owner", "platform"),
        "merge_away": ("owner", "platform"),
        "share": ("owner", "platform"),
        "batch_merge": ("owner", "platform"),
        "delete": ("owner", "platform"),
        "transfer": ("owner", "platform"),
    },
    "account handle": {"read": ("owner", "platform"), "write": ("owner", "platform"), "delete": ("owner", "platform")},
    "account activity": {"read": ("owner", "platform"), "write": ("owner", "platform")},
    # Their identity is what pickers show: every role holder still finds the colleague.
    "account user": {"colleague": (*ROLE_HOLDERS, "owner", "platform")},
    # A contact admin reads every directory and shares who reads its contacts; changing and removing one stay with
    # its integration's writers and platform admins, creating the row with platform admins.
    "directory": {
        "read": ("admin", "owner", "platform"),
        "share": ("admin", "owner", "platform"),
        "write": ("owner", "platform"),
        "delete": ("owner", "platform"),
        "create": ("platform",),
    },
}


def test_the_decision_table_per_actor(world: SimpleNamespace) -> None:
    """The whole decision table: each listed actor allowed, every other actor denied."""

    actors, rows = _actors(world), _rows(world)
    for name, actions in MATRIX.items():
        for action, allowed in actions.items():
            holders = sorted(label for label, actor in actors.items() if _allowed(rows[name], actor, action))
            assert holders == sorted(allowed), (name, action, holders)


def test_whoever_moves_a_partys_owner_column_also_writes_it() -> None:
    """On a person and an organization, ``write__owner`` sits inside ``write``.

    The record form is read-only for an actor whose projected ``permissions`` lack
    ``write``, so an owner move outside ``write`` would leave the owner field out of
    reach of the one actor allowed to move it. ``write__owner`` is the party's
    ``transfer`` (its owner, a contact admin, a platform admin), and the contact
    admin's role sits inside the contact manager's, which ``write`` admits. The
    decision table proves each cell against the schema; this pins how they relate.
    """

    for name in ("person", "organization", "account person"):
        assert set(MATRIX[name]["write__owner"]) <= set(MATRIX[name]["write"]), name


# The permissions the person and organization types project: the record form's verbs read them.
PROJECTED = ("delete", "merge_away", "share", "write")


def test_a_person_and_an_organization_project_what_the_table_says_each_actor_holds(world: SimpleNamespace) -> None:
    """Each actor's read of a person and an organization projects exactly what the decision table holds.

    The record form reads the projection: read-only without ``write``, Trash and
    Restore with ``delete``, Share with ``share``, "Merge into…" with ``merge_away``.
    A contact manager projects ``write`` but no ``merge_away``; a contact admin and
    the owner project all four. An identity reader reads the person and projects
    none of them, and an actor who reads no row gets none.
    """

    identity_reader = get_user_model().objects.create_user(username="role-identity-reader")
    with system_context(reason="tests.parties_roles.identity_reader"):
        for row in (world.person_party, Party.objects.get(pk=world.organization.pk)):
            _grant(row, "identity_reader", identity_reader)
    schema = GraphQLSchemas([SchemaAddon({"console": {
        key: tuple(parties_schema.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS
    }})]).build("console")
    query = """query($person: String!, $organization: String!, $account: String!) {
      person: people_by_pk(id: $person) { permissions }
      organization: organizations_by_pk(id: $organization) { permissions }
      account_person: people_by_pk(id: $account) { permissions }
    }"""
    variables = {"person": world.person.sqid, "organization": world.organization.sqid, "account": world.account.sqid}
    rows = {"person": "person", "organization": "organization", "account_person": "account person"}
    for label, actor in {**_actors(world), "identity reader": identity_reader}.items():
        data = result_data(execute_schema(schema, query, variables, user=actor))
        for field, name in rows.items():
            projected = data[field] and sorted(data[field]["permissions"])
            expected: list[str] | None
            if label == "identity reader":
                expected = [] if name != "account person" else None
            elif label in MATRIX[name]["read"]:
                expected = [permission for permission in PROJECTED if label in MATRIX[name][permission]]
            else:
                expected = None
            assert projected == expected, (label, name, projected)


def test_a_role_holder_sees_a_person_nobody_shared_with_them_and_their_pages(world: SimpleNamespace) -> None:
    """The unlinked person: no grant, no directory; each role reads them, their folder and their note."""

    w = world
    for role, actor in w.holders.items():
        assert Person.objects.with_actor(actor).filter(pk=w.unlinked.pk).exists(), role
        assert _scoped(w.unlinked, actor), role
        assert Page.objects.with_actor(actor).filter(pk__in=[w.folder.pk, w.note.pk]).count() == 2, role
        assert Vault.objects.with_actor(actor).filter(pk=w.vault.pk).exists(), role
    for actor in (w.nobody, w.reader, w.editor):
        assert not Person.objects.with_actor(actor).filter(pk=w.unlinked.pk).exists(), actor.username
        assert not Vault.objects.with_actor(actor).filter(pk=w.vault.pk).exists(), actor.username
    with actor_context(w.holders["contact_manager"]):
        MarkdownPage.objects.write_body(w.note, "Likes jazz and tea.")
    with actor_context(w.holders["contact_reader"]), pytest.raises(PermissionDenied):
        MarkdownPage.objects.write_body(w.note, "Likes nothing.")


def test_a_manager_keeps_people_separate_and_confirms_and_a_contact_admin_merges(world: SimpleNamespace) -> None:
    """The review verbs ride the party's write; a merge trashes the party merged away, so the roles leave it to the
    contact admin (parties/party#role_merge_away)."""

    w = world
    reader, manager, admin = (w.holders[role] for role in ROLES)
    with system_context(reason="tests.parties_roles.merge_seed"):
        survivor = Person.objects.create(display_name="Ada Example", created_by=w.owner)
        merged = Person.objects.create(display_name="Ada E.", created_by=w.owner)
        apart = Person.objects.create(display_name="Ada Other", created_by=w.owner)
    # Keeping two people separate is a statement on their pair: a manager makes it, a reader cannot.
    with actor_context(reader), pytest.raises(PermissionDenied):
        Party.same_as.for_pair(survivor, apart).with_actor(reader).dismiss_statement(aspect="same_as")
    with actor_context(manager):
        Party.same_as.for_pair(survivor, apart).with_actor(manager).dismiss_statement(aspect="same_as")
        # Confirming the person's name is a statement on the party, admitted by its write.
        Person.objects.get(pk=survivor.pk).confirm_statement(aspect="name", values={"given_name": "Ada"})
    with system_context(reason="tests.parties_roles.kept_separate"):
        assert Party.same_as.kept_separate(survivor, apart)
    with actor_context(manager), pytest.raises(PermissionDenied):
        Party.objects.get(pk=survivor.pk).merge(records=[merged.public_id])
    with system_context(reason="tests.parties_roles.merge_refused"):
        assert Party._base_manager.get(pk=merged.pk).merged_into_id is None
    with actor_context(admin):
        Party.objects.get(pk=survivor.pk).merge(records=[merged.public_id])
    with system_context(reason="tests.parties_roles.merge_readback"):
        retired = Party._base_manager.get(pk=merged.pk)
        assert retired.merged_into_id == survivor.pk and retired.is_trashed


def test_a_partyless_handle_is_out_of_every_roles_reach(world: SimpleNamespace) -> None:
    """A mailbox's sender or a calendar's attendee, no party's yet: the roles reach a handle through its party."""

    w = world
    with system_context(reason="tests.parties_roles.partyless"):
        handle = Handle.objects.create(platform="email", value="sender@example.com", created_by=w.outsider)
    assert handle.party_id is None
    for role, actor in w.holders.items():
        for action in ("read", "write", "delete"):
            assert not _allowed(handle, actor, action), (role, action)
        assert not Handle.objects.with_actor(actor).filter(party__isnull=True).exists(), role
    assert _allowed(handle, w.outsider)


def test_a_contact_admin_grants_and_revokes_a_directory_reader_and_a_manager_cannot(world: SimpleNamespace) -> None:
    """The directory's share, not its write: a contact admin manages who reads its contacts; a manager does not."""

    w = world
    admin, manager = w.holders["contact_admin"], w.holders["contact_manager"]
    grantee = get_user_model().objects.create_user(username="role-directory-grantee")
    with actor_context(admin):
        Directory.objects.with_actor(admin).get(pk=w.directory.pk).grant_record_access("contact_reader", grantee)
    assert _allowed(w.person, grantee) and not _allowed(w.person, grantee, "read_private")
    with actor_context(admin):
        Directory.objects.with_actor(admin).get(pk=w.directory.pk).revoke_record_access("contact_reader", grantee)
    assert not _allowed(w.person, grantee)
    with actor_context(manager), pytest.raises(PermissionDenied):
        Directory.objects.sudo(reason="tests.parties_roles.load").get(pk=w.directory.pk).with_actor(
            manager
        ).grant_record_access("contact_reader", grantee)


def test_a_merge_is_refused_to_whoever_does_not_write_both_parties(world: SimpleNamespace) -> None:
    w = world
    with system_context(reason="tests.parties_roles.merge_refusals"):
        survivor = Person.objects.create(display_name="Ada Example", created_by=w.owner)
        merged = Person.objects.create(display_name="Ada E.", created_by=w.owner)
    for actor in (w.holders["contact_reader"], w.reader, w.nobody):
        with actor_context(actor), pytest.raises((PermissionDenied, Person.DoesNotExist, Party.DoesNotExist)):
            Party.objects.with_actor(actor).get(pk=survivor.pk).merge(records=[merged.public_id])
    with system_context(reason="tests.parties_roles.merge_refusals.readback"):
        assert Party._base_manager.get(pk=merged.pk).merged_into_id is None


def test_a_contact_admin_grants_a_per_record_reader_and_a_manager_cannot(world: SimpleNamespace) -> None:
    """A per-record grant outlives its granter's role, so the roles lend sharing to the contact admin alone
    (parties/party#role_share)."""

    w = world
    admin, manager = w.holders["contact_admin"], w.holders["contact_manager"]
    grantee = get_user_model().objects.create_user(username="role-party-grantee")
    for model, pk in ((Party, w.unlinked.pk), (Handle, w.own_handle.pk)):
        with system_context(reason="tests.parties_roles.share_target"):
            row = model._base_manager.get(pk=pk)
        with actor_context(manager), pytest.raises(PermissionDenied):
            model.objects.with_actor(manager).get(pk=pk).grant_record_access("reader", grantee)
        assert not _allowed(row, grantee), model.__name__
        with actor_context(admin):
            model.objects.with_actor(admin).get(pk=pk).grant_record_access("reader", grantee)
        assert _allowed(row, grantee), model.__name__
        with actor_context(admin):
            model.objects.with_actor(admin).get(pk=pk).revoke_record_access("reader", grantee)
        assert not _allowed(row, grantee), model.__name__


def test_a_contact_admin_trashes_and_restores_a_persons_page_but_never_the_people_vault(world: SimpleNamespace) -> None:
    """Removing the vault would refuse every importer (``Vault.objects.for_resource``); its pages are the admin's."""

    w = world
    admin, manager = w.holders["contact_admin"], w.holders["contact_manager"]
    with actor_context(admin):
        page = Page.objects.with_actor(admin).get(pk=w.note.pk)
        page.require_access("delete")
        page.trash(reason="Duplicate note.")
        # The remover keeps reading a trashed page, to list and restore it; a manager no longer does.
        assert Page.objects.with_actor(admin).filter(pk=w.note.pk).exists()
        assert not Page.objects.with_actor(manager).filter(pk=w.note.pk).exists()
        Page.objects.with_actor(admin).get(pk=w.note.pk).restore()
        with pytest.raises(PermissionDenied):
            Vault.objects.with_actor(admin).get(pk=w.vault.pk).require_access("delete")
    with system_context(reason="tests.parties_roles.vault_readback"):
        assert Vault.objects.for_resource(Vault.PEOPLE).pk == w.vault.pk


def test_a_trashed_people_vault_lends_a_contact_admin_none_of_its_pages(world: SimpleNamespace) -> None:
    """Page removal through the role honours the vault's own trash; the vault's removers keep its pages."""

    w = world
    admin = w.holders["contact_admin"]
    assert _allowed(w.note, admin, "delete")
    with system_context(reason="tests.parties_roles.vault_trash"):
        Vault.objects.get(pk=w.vault.pk).trash(reason="Moving the people vault.")
    for action in ("read", "write", "delete"):
        assert not _allowed(w.note, admin, action), action
        assert _allowed(w.note, w.admin, action), action


def test_a_contact_manager_is_offered_no_batch_and_a_contact_admin_who_is_a_person_is(world: SimpleNamespace) -> None:
    """The batch gate is merge_away (and an active person): a manager is offered nothing it would be refused."""

    w = world
    manager, admin = w.holders["contact_manager"], w.holders["contact_admin"]
    with system_context(reason="tests.parties_roles.batch_seed"):
        older = Person.objects.create(display_name="Ada Example", created_by=w.owner)
        newer = Person.objects.create(display_name="Ada Example", created_by=w.owner)
    pair = [older.public_id, newer.public_id]
    assert Party.objects.batch_mergeable(manager, [older.pk, newer.pk]) == set()
    refused = Party.objects.merge_duplicates(actor=manager, sets=[pair])
    assert [str(row.outcome) for row in refused] == ["refused"]
    assert Party.objects.batch_mergeable(admin, [older.pk, newer.pk]) == {older.pk, newer.pk}
    merged = Party.objects.merge_duplicates(actor=admin, sets=[pair])
    assert [(str(row.outcome), row.survivor.pk) for row in merged] == [("merged", older.pk)]
