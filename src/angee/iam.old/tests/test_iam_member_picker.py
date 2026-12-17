"""Membership bounds the picker; record references use identity-only redaction."""

from typing import Any

import pytest
from django.contrib.auth import get_user_model

from angee.base.models.identity import RecordRef
from angee.graphql.relations import RecordPointerType
from angee.iam.testing import create_platform_admin
from angee.iam.testing import stable_user_factory as stable_user_factory

pytestmark = pytest.mark.django_db


def test_picker_excludes_guests_services_and_inactive_members(stable_user_factory: Any) -> None:
    User = get_user_model()
    admin = create_platform_admin("picker-admin")
    member = stable_user_factory("member")
    guest = stable_user_factory("guest", audience="guest")
    stable_user_factory("inactive", is_active=False)
    stable_user_factory("service", kind="service")
    assert {row.pk for row in User.objects.visible_people(admin)} == {admin.pk, member.pk}
    assert not User.objects.colleagues(guest).exists()
    assert User.objects.visible_people(guest) == []
    assert User.objects.visible_people(None) == []
    assert {row.pk for row in User.objects.filter(pk=member.pk).colleagues(admin)} == {member.pk}


def test_unreadable_person_reference_contains_only_identity(stable_user_factory: Any) -> None:
    member, guest = stable_user_factory("member"), stable_user_factory("guest", audience="guest")
    row = RecordPointerType.identity_only_row(type(member), member.pk, actor=guest)
    assert row.username is row.first_name is row.last_name is row.email is None
    assert RecordRef.format_label(member._meta.label, member.public_id) == f"{member._meta.label} {member.public_id}"
