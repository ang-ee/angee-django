"""A graph calls one built-in assistant tool as the run's actor."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from fastmcp import FastMCP
from fastmcp.tools import Tool
from mcp.types import ToolAnnotations
from pydantic import BaseModel
from rebac import current_actor
from rebac.actors import to_subject_ref

from angee.iam.testing import create_user
from angee.mcp.graphql import ACTOR_EXECUTION_META
from angee.workflows.definition import DefinitionInvalid
from angee.workflows.states import RunStatus
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows_agents import tool_steps

StepRun = apps.get_model("workflows", "StepRun")

pytestmark = pytest.mark.django_db(transaction=True)


class Created(BaseModel):
    sqid: str
    title: str


class Echo(BaseModel):
    """Echo the result back as the consumer declares it."""

    sqid: str


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the live tool server with one actor-scoped write tool and one tool without the contract."""
    calls: dict[str, Any] = {}
    server = FastMCP("call tool fixtures")

    def create_note(vault: str, title: str) -> Created:
        calls["args"] = (vault, title)
        calls["actor"] = current_actor()
        return Created(sqid="pg_invented", title=title)

    def find_note(title: str) -> Created:
        calls["read"] = title
        return Created(sqid="pg_invented", title=title)

    def unscoped() -> str:
        return "no"

    server.add_tool(Tool.from_function(
        create_note, name="create_note",
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False), meta=ACTOR_EXECUTION_META,
    ))
    server.add_tool(Tool.from_function(
        find_note, name="find_note",
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False), meta=ACTOR_EXECUTION_META,
    ))
    server.add_tool(Tool.from_function(unscoped, name="unscoped"))
    monkeypatch.setattr(tool_steps, "mcp_server", lambda: server)
    return calls


def graph(tool: str) -> dict[str, Any]:
    return {
        "nodes": {
            "save": {
                "step": "call_tool",
                "config": {"tool": tool},
                "input": {"vault": {"value": "vault_invented"}, "title": {"from": "input", "path": ["title"]}},
            },
        },
        "results": [{"from": "save"}],
    }


def run_tool(actor: Any, tool: str) -> Any:
    workflow = load_workflow(graph(tool), key=f"test-call-tool-{tool}", actor=actor, subject_model="")
    return run_until(start_run(workflow, actor=actor, input={"title": "Morning one-pager"}))


def test_the_tool_runs_once_as_the_run_actor_with_bound_arguments(execution: Any, registry: dict[str, Any]) -> None:
    actor, _sent = execution

    run = run_tool(actor, "create_note")

    assert run.status == RunStatus.SUCCEEDED
    assert registry["args"] == ("vault_invented", "Morning one-pager")
    assert registry["actor"] == to_subject_ref(actor)
    row = StepRun.system_queryset().get(run=run, node_key="save")
    assert row.output == {"sqid": "pg_invented", "title": "Morning one-pager"}


def test_a_tool_without_the_actor_contract_is_refused_at_publication(
    execution: Any, registry: dict[str, Any],
) -> None:
    actor, _sent = execution

    with pytest.raises(DefinitionInvalid, match="cannot run in a workflow"):
        run_tool(actor, "unscoped")
    assert "args" not in registry


def test_a_binding_to_an_argument_the_tool_lacks_is_refused_at_publication(
    execution: Any, registry: dict[str, Any],
) -> None:
    actor, _sent = execution
    document = graph("create_note")
    document["nodes"]["save"]["input"]["folder"] = {"value": "pg_invented"}

    with pytest.raises(DefinitionInvalid, match="folder"):
        load_workflow(document, key="test-call-tool-unknown-argument", actor=actor, subject_model="")


def test_a_write_tool_is_refused_when_someone_other_than_the_publisher_runs_it(
    execution: Any, registry: dict[str, Any],
) -> None:
    publisher, _sent = execution
    starter = create_user("call-tool-starter")
    workflow = load_workflow(graph("create_note"), key="test-call-tool-delegated", actor=publisher, subject_model="")
    workflow.with_actor(publisher).grant_record_access("commenter", starter)

    run = run_until(start_run(workflow, actor=starter, input={"title": "Morning one-pager"}))

    assert run.status == RunStatus.FAILED
    assert "publisher" in (run.failure_reason or "")
    assert "args" not in registry


def test_a_read_tool_is_refused_when_someone_other_than_the_publisher_runs_it(
    execution: Any, registry: dict[str, Any],
) -> None:
    publisher, _sent = execution
    starter = create_user("call-tool-reader")
    document = {
        "nodes": {"find": {"step": "call_tool", "config": {"tool": "find_note"},
                           "input": {"title": {"from": "input", "path": ["title"]}}}},
        "results": [{"from": "find"}],
    }
    workflow = load_workflow(document, key="test-call-tool-delegated-read", actor=publisher, subject_model="")
    workflow.with_actor(publisher).grant_record_access("commenter", starter)

    run = run_until(start_run(workflow, actor=starter, input={"title": "Morning one-pager"}))

    assert run.status == RunStatus.FAILED
    assert "publisher" in (run.failure_reason or "")
    assert "read" not in registry
