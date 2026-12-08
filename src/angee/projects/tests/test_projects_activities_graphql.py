"""Activities have record-local and own-row lists, never an unrestricted collection."""

from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from graphql import concat_ast, validate
from rebac import actor_context, system_context

from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import authored_documents, execute_schema, graphql_request, result_data
from angee.iam.testing import stable_user_factory as stable_user_factory

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("activity_catalog")]


def test_activity_surface_and_own_rows(stable_user_factory: Any) -> None:
    owner, other = stable_user_factory("owner"), stable_user_factory("other")
    with system_context(reason="tests.activity.graphql"):
        record = apps.get_model("projects", "Project").objects.create(title="Record", owner=owner)
    with actor_context(owner):
        row = apps.get_model("projects", "Activity").objects.schedule(record, title="Follow up")
    for bucket in ("console", "public"):
        schema = GraphQLSchemas.from_discovery().build(bucket)
        queries = schema._schema.query_type.fields
        assert "record_activities" in queries and "my_activities" in queries
        assert "activities" not in queries and "record_tasks" not in queries
        for actor, expected in ((owner, [str(row.sqid)]), (other, [])):
            with actor_context(actor):
                result = execute_schema(
                    schema, "query { my_activities { id title } }", {}, request=graphql_request(actor),
                )
            assert [value["id"] for value in result_data(result)["my_activities"]] == expected
    schema = GraphQLSchemas.from_discovery().build("console")
    path = Path(__file__).resolve().parents[1] / "web/src/documents.ts"
    assert validate(schema._schema, concat_ast(authored_documents(path))) == []
