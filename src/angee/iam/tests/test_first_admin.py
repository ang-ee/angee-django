"""Spec: openspec iam-users (brick iam-10b-first-admin)."""

from __future__ import annotations

import sys
from typing import Any

import pytest
from django.apps import apps
from django.core.management import CommandError
from django.core.management.base import OutputWrapper
from django_compose.provision import ProvisionContext
from rebac import roles, system_context

from angee.iam.models import admin_role
from angee.iam.testing import create_platform_admin

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def first_admin_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DJANGO_SUPERUSER_USERNAME", "root")
    monkeypatch.setenv("DJANGO_SUPERUSER_EMAIL", "root@example.com")
    monkeypatch.setenv("DJANGO_SUPERUSER_PASSWORD", "maple-Orbit-29-kettle")


def provision() -> None:
    context = ProvisionContext("default", OutputWrapper(sys.stdout), OutputWrapper(sys.stderr))
    apps.get_app_config("iam").compose_provision(context)


def account(username: str) -> Any:
    with system_context(reason="test check"):
        return User.objects.get(username=username)


def can_create_people(user: Any) -> bool:
    return User(username="new").with_actor(user).has_access("create")


def test_provision_creates_a_working_first_admin() -> None:
    provision()

    root = account("root")
    assert can_create_people(root)
    assert root.check_password("maple-Orbit-29-kettle")


def test_provision_never_brings_back_a_retired_admin() -> None:
    provision()
    with system_context(reason="test setup"):
        create_platform_admin("ana")
        roles.revoke(actor=account("root"), role=admin_role())
        User.objects.filter(username="root").update(is_active=False)

    provision()

    assert not account("root").is_active
    assert not can_create_people(account("root"))


def test_provision_promotes_nobody_who_already_exists() -> None:
    with system_context(reason="test setup"):
        root = User.objects.create_user("root")

    with pytest.raises(CommandError, match="already taken"):
        provision()

    assert not can_create_people(root)


def test_provision_creates_nobody_unless_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DJANGO_SUPERUSER_USERNAME")

    provision()

    with system_context(reason="test check"):
        assert not User.objects.exists()
