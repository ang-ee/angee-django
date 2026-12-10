"""Workflow-wide roles: an editor edits and creates any workflow, a runner reads and runs any workflow."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import system_context
from rebac.roles import grant as grant_role

from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.workflows import schema as workflow_schema
from angee.workflows.testing.drivers import load_workflow
from angee.workflows.testing.steps import document

pytestmark = pytest.mark.usefixtures("workflow_step_classes")

CREATE = 'mutation { insert_workflow_one(object: {key: "by_role", name: "By role"}) { key } }'


def _actions(user: Any, workflow: Any) -> set[str]:
    Workflow = apps.get_model("workflows", "Workflow")
    return {
        action for action in ("read", "comment", "write", "manage")
        if Workflow.objects.with_actor(user).with_action(action).filter(pk=workflow.pk).exists()
    }


def _creates(user: Any) -> bool:
    schema = addon_schema(workflow_schema.schemas, "console")
    result = execute_schema(schema, CREATE, {}, user=user)
    return not result.errors and result.data["insert_workflow_one"] is not None


def test_editor_and_runner_roles_cover_every_workflow(execution: Any) -> None:
    admin, _sent = execution
    with system_context(reason="test workflow role holders"):
        grant_role(actor=admin, role="angee/role:admin")
        editor = create_user("role_editor", audience="member")
        runner = create_user("role_runner", audience="member")
        outsider = create_user("role_outsider", audience="member")
        grant_role(actor=editor, role="workflows/role:editor")
        grant_role(actor=runner, role="workflows/role:runner")
    workflow = load_workflow(document("entry"), key="any_workflow", actor=admin)

    assert _actions(editor, workflow) == {"read", "comment", "write"}
    assert _actions(runner, workflow) == {"read", "comment"}
    assert _actions(outsider, workflow) == set()

    assert _creates(editor)
    assert not _creates(runner)
    assert not _creates(outsider)
