"""Spec: openspec iam-users (brick iam-12-shared-helpers)."""

from __future__ import annotations

from typing import Any

import pytest
import strawberry
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from rebac import system_context

from angee.graphql.testing.documents import execute_schema
from angee.iam.permissions import ADMIN_PERMISSION_CLASSES
from angee.iam.testing import create_platform_admin

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        return {
            "root": create_platform_admin("root", first_name="Root", last_name="Admin"),
            "ana": User.objects.create_user("ana", first_name="Ana"),
            "bob": User.objects.create_user("bob"),
        }


@strawberry.type
class Query:
    @strawberry.field(permission_classes=ADMIN_PERMISSION_CLASSES)
    def secret(self) -> str:
        return "for admins"


def test_admins_only_fields(people: dict[str, Any]) -> None:
    schema = strawberry.Schema(query=Query)

    answers = {
        who: execute_schema(schema, "{ secret }", user=user).data
        for who, user in (("root", people["root"]), ("ana", people["ana"]), ("nobody", AnonymousUser()))
    }

    assert answers == {"root": {"secret": "for admins"}, "ana": None, "nobody": None}
