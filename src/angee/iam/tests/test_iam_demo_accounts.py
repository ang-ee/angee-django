"""IAM's demo accounts are identified by the resource ledger, never by an existing account's username."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context

from angee.iam.permissions import is_platform_admin
from angee.resources.exceptions import ResourceLoadError

Resource = apps.get_model("resources", "Resource")


def _load_iam_demo() -> None:
    Resource.objects.load_addons((apps.get_app_config("iam"),), tiers=[Resource.Tier.DEMO], allow_non_dev=True)


@pytest.mark.django_db
@pytest.mark.parametrize(("username", "email"), [
    ("admin", "account@example.test"),
    ("someone", "admin@example.com"),
])
def test_iam_demo_rejects_unrelated_accounts(username: str, email: str) -> None:
    with system_context(reason="test existing account"):
        account = get_user_model().objects.create_user(username, email=email, password="existing-demo-test-password")

    with pytest.raises(ResourceLoadError, match=r"010_iam\.user\.yaml"):
        _load_iam_demo()

    with system_context(reason="test demo collision rollback"):
        account.refresh_from_db()
        assert account.username == username
        assert account.email == email
        assert account.check_password("existing-demo-test-password")
        assert not account.is_staff
        assert not account.is_superuser
        assert not Resource.objects.filter(source_addon="angee.iam").exists()


@pytest.mark.django_db
def test_iam_demo_keeps_a_recorded_accounts_edits_on_upgrade() -> None:
    _load_iam_demo()

    with system_context(reason="test editing the seeded account"):
        account = Resource.objects.resolve("iam.user_admin", model=get_user_model())
        account.username = "renamed-demo-user"
        account.email = "renamed-demo-user@example.test"
        account.is_active = False
        account.is_staff = False
        account.is_superuser = False
        account.set_password("edited-demo-test-password")
        account.save()
        # A previously recorded seed must be re-applied once after the declaration changes.
        Resource.objects.filter(source_addon="angee.iam", xref="user_admin").update(content_hash="released")

    _load_iam_demo()

    with system_context(reason="test demo upgrade"):
        assert Resource.objects.resolve("iam.user_admin", model=get_user_model()).pk == account.pk
        account.refresh_from_db()
        assert account.username == "renamed-demo-user"
        assert account.email == "renamed-demo-user@example.test"
        assert not account.is_active
        assert not account.is_staff
        assert not account.is_superuser
        assert account.check_password("edited-demo-test-password")


@pytest.mark.django_db
@pytest.mark.parametrize("queryset_delete", [False, True])
def test_deleted_demo_account_cannot_grant_admin_to_a_reused_pk(queryset_delete: bool) -> None:
    user = get_user_model()
    _load_iam_demo()

    with system_context(reason="test demo account deletion"):
        account = Resource.objects.resolve("iam.user_admin", model=user)
        assert is_platform_admin(account)
        pk = account.pk
        entry = Resource.objects.get(source_addon="angee.iam", xref="user_admin")
        metadata = entry.source_path, entry.content_hash, entry.loaded_at
        if queryset_delete:
            user.objects.filter(pk=pk).delete()
        else:
            account.delete()

        entry.refresh_from_db()
        assert entry.target_id == ""
        assert (entry.source_path, entry.content_hash, entry.loaded_at) == metadata
        replacement = user(pk=pk, username="unrelated-user", email="unrelated@example.test")
        replacement.set_password("replacement-test-password")
        replacement.save(force_insert=True)
        assert not is_platform_admin(replacement)

    _load_iam_demo()

    with system_context(reason="test demo re-creation"):
        admin = Resource.objects.resolve("iam.user_admin", model=user)
        assert admin.pk != pk
        assert is_platform_admin(admin)
        replacement.refresh_from_db()
        assert replacement.username == "unrelated-user"
        assert replacement.check_password("replacement-test-password")
        assert not is_platform_admin(replacement)
