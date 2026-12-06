"""Record contributions use the native optimized proposal schema."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from django.utils import timezone
from graphql import concat_ast, validate
from rebac import actor_context, system_context

from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import authored_documents, execute_schema, graphql_request, result_data
from angee.iam.testing import stable_user_factory as stable_user_factory


@pytest.mark.django_db
def test_active_round_and_authored_documents(stable_user_factory: Any) -> None:
    manager = stable_user_factory("manager")
    with system_context(reason="tests.proposals.record"):
        project = apps.get_model("projects", "Project").objects.create(title="Review", owner=manager)
        round = apps.get_model("proposals", "Round").objects.create(
            project=project, facilitator=manager, name="Review",
            call=apps.get_model("proposals", "Call").objects.create(name="Review", owner=manager),
            last_call_at=timezone.now() + timedelta(days=1),
            submission_deadline=timezone.now() + timedelta(days=2),
        )
    schema = GraphQLSchemas.from_discovery().build("console")
    path = Path(__file__).resolve().parents[1] / "web/src/documents.ts"
    assert validate(schema._schema, concat_ast(authored_documents(path))) == []
    with actor_context(manager):
        result = execute_schema(schema, """query($project: String!) {
          projects_by_pk(id: $project) {
            active_proposal_round { id can_open can_admit roster { user name track_status } }
          }
        }""", {"project": project.sqid}, request=graphql_request(manager))
    assert result_data(result)["projects_by_pk"]["active_proposal_round"]["id"] == round.sqid
