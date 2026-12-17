"""Spec: openspec iam-users (brick iam-14-guest-roles)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import roles, system_context

User = apps.get_model("iam", "User")
Group = apps.get_model("iam", "Group")

pytestmark = pytest.mark.django_db


def can(actor: Any, action: str, row: Any) -> bool:
    return row.with_actor(actor).has_access(action)


def test_a_guest_holding_the_admin_role_gets_no_power() -> None:
    with system_context(reason="test"):
        admin = User.objects.create_user("root", audience="member")
        guest = User.objects.create_user("gus", audience="guest")
        roles.grant(actor=admin, role="angee/role:admin")
        roles.grant(actor=guest, role="angee/role:admin")

    assert (admin.is_admin, guest.is_admin) == (True, False)
    assert can(admin, "create", Group(name="Sales"))
    assert not can(guest, "create", Group(name="Sales"))


def test_a_guest_in_an_admin_group_gets_no_power() -> None:
    with system_context(reason="test"):
        guest = User.objects.create_user("gus", audience="guest")
        admins = Group.objects.create(name="Admins")
        admins.members.add(guest)
        roles.grant(actor=admins, role="angee/role:admin")

    assert not guest.is_admin


def test_making_an_admin_a_guest_removes_the_power_until_they_are_a_member_again() -> None:
    with system_context(reason="test"):
        ana = User.objects.create_user("ana", audience="member")
        roles.grant(actor=ana, role="angee/role:admin")
        User.objects.filter(pk=ana.pk).update(audience="guest")
    assert not ana.is_admin

    with system_context(reason="test"):
        User.objects.filter(pk=ana.pk).update(audience="member")
    assert ana.is_admin
