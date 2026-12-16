"""Spec: openspec iam-users (brick iam-02-user-minimal)."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context
from rebac.errors import MissingActorError

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db


def test_iam_user_is_the_site_user_model() -> None:
    assert get_user_model() is User


def test_create_user_and_superuser_through_the_manager() -> None:
    with system_context(reason="test"):
        user = User.objects.create_user("ana", "ana@example.com", "secret")
        root = User.objects.create_superuser("root", "root@example.com", "secret")

    assert user.check_password("secret")
    assert (user.is_staff, user.is_superuser) == (False, False)
    assert (root.is_staff, root.is_superuser) == (True, True)


def test_manager_still_needs_an_actor() -> None:
    with pytest.raises(MissingActorError):
        User.objects.count()


def test_public_id_has_prefix() -> None:
    with system_context(reason="test"):
        user = User.objects.create_user("ana")

    assert user.sqid.startswith("usr_")
