"""Groups: admins manage them, members see them, and a group can hold a role."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_admin_manages_a_group_that_only_its_members_see(project: Path) -> None:
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from rebac import ObjectRef, PermissionDenied, RelationshipTuple, to_subject_ref, write_relationships

    Group = apps.get_model("iam", "Group")
    users = get_user_model().objects
    admin, member, outsider = (users.create_user(name) for name in ("ada", "max", "zoe"))
    write_relationships(
        [RelationshipTuple(resource=ObjectRef("angee/role", "admin"), relation="member", subject=to_subject_ref(admin))]
    )

    team = Group.objects.with_actor(admin).create(name="Team")
    team.add_member(member)

    assert list(Group.objects.with_actor(member)) == [team]
    assert list(Group.objects.with_actor(outsider)) == []
    with pytest.raises(PermissionDenied):
        Group.objects.with_actor(member).get().add_member(outsider)

    team.remove_member(member)
    assert list(Group.objects.with_actor(member)) == []


def test_a_group_holding_the_admin_role_makes_its_members_admins(project: Path) -> None:
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from rebac import ObjectRef, RelationshipTuple, sudo, to_subject_ref, write_relationships

    Group = apps.get_model("iam", "Group")
    Note = apps.get_model("notes", "Note")
    users = get_user_model().objects
    author, operator = users.create_user("ann"), users.create_user("oli")
    note = Note.objects.with_actor(author).create(title="Private")
    assert list(Note.objects.with_actor(operator)) == []

    with sudo(reason="test setup: seed the operators group"):
        operators = Group.objects.create(name="Operators")
        operators.add_member(operator)
    write_relationships(
        [
            RelationshipTuple(
                resource=ObjectRef("angee/role", "admin"), relation="member", subject=to_subject_ref(operators)
            )
        ]
    )

    assert list(Note.objects.with_actor(operator)) == [note]
