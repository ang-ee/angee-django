"""Actors holding the example extension roles."""

from typing import Any

from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import ObjectRef, RelationshipTuple, SubjectRef, system_context, write_relationships


def roster_manager(username: str) -> Any:
    """Return a person holding the extension example's roster-backed manager role."""

    group_model = apps.get_model("spaces", "Group")
    membership_model = apps.get_model("spaces", "Membership")
    person_model = apps.get_model("parties", "Person")
    actor = get_user_model().objects.create_user(username, f"{username}@example.com")
    with system_context(reason="test.account.manager"):
        group = group_model.objects.create(name=f"Managers {username}", slug=f"managers-{username}")
        membership = membership_model.objects.create(
            group=group, party=person_model.objects.for_user(actor), role=membership_model.MembershipRole.OWNER,
        )
        membership.confirm()
    write_relationships([
        RelationshipTuple(
            resource=ObjectRef("extcontrib/role", "manager"),
            relation="team",
            subject=SubjectRef.of("spaces/group", str(group.pk)),
        ),
    ])
    return actor
