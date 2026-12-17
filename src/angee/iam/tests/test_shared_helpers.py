"""Spec: openspec iam-users (brick iam-12-shared-helpers)."""

from __future__ import annotations

from typing import Any

import pytest
import strawberry
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from rebac import actor_context, roles, system_context

from angee.graphql.testing.documents import execute_schema
from angee.iam.permissions import ADMIN_PERMISSION_CLASSES

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        found = {
            "root": User.objects.create_user("root", first_name="Root", last_name="Admin", audience="member"),
            "ana": User.objects.create_user("ana", first_name="Ana"),
            "bob": User.objects.create_user("bob"),
        }
        roles.grant(actor=found["root"], role="angee/role:admin")
    return found


def test_labels_name_anyone_in_one_query(people: dict[str, Any], django_assert_num_queries: Any) -> None:
    root, ana, bob = people["root"], people["ana"], people["bob"]

    # One read of the users, plus the audit row rebac writes for every use of system access.
    with actor_context(ana), django_assert_num_queries(2):
        labels = User.objects.labels([root.pk, bob.pk, None, 999999])

    assert labels == {root.pk: "Root Admin", bob.pk: "bob"}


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
