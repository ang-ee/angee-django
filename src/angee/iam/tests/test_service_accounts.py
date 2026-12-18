"""Spec: openspec iam-users (brick iam-13-service-accounts)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from rebac import system_context

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db


def sync(**kwargs: Any) -> Any:
    return User.objects.upsert_service_account(**kwargs)


def test_an_owner_gets_one_service_account_that_follows_its_name() -> None:
    created = sync(username="agent-agt_1", name="Helper")
    again = sync(username="agent-agt_1", name="Helper")
    sync(username="agent-agt_1", name="Research helper", user_id=created.pk)

    with system_context(reason="test check"):
        stored = User.objects.get(pk=created.pk)
    assert again.pk == created.pk
    assert User.objects.system_context(reason="test check").filter(kind="service").count() == 1
    assert (stored.kind, stored.audience, str(stored)) == ("service", "member", "Research helper")
    assert not stored.has_usable_password()


def test_a_deleted_owners_account_is_switched_off_and_kept() -> None:
    account = sync(username="agent-agt_2", name="Helper")

    with system_context(reason="test"):
        account.deactivate_service()
        stored = User.objects.get(pk=account.pk)
        person = User.objects.create_user("ana")

    assert stored.is_active is False
    with pytest.raises(ValidationError):
        person.deactivate_service()


def test_a_service_account_can_never_have_a_password() -> None:
    with pytest.raises(IntegrityError), transaction.atomic(), system_context(reason="test"):
        User.objects.create_user("bot", password="any-password", kind="service")
