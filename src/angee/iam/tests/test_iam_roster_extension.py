"""Account authority contributed by the real test-roster addon extension."""

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    check_new,
    system_context,
    to_subject_ref,
    write_relationships,
)
from rebac.models import active_relationship_model
from rebac.resources import model_resource_type

from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_user
from angee.iam_integrate_oidc.testing import account_schema as _schema

User = get_user_model()
Group = apps.get_model("spaces", "Group")
Membership = apps.get_model("spaces", "Membership")
Person = apps.get_model("parties", "Person")
CREATE = """mutation($object: users_insert_input!) {
  insert_users_one(object: $object) { id username email is_staff is_active }
}"""
ISSUE = "mutation($id: ID!) { issue_user_password(id: $id) { password } }"


@pytest.mark.parametrize("role,permitted", [("moderator", True), ("member", False)])
def test_const_manager_role_tracks_create_without_admin_account_actions(db, role, permitted):
    actor = create_user("roster-actor", password=None)
    target = create_user("target", password=None)
    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Account managers", slug="account-managers")
        person = Person.objects.for_user(actor)
        membership = Membership.objects.create(group=group, party=person, role=role)
        membership.confirm()
    write_relationships(
        [
            RelationshipTuple(
                resource=ObjectRef("extcontrib/role", "manager"),
                relation="team",
                subject=SubjectRef.of("spaces/group", str(group.pk)),
            ),
        ]
    )
    resource_type = model_resource_type(User)
    assert resource_type is not None
    with actor_context(actor):
        verdict = check_new(subject=to_subject_ref(actor), action="create", resource_type=resource_type)
        assert verdict.allowed is permitted
        assert not target.with_actor(actor).has_access("manage")
        assert not target.has_access("manage")
    assert User.objects.viewable_people(actor) == []
    schema = _schema("console")
    assert result_data(execute_schema(schema, "{ viewable_people { username } }", user=actor))["viewable_people"] == []
    created = execute_schema(schema, CREATE, {"object": {"username": "by-roster"}}, user=actor)
    issued = execute_schema(schema, ISSUE, {"id": target.public_id}, user=actor)
    assert bool(created.errors) is not permitted
    assert issued.errors
    assert not User._base_manager.get(pk=target.pk).has_usable_password()
    if permitted:
        assert Person._base_manager.filter(user__username="by-roster").count() == 1
    assert not active_relationship_model().objects.filter(resource_type="extcontrib/role", relation="member").exists()
    with system_context(reason="fixtures.load"):
        membership.role = Membership.MembershipRole.MEMBER
        membership.save(update_fields=["role"])
    assert not check_new(subject=to_subject_ref(actor), action="create", resource_type=resource_type).allowed
    assert not target.with_actor(actor).has_access("manage")
