"""Account reads stay row-scoped; the people picker admits readable members only."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rebac import (
    RelationshipTuple,
    SubjectRef,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.errors import SchemaError

from angee.base.changes import ModelChange
from angee.graphql.access import ChangeReadGate
from angee.graphql.data.metadata import readable_model_field_names
from angee.graphql.events import ChangePayload
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin, create_user
from angee.iam.testing.roster.fixtures import roster_manager as _manager
from angee.iam_integrate_oidc.testing import account_schema as _schema

User = get_user_model()
_FIELDS = "username email is_active is_staff last_login display_name"
_PEOPLE = "{ users(where: {directory: {_eq: true}}, limit: 100) { " + _FIELDS + " } }"
_OFFERED = "{ users(limit: 100) { " + _FIELDS + " } }"
_ACTIVE = "query($active: Boolean!) { users(where: {active: {_eq: $active}}, limit: 100) { username } }"
_CURRENT = "{ current_user { username email is_active } }"
_PERMITTED = 'query { current_user { permitted(refs: ["iam.User#read", "iam.User#read__email"]) } }'


def _person(username: str, **fields: Any) -> Any:
    """Create one person with an email and a recorded sign-in."""

    user = create_user(username, f"{username}@example.com", **fields)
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


def test_a_members_name_and_account_fields_are_not_public(db: None) -> None:
    viewer = _person("name-viewer")
    other = _person("name-other", first_name="Ada", last_name="Lovelace")
    assert not other.with_actor(viewer).has_access("read")
    assert not other.has_access("read__email")
    assert not User.objects.with_actor(viewer).filter(pk=other.pk).exists()


@pytest.mark.parametrize("audience", ["member", "guest"])
def test_audience_has_no_public_output(db, audience):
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
    payload = ChangePayload.from_change(
        ModelChange.from_instance(other, action="update", update_fields=("audience", "is_staff")),
        feed=User, readable_fields=readable,
    )
    event = ChangeReadGate(User, to_subject_ref(viewer)).filter(payload)
    assert event is None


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


def test_a_person_who_manages_no_one_lists_only_their_own_account(db: None) -> None:
    viewer = _person("list-viewer")
    _person("list-other")

    assert [row["username"] for row in _people(viewer)] == [viewer.username]
    assert _run(viewer, _ACTIVE, {"active": True})["users"] == [{"username": "list-viewer"}]
    assert _run(viewer, _ACTIVE, {"active": False})["users"] == []








@pytest.mark.parametrize("manager", ["platform-admin", "consumer-role"])
def test_people_managers_list_every_account_and_filter_by_activity(db: None, manager: str) -> None:
    del db
    if manager == "platform-admin":
        viewer = create_platform_admin("people-manager")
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
    assert _run(viewer, _PERMITTED)["current_user"]["permitted"] == ["iam.User#read", "iam.User#read__email"]




def test_user_identity_has_no_wildcard_grant(db: None) -> None:
    viewer = _person("wildcard-viewer")
    _person("wildcard-other")
    with pytest.raises(SchemaError, match="attribute-backed"):
        write_relationships([RelationshipTuple(
            resource=to_object_ref(viewer), relation="owner", subject=SubjectRef.of("auth/user", "*"),
        )])
    assert set(_offered(viewer)) == {"wildcard-viewer"}




