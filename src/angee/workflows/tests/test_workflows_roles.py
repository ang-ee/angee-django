"""Workflow-wide roles: an editor edits and creates any workflow, a runner reads and runs any workflow."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from rebac import ObjectRef, backend, system_context, to_subject_ref
from rebac.checks import check_universal_admin_in_roles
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


def test_a_role_holder_reads_only_the_runs_they_started(execution: Any) -> None:
    """Workflow-wide roles open workflows, not other users' runs: their output, errors and page bodies."""
    from angee.workflows.testing.drivers import run_until, start_run

    admin, _sent = execution
    with system_context(reason="test workflow role holders"):
        runner = create_user("runs_runner", audience="member")
        editor = create_user("runs_editor", audience="member")
        grant_role(actor=runner, role="workflows/role:runner")
        grant_role(actor=editor, role="workflows/role:editor")
    workflow = load_workflow(document("entry"), key="runs_of_others", actor=admin)
    WorkflowRun = apps.get_model("workflows", "WorkflowRun")
    theirs = run_until(start_run(workflow, actor=admin, input={}))
    mine = run_until(start_run(workflow, actor=runner, input={}))

    assert set(WorkflowRun.objects.with_actor(runner).values_list("pk", flat=True)) == {mine.pk}
    assert not WorkflowRun.objects.with_actor(editor).filter(pk=theirs.pk).exists()
    assert WorkflowRun.objects.with_actor(admin).filter(pk__in=[theirs.pk, mine.pk]).count() == 2


def test_the_universal_admin_holds_both_workflow_roles(execution: Any) -> None:
    """The install grants link ``angee/role:admin#member`` into both roles, so ``rebac.W004`` stays quiet."""
    del execution
    Resource = apps.get_model("resources", "Resource")
    Resource.objects.load_addons([apps.get_app_config("workflows")], tiers=[Resource.Tier.INSTALL])
    with system_context(reason="test workflow role holders"):
        universal = create_user("role_universal_admin", audience="member")
        grant_role(actor=universal, role="angee/role:admin")
        outsider = create_user("role_universal_outsider", audience="member")

    def holds(user: Any) -> list[bool]:
        return [
            backend().check_access(
                subject=to_subject_ref(user), action="member", resource=ObjectRef("workflows/role", role),
            ).allowed
            for role in ("editor", "runner")
        ]

    assert holds(universal) == [True, True]
    assert holds(outsider) == [False, False]
    assert [issue for issue in check_universal_admin_in_roles() if "workflows/role" in issue.msg] == []


def test_the_editor_role_writes_but_never_publishes(execution: Any) -> None:
    """``publish`` is the workflow's own editors and managers; the workflow-wide editor role only writes."""
    admin, _sent = execution
    Workflow = apps.get_model("workflows", "Workflow")
    with system_context(reason="test workflow role holders"):
        role_editor = create_user("publish_role_editor", audience="member")
        grant_role(actor=role_editor, role="workflows/role:editor")
        own_editor = create_user("publish_own_editor", audience="member")
    workflow = load_workflow(document("entry"), key="who_publishes", actor=admin)
    workflow.with_actor(admin).grant_record_access("editor", own_editor)

    def can(user: Any, action: str) -> bool:
        return Workflow.objects.with_actor(user).with_action(action).filter(pk=workflow.pk).exists()

    assert (can(role_editor, "write"), can(role_editor, "publish")) == (True, False)
    assert (can(own_editor, "write"), can(own_editor, "publish")) == (True, True)
