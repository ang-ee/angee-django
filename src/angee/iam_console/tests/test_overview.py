"""Spec: openspec iam-console (part C3, overview, schema and relationships)."""

from __future__ import annotations

from typing import Any

import pytest
from rebac import system_context

from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema
from angee.iam.testing import create_platform_admin, create_user
from angee.iam_console import schema as console_schema

pytestmark = pytest.mark.django_db

OVERVIEW = "{ iam_overview { user_count role_count grant_count namespaces { namespace role_count grant_count } } }"
SCHEMA = "{ rebac_schema { resource_type relations { name } permissions { name expression } } }"
TUPLES = "{ rebac_relationships { resource_type resource_id relation subject_type } }"


@pytest.fixture
def console() -> Any:
    return addon_schema({**iam_schema.schemas, **console_schema.schemas}, "console")


@pytest.fixture
def people() -> dict[str, Any]:
    with system_context(reason="test setup"):
        return {"root": create_platform_admin("root"), "ana": create_user("ana")}


def run(console: Any, query: str, user: Any) -> Any:
    return execute_schema(console, query, user=user)


def test_the_overview_counts_people_roles_and_grants(console: Any, people: dict[str, Any]) -> None:
    overview = run(console, OVERVIEW, people["root"]).data["iam_overview"]

    assert (overview["user_count"], overview["grant_count"]) == (2, 1)
    assert {"namespace": "angee", "role_count": 1, "grant_count": 1} in overview["namespaces"]


def test_the_schema_shows_each_rule_as_written(console: Any, people: dict[str, Any]) -> None:
    types = {row["resource_type"]: row for row in run(console, SCHEMA, people["root"]).data["rebac_schema"]}

    assert {"name": "manage", "expression": "admin -> holder"} in types["auth/user"]["permissions"]


def test_the_relationship_list_shows_stored_tuples(console: Any, people: dict[str, Any]) -> None:
    rows = run(console, TUPLES, people["root"]).data["rebac_relationships"]
    admin_grant = {
        "resource_type": "angee/role",
        "resource_id": "admin",
        "relation": "member",
        "subject_type": "auth/user",
    }

    assert admin_grant in rows


def test_members_see_none_of_it(console: Any, people: dict[str, Any]) -> None:
    ana = people["ana"]

    assert run(console, TUPLES, ana).data["rebac_relationships"] == []
    for query in (OVERVIEW, SCHEMA):
        assert run(console, query, ana).errors[0].extensions["code"] == "PERMISSION_DENIED"
