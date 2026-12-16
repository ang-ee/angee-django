"""Spec: openspec iam-users, kind and audience (brick iam-07-kind-audience)."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.db import IntegrityError, transaction
from rebac import ObjectRef, system_context, to_subject_ref
from rebac import backend as rebac_backend

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db

MEMBERS = ObjectRef("iam/audience", "member")


def is_workspace_member(user: object) -> bool:
    return rebac_backend().check_access(subject=to_subject_ref(user), resource=MEMBERS, action="member").allowed


def test_new_users_are_guest_people() -> None:
    with system_context(reason="test"):
        ana = User.objects.create_user("ana")

    assert (ana.kind, ana.audience, ana.is_person) == ("person", "guest", True)


def test_active_people_skips_service_users_and_inactive_people() -> None:
    with system_context(reason="test"):
        User.objects.create_user("ana")
        User.objects.create_user("bot", kind="service")
        User.objects.create_user("gone", is_active=False)

        assert list(User.objects.active_people().values_list("username", flat=True)) == ["ana"]


def test_only_active_members_are_workspace_members() -> None:
    with system_context(reason="test"):
        member = User.objects.create_user("ana", audience="member")
        guest = User.objects.create_user("gus")
        former = User.objects.create_user("old", audience="member", is_active=False)

    assert is_workspace_member(member)
    assert not is_workspace_member(guest)
    assert not is_workspace_member(former)


def test_a_superuser_cannot_be_a_guest() -> None:
    with system_context(reason="test"), pytest.raises(IntegrityError), transaction.atomic():
        User.objects.create_superuser("root", audience="guest")
