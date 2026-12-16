"""Spec: openspec iam-permissions (brick iam-03-permissions)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import memberships, roles, system_context

Group = apps.get_model("iam", "Group")
User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        ana = User.objects.create_user("ana", "ana@example.com")
        bob = User.objects.create_user("bob", "bob@example.com")
        root = User.objects.create_user("root", "root@example.com")
        finance = Group.objects.create(name="Finance")
        memberships.grant(subject=ana, container=finance)
        roles.grant(actor=root, role="angee/role:admin")
    return {"ana": ana, "bob": bob, "root": root, "finance": finance}


def can(actor: Any, action: str, row: Any) -> bool:
    return row.with_actor(actor).has_access(action)


def test_members_read_a_group_and_outsiders_do_not(people: dict[str, Any]) -> None:
    finance = people["finance"]

    assert can(people["ana"], "read", finance)
    assert not can(people["bob"], "read", finance)


def test_only_admins_create_change_and_delete_groups(people: dict[str, Any]) -> None:
    finance = people["finance"]
    new_group = Group(name="Sales")

    assert can(people["root"], "create", new_group)
    assert can(people["root"], "write", finance)
    assert can(people["root"], "delete", finance)
    assert not can(people["ana"], "create", new_group)
    assert not can(people["ana"], "write", finance)
    assert not can(people["ana"], "delete", finance)


def test_email_is_visible_to_self_and_admins_only(people: dict[str, Any]) -> None:
    ana, bob, root = people["ana"], people["bob"], people["root"]

    assert can(ana, "read__email", ana)
    assert not can(ana, "read__email", bob)
    assert can(root, "read__email", bob)
