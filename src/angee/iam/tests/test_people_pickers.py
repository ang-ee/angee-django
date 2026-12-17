"""Spec: openspec iam-graphql (brick iam-11b-people-pickers)."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import roles, system_context

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema

User = apps.get_model("iam", "User")
Group = apps.get_model("iam", "Group")

pytestmark = pytest.mark.django_db

COLLEAGUES = "query($limit: Int) { colleagues(limit: $limit) { username } }"
LABELS = "query($subjects: [String!]!) { iam_assignment_subject_labels(subjects: $subjects) { subject label } }"
# The assignee widget's query, as iam/web/src/documents.ts sends it.
ASSIGNEES = """query IamAssignmentSubjects($limit: Int = 500, $subjects: [String!]! = []) {
  iam_assignment_subject_labels(subjects: $subjects) { subject label }
  users(limit: $limit, order_by: [{ first_name: asc }, { last_name: asc }]) {
    id username first_name last_name email display_name is_active assignment_subject
  }
  users_aggregate { aggregate { count } }
  groups(limit: $limit, order_by: [{ name: asc }]) { id name assignment_subject }
  groups_aggregate { aggregate { count } }
}"""


@pytest.fixture
def console() -> Any:
    return addon_schema(iam_schema.schemas, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        found = {
            "root": User.objects.create_user("root", audience="member", first_name="Root"),
            "ana": User.objects.create_user("ana", audience="member", first_name="Ana"),
            "bob": User.objects.create_user("bob", audience="member", first_name="Bob"),
            "gus": User.objects.create_user("gus", audience="guest", first_name="Gus"),
        }
        User.objects.create_user("cat", audience="member", is_active=False)
        User.objects.create_user("bot", audience="member", kind="service")
        found["finance"] = Group.objects.create(name="Finance")
        roles.grant(actor=found["root"], role="angee/role:admin")
    return found


def colleagues(console: Any, user: Any, limit: int = 20) -> list[str]:
    rows = result_data(execute_schema(console, COLLEAGUES, {"limit": limit}, user=user))["colleagues"]
    return [row["username"] for row in rows]


def test_colleagues_are_active_members_you_may_read(console: Any, people: dict[str, Any]) -> None:
    assert colleagues(console, people["root"]) == ["ana", "bob", "root"]
    assert colleagues(console, people["root"], limit=1) == ["ana"]
    assert colleagues(console, people["ana"]) == ["ana"]
    assert colleagues(console, people["gus"]) == []


def test_saved_choices_are_named_only_when_readable(console: Any, people: dict[str, Any]) -> None:
    bob, finance = people["bob"], people["finance"]
    subjects = [f"auth/user:{bob.sqid}", f"auth/group:{finance.sqid}#member", "not-a-subject"]

    by_admin = execute_schema(console, LABELS, {"subjects": subjects}, user=people["root"])
    by_ana = execute_schema(console, LABELS, {"subjects": subjects}, user=people["ana"])

    assert result_data(by_admin)["iam_assignment_subject_labels"] == [
        {"subject": f"auth/user:{bob.sqid}", "label": "Bob"},
        {"subject": f"auth/group:{finance.sqid}#member", "label": "Finance"},
    ]
    assert result_data(by_ana)["iam_assignment_subject_labels"] == []


def test_the_assignee_widget_query_answers(console: Any, people: dict[str, Any]) -> None:
    data = result_data(execute_schema(console, ASSIGNEES, {}, user=people["root"]))

    assert data["users_aggregate"] == {"aggregate": {"count": 6}}
    assert [group["name"] for group in data["groups"]] == ["Finance"]
