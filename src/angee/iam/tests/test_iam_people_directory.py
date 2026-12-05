"""The people directory's read scope.

Everyone signed in reads a person's name wherever a record embeds the account.
The restricted fields (sign-in name, email, last sign-in, staff and active
state, preferences) are field gates for people managers and the person. People
managers — platform admins, named directory readers and the roles a consumer
unions into ``auth/user#list`` — list every account; anyone else lists no one
and is offered their colleagues in pickers.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.backends.local import mark_relationships_changed
from rebac.models import active_relationship_model
from rebac.testing import assert_decisions

from angee.base.testing.permissions import seat_cells
from angee.graphql.access import ChangeReadGate
from angee.graphql.data.metadata import readable_model_field_names
from angee.graphql.events import ChangePayload
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_platform_admin
from angee.iam.testing.roster.fixtures import roster_manager as _manager
from angee.iam_integrate_oidc.testing import account_schema as _schema
from angee.knowledge.testing import vault_for

Group = apps.get_model("iam", "Group")
Page = apps.get_model("knowledge", "Page")
TrackedRecord = apps.get_model("chatterdemo", "TrackedRecordParent")
User = get_user_model()
knowledge_schema = importlib.import_module("angee.knowledge.schema")
_DIRECTORY = ObjectRef("iam/directory", "main")
_FIELDS = "username email is_active is_staff last_login display_name"
_PEOPLE = "{ users(where: {directory: {_eq: true}}, limit: 100) { " + _FIELDS + " } }"
_OFFERED = "{ users(limit: 100) { " + _FIELDS + " } }"
_ACTIVE = "query($active: Boolean!) { users(where: {active: {_eq: $active}}, limit: 100) { username } }"
_COLLEAGUES = "{ colleagues(limit: 100) { display_name } }"
_CURRENT = "{ current_user { username email is_active } }"
_PERMITTED = 'query { current_user { permitted(refs: ["iam.User#list", "iam.User#read__email"]) } }'
_WITHHELD = {"username": None, "email": None, "is_active": None, "is_staff": None, "last_login": None}


def _person(username: str, **fields: Any) -> Any:
    """Create one person with an email and a recorded sign-in."""

    user = User.objects.create_user(username, f"{username}@example.com", **fields)
    with system_context(reason="test.directory.sign_in"):
        User.objects.filter(pk=user.pk).update(last_login=timezone.now())
    return user


def _run(viewer: Any, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    return result_data(execute_schema(_schema("console"), query, variables, user=viewer))


def _people(viewer: Any) -> list[dict[str, Any]]:
    """The managed people list as IAM's users page asks for it."""

    return list(_run(viewer, _PEOPLE)["users"])


def _offered(viewer: Any) -> dict[str, dict[str, Any]]:
    """The users a relation picker offers ``viewer``, by display name."""

    return {row["display_name"]: row for row in _run(viewer, _OFFERED)["users"]}


def _colleagues(viewer: Any) -> set[str]:
    return {row["display_name"] for row in _run(viewer, _COLLEAGUES)["colleagues"]}


def test_everyone_signed_in_reads_a_name_but_not_the_restricted_fields(db: None) -> None:
    viewer = _person("name-viewer")
    other = _person("name-other", first_name="Ada", last_name="Lovelace")

    with actor_context(viewer):
        assert other.with_actor(viewer).has_access("read")
        assert not other.with_actor(viewer).has_access("read__email")
        seen = User.objects.with_actor(viewer).get(pk=other.pk)
    assert (seen.first_name, seen.last_name) == ("Ada", "Lovelace")
    assert (seen.username, seen.email, seen.is_active, seen.is_staff, seen.last_login, seen.preferences) == (
        None, None, None, None, None, None,
    )


@pytest.mark.parametrize("audience", ["member", "guest"])
def test_audience_has_no_public_output_in_r1(db, audience):
    viewer = _person(f"audience-viewer-{audience}", audience=audience)
    _person("audience-other", audience="member")
    # Neither a list nor an embedded UserType can select the column, in any bucket.
    for bucket in ("console", "public"):
        schema = _schema(bucket)
        result = execute_schema(schema, "{ users { audience } }", user=viewer)
        assert result.errors
        assert any("Cannot query field" in error.message for error in result.errors), result.errors
        if bucket == "console":
            assert any("Cannot query field 'audience'" in error.message for error in result.errors), result.errors
        sdl = str(schema)
        if "type UserType " in sdl:
            user_type = sdl.split("type UserType ", 1)[1].split("}", 1)[0]
            assert "audience" not in user_type
    resource = next(resource for resource in _schema("console").angee_resources if resource.model_label == "iam.User")
    readable = readable_model_field_names(resource)
    assert "audience" not in readable
    other = User._base_manager.get(username="audience-other")
    payload = ChangePayload.from_instance(
        other, action="update", update_fields=("audience", "is_staff"), readable_fields=readable,
    )
    event = ChangeReadGate(User, to_subject_ref(viewer)).filter(payload)
    assert event is not None
    assert "audience" not in (event.changed_values or {})
    assert "is_staff" not in (event.changed_values or {})


def test_a_person_reads_their_own_restricted_fields(db: None) -> None:
    viewer = _person("own-viewer")

    own = User.objects.with_actor(viewer).get(pk=viewer.pk)
    assert (own.username, own.email, own.is_active) == ("own-viewer", "own-viewer@example.com", True)
    assert own.last_login is not None
    assert result_data(execute_schema(_schema("console"), _CURRENT, user=viewer))["current_user"] == {
        "username": "own-viewer", "email": "own-viewer@example.com", "is_active": True,
    }
    assert _offered(viewer)["own-viewer"]["email"] == "own-viewer@example.com"
    # The person reads their own fields, which makes no people manager at type level.
    assert _run(viewer, _PERMITTED)["current_user"]["permitted"] == []


def test_a_person_who_manages_no_one_lists_nobody_without_an_error(db: None) -> None:
    viewer = _person("list-viewer")
    _person("list-other")

    assert _people(viewer) == []
    assert _run(viewer, _ACTIVE, {"active": True})["users"] == [{"username": "list-viewer"}]
    assert _run(viewer, _ACTIVE, {"active": False})["users"] == []


def test_a_record_embeds_a_name_for_a_reader_who_manages_no_one(db: None) -> None:
    reader = _person("record-reader")
    author = _person("record-author", first_name="Grace", last_name="Hopper")
    vault = vault_for(reader)
    with actor_context(reader):
        page = Page.objects.create_in(vault, title="Shared reading")
    with system_context(reason="test.directory.author"):
        Page.objects.filter(pk=page.pk).update(created_by=author, updated_by=author)

    rows = result_data(execute_schema(
        addon_schema(knowledge_schema.schemas, "public"), "{ pages { created_by created_by_label } }", user=reader,
    ))["pages"]

    assert rows == [{"created_by": author.public_id, "created_by_label": "Grace Hopper"}]


def test_pickers_offer_a_non_manager_their_colleagues(db: None) -> None:
    del db
    viewer = _person("picker-viewer", first_name="Viewer")
    follower = _person("picker-follower", first_name="Follower")
    former = _person("picker-former", first_name="Former")
    _person("picker-stranger", first_name="Stranger")
    with actor_context(viewer):
        ticket = TrackedRecord.objects.create(title="Shared record")
    with system_context(reason="test.directory.followers"):
        # An ungated record lends its chatter nothing and nobody owns it: the viewer reads it through a grant.
        ticket.message_thread().grant_reader(user=viewer)
        for person in (follower, former):
            ticket.message_subscribe(user=person)
        User.objects.filter(pk=former.pk).update(is_active=False)

    # Their own account and the active people following a record they read.
    assert _colleagues(viewer) == {"Viewer", "Follower"}
    offered = _offered(viewer)
    assert set(offered) == {"Viewer", "Follower"}
    assert offered["Follower"] == {**_WITHHELD, "display_name": "Follower"}
    # Still no directory, and no probing a colleague's restricted fields by search.
    assert _people(viewer) == []
    assert User.objects.visible_people(viewer, search="picker-follower") == []
    assert [person.first_name for person in User.objects.visible_people(viewer, search="Follow")] == ["Follower"]


def test_a_non_manager_reads_no_restricted_field_of_a_colleague_or_service_account(db: None) -> None:
    """Through every path a non-manager reaches people by, others' restricted fields read null."""

    del db
    viewer = _person("leak-viewer", first_name="Viewer")
    colleague = _person("leak-colleague", first_name="Colleague")
    service = User.objects.create_user("workflow-leak", kind="service", first_name="Workflow")
    with actor_context(viewer):
        ticket = TrackedRecord.objects.create(title="Shared record")
    with system_context(reason="test.directory.followers"):
        ticket.message_thread().grant_reader(user=viewer)
        for person in (colleague, service):
            ticket.message_subscribe(user=person)

    gated = "display_name username email is_active is_staff last_login"
    through_users = {
        row["display_name"]: row for row in _run(viewer, "{ users(limit: 100) { " + gated + " } }")["users"]
    }
    through_colleagues = {
        row["display_name"]: row for row in _run(viewer, "{ colleagues(limit: 100) { " + gated + " } }")["colleagues"]
    }
    for path, rows in (("users", through_users), ("colleagues", through_colleagues)):
        # Service accounts are offered in access pickers (``users``), never among active people.
        assert {"Colleague", "Workflow"} <= set(rows) if path == "users" else "Colleague" in rows, (path, set(rows))
        for name, row in rows.items():
            if name == "Viewer":
                assert row["username"] == "leak-viewer", path
                continue
            assert {key: row[key] for key in _WITHHELD} == _WITHHELD, (path, name)


@pytest.mark.parametrize("manager", ["platform-admin", "directory-reader", "consumer-role"])
def test_people_managers_list_every_account_and_filter_by_activity(db: None, manager: str) -> None:
    del db
    if manager == "platform-admin":
        viewer = create_platform_admin("people-manager")
    elif manager == "directory-reader":
        viewer = _person("people-manager")
        write_relationships([RelationshipTuple(resource=_DIRECTORY, relation="reader", subject=to_subject_ref(viewer))])
    else:
        viewer = _manager("people-manager")
    _person("person-active")
    _person("person-former", is_active=False)

    rows = {row["username"]: row for row in _people(viewer)}

    assert {"people-manager", "person-active", "person-former"} <= set(rows)
    assert rows["person-active"]["email"] == "person-active@example.com"
    assert rows["person-active"]["last_login"] is not None
    assert rows["person-former"]["is_active"] is False
    active = {row["username"] for row in _run(viewer, _ACTIVE, {"active": True})["users"]}
    former = {row["username"] for row in _run(viewer, _ACTIVE, {"active": False})["users"]}
    assert {"person-active", "people-manager"} <= active and "person-former" not in active
    assert former == {"person-former"}
    assert "person-active" in {person.username for person in User.objects.visible_people(viewer, search="active")}
    assert _run(viewer, _PERMITTED)["current_user"]["permitted"] == ["iam.User#list", "iam.User#read__email"]


def test_one_account_named_in_the_directory_is_listed_with_its_fields(db: None) -> None:
    viewer = _person("account-reader")
    named = _person("named-account")
    _person("unnamed-account")
    write_relationships([
        RelationshipTuple(resource=to_object_ref(named), relation="directory_reader", subject=to_subject_ref(viewer)),
    ])

    assert [(row["username"], row["email"]) for row in _people(viewer)] == [
        ("named-account", "named-account@example.com"),
    ]
    # One account does not make a people manager at type level.
    assert _run(viewer, _PERMITTED)["current_user"]["permitted"] == []


def test_the_directory_is_never_everyones(db: None) -> None:
    viewer = _person("wildcard-viewer")
    _person("wildcard-other")
    everyone = SubjectRef.of("auth/user", "*")

    for resource, relation in ((_DIRECTORY, "reader"), (to_object_ref(viewer), "directory_reader")):
        with pytest.raises(ValueError, match="not allowed"):
            write_relationships([RelationshipTuple(resource=resource, relation=relation, subject=everyone)])

    # A wildcard reader stored before this schema admits no one.
    active_relationship_model().objects.create(
        resource_type="iam/directory", resource_id="main", relation="reader",
        subject_type="auth/user", subject_id="*",
    )
    mark_relationships_changed()
    assert _people(viewer) == []
    assert set(_offered(viewer)) == {"wildcard-viewer"}


def test_disclosed_audiences_reach_only_the_accounts_their_sites_reach(db: None) -> None:
    """Who is active or staff is disclosed only within an actor's reach; outside it, protection holds."""

    del db
    viewer = _person("audience-viewer")
    stranger = _person("audience-stranger")
    staff = _person("audience-staff", is_staff=True)
    admin = create_platform_admin("audience-admin")
    pks = (viewer.pk, stranger.pk, staff.pk)

    def disclosed(actor: Any, action: str) -> set[Any]:
        return set(User.objects.with_actor(actor).with_action(action).filter(pk__in=pks).values_list("pk", flat=True))

    def protected(actor: Any) -> set[Any]:
        with system_context(reason="test.directory.protection"):
            matched = User.objects.filter(pk__in=pks).filter(User.objects.protection_condition(actor))
            return set(matched.values_list("pk", flat=True))

    # A member reaches only their own account in pickers, and no account action or preview,
    # so every account counts as protected from them.
    assert disclosed(viewer, "active_account") == {viewer.pk}
    assert disclosed(viewer, "nonstaff_account") == set()
    assert protected(viewer) == set(pks)
    # An administrator previews and acts on every account; only staff is protected.
    assert disclosed(admin, "active_account") == set(pks)
    assert disclosed(admin, "nonstaff_account") == {viewer.pk, stranger.pk}
    assert protected(admin) == {staff.pk}


def test_the_policy_decides_every_iam_permission(db: None) -> None:
    """One world, every IAM permission with an allow and a deny: accounts, groups, audiences and roles."""

    seats = {name: _person(f"iam-policy-{name}") for name in (
        "target", "directory-reader", "named-reader", "group-member", "outsider",
    )}
    seats.update(
        staff=_person("iam-policy-staff", is_staff=True),
        inactive=_person("iam-policy-inactive", is_active=False),
        admin=create_platform_admin("iam-policy-admin"),
        anonymous=AnonymousUser(),
    )
    target = seats["target"]
    with system_context(reason="test.iam.policy.world"):
        group = Group.objects.create(name="Policy group")
        group.add_member(str(SubjectRef(to_object_ref(seats["group-member"]))))
        write_relationships([
            RelationshipTuple(_DIRECTORY, "reader", to_subject_ref(seats["directory-reader"])),
            RelationshipTuple(to_object_ref(target), "directory_reader", to_subject_ref(seats["named-reader"])),
        ])
    account_actions = (
        "write", "delete", "issue_password", "reset_password", "set_active", "rename", "administer",
        *(f"write__{field}" for field in (
            "username", "email", "password", "kind", "is_active", "is_staff", "is_superuser", "preferences",
            "date_joined", "last_login",
        )),
    )
    restricted = ("username", "email", "last_login", "is_active", "is_staff", "preferences")
    cells = seat_cells(
        seats.__getitem__,
        # auth/user
        (target, "create", "admin", "outsider"),
        (target, "view_as", "admin", "directory-reader"),
        (target, "read", "outsider", "anonymous"),
        (target, "list", "directory-reader named-reader admin", "outsider target"),
        (target, "colleague", "target directory-reader", "outsider"),
        (target, "active_account", "directory-reader admin", "outsider"),
        (seats["inactive"], "active_account", "", "directory-reader admin"),
        (target, "nonstaff_account", "admin", "outsider"),
        (seats["staff"], "nonstaff_account", "", "admin"),
        (target, "read_private", "target named-reader", "outsider"),
        *((target, f"read__{field}", "target", "outsider") for field in restricted),
        *((target, action, "admin", "directory-reader target") for action in account_actions),
        # audiences, protected accounts, groups and roles
        (ObjectRef("iam/audience", "active"), "disclosed", "outsider", "anonymous"),
        (ObjectRef("iam/protected", "main"), "member", "admin", "outsider"),
        (group, "create", "admin", "group-member"),
        (group, "read", "group-member admin", "outsider"),
        (group, "write", "admin", "group-member"),
        (group, "delete", "admin", "group-member"),
        (ObjectRef("angee/role", "admin"), "effective_member", "admin", "outsider"),
    )
    assert_decisions(checks=cells)
