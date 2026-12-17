"""Spec: openspec iam-groups, members (brick iam-05-group-members)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from rebac import roles, system_context

Group = apps.get_model("iam", "Group")
User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        ana = User.objects.create_user("ana")
        bob = User.objects.create_user("bob", audience="member")
        finance = Group.objects.create(name="Finance")
        finance.members.add(ana)
    return {"ana": ana, "bob": bob, "finance": finance}


def can(actor: Any, action: str, row: Any) -> bool:
    return row.with_actor(actor).has_access(action)


def test_removed_members_lose_access(people: dict[str, Any]) -> None:
    ana, finance = people["ana"], people["finance"]
    assert can(ana, "read", finance)

    with system_context(reason="test"):
        # A fresh row: with_actor() above pinned Ana onto `finance`.
        Group.objects.get(pk=finance.pk).members.remove(ana)

    assert not can(ana, "read", finance)


def test_only_group_writers_change_members(people: dict[str, Any]) -> None:
    ana, bob = people["ana"], people["bob"]

    with system_context(reason="test"):
        finance = Group.objects.get(name="Finance")
    with pytest.raises(PermissionDenied):
        finance.with_actor(ana).members.add(bob)

    with system_context(reason="test"):
        assert not finance.members.filter(pk=bob.pk).exists()


def test_a_group_in_a_role_gives_its_members_the_role(people: dict[str, Any]) -> None:
    bob = people["bob"]
    with system_context(reason="test"):
        admins = Group.objects.create(name="Admins")
        admins.members.add(bob)
        roles.grant(actor=admins, role="angee/role:admin")

    assert can(bob, "create", Group(name="Sales"))
