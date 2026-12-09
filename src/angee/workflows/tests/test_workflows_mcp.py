"""The workflow assistant tools, compiled against the console bucket and run as their actor."""

from __future__ import annotations

import asyncio
import importlib
from typing import Any

import pytest
from asgiref.sync import async_to_sync
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from rebac import actor_context

from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from django.apps import apps
from angee.workflows.testing.drivers import load_workflow, run_until, start_run

workflows_schema = importlib.import_module("angee.workflows.schema")
workflows_mcp_tools = importlib.import_module("angee.workflows.mcp_tools")

pytestmark = pytest.mark.usefixtures("workflow_step_classes", "workflows_discovery")

ECHO = {"nodes": {"entry": {"step": "echo"}}, "results": [{"from": "entry"}]}


@pytest.fixture
def workflows_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compile the tools against the workflows console bucket alone."""
    parts = {key: tuple(workflows_schema.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS}
    schemas = GraphQLSchemas([SchemaAddon({"console": parts})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))


def _tools() -> dict[str, Any]:
    server = FastMCP(name="test-workflows")
    workflows_mcp_tools.register(server)
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


def _call(tools: dict[str, Any], name: str, arguments: dict[str, Any]) -> Any:
    return async_to_sync(tools[name].run)(arguments).structured_content


def test_the_tools_compile_and_none_publishes() -> None:
    tools = _tools()
    assert set(tools) == {
        "create_workflow", "list_step_types", "read_workflow", "edit_draft", "start_run", "explain_run",
    }
    assert {name for name, tool in tools.items() if not tool.annotations.readOnlyHint} == {
        "create_workflow", "edit_draft", "start_run",
    }


def test_the_workflow_reads_tell_the_assistant_to_check_the_fit() -> None:
    tools = _tools()
    for name in ("create_workflow", "read_workflow"):
        assert "say so plainly" in tools[name].description


@pytest.mark.django_db(transaction=True)
def test_an_assistant_creates_an_unpublished_workflow_that_refuses_a_start(execution: Any) -> None:
    actor, _sent = execution
    tools = _tools()
    arguments = {"key": "assistant_made", "name": "Assistant made", "description": "From chat."}
    with actor_context(create_user("workflow-tool-outsider")):
        with pytest.raises(ToolError, match="permission"):
            _call(tools, "create_workflow", arguments)
    with actor_context(actor):
        created = _call(tools, "create_workflow", arguments)
        assert (created["key"], created["name"]) == ("assistant_made", "Assistant made")
        with pytest.raises(ToolError, match="published version"):
            _call(tools, "start_run", {"workflow_id": created["sqid"], "input": {}, "request_key": "first"})


@pytest.mark.django_db(transaction=True)
def test_an_assistant_starts_a_published_run_as_itself(execution: Any) -> None:
    actor, _sent = execution
    workflow = load_workflow(ECHO, key="assistant_starts", actor=actor)
    tools = _tools()
    arguments = {"workflow_id": workflow.sqid, "input": {"value": 1}, "request_key": "once"}
    with actor_context(create_user("workflow-start-outsider")):
        with pytest.raises(ToolError):
            _call(tools, "start_run", arguments)
    with actor_context(actor):
        started = _call(tools, "start_run", arguments)
        assert started["ok"] is True
        assert _call(tools, "start_run", arguments)["sqid"] == started["sqid"]
    run = apps.get_model("workflows", "WorkflowRun").objects.with_actor(actor).get(sqid=started["sqid"])
    assert run.version.workflow_id == workflow.pk


@pytest.mark.django_db(transaction=True)
def test_an_assistant_edits_a_draft_against_its_revision_and_reads_a_run(execution: Any) -> None:
    actor, _sent = execution
    workflow = load_workflow(ECHO, key="assistant-edits", actor=actor)
    tools = _tools()
    with actor_context(actor):
        read = _call(tools, "read_workflow", {"sqid": workflow.sqid})
        types = _call(tools, "list_step_types", {"sqid": workflow.sqid})
        assert "echo" in {choice["key"] for choice in types["result"]}

        draft = {**read["draft"], "nodes": {**read["draft"]["nodes"], "after": {"step": "echo"}}}
        saved = _call(tools, "edit_draft", {
            "sqid": workflow.sqid, "draft": draft, "layout": read["layout"] or {},
            "expected_revision": read["draft_revision"],
        })
        assert saved["revision"] == read["draft_revision"] + 1
        assert saved["diagnostics"]  # two entry nodes: saved, with the issue to fix before publishing

        with pytest.raises(ToolError, match="revision is now"):
            _call(tools, "edit_draft", {
                "sqid": workflow.sqid, "draft": draft, "layout": {}, "expected_revision": read["draft_revision"],
            })

    run = run_until(start_run(workflow, actor=actor, input={"value": 1}))
    with actor_context(actor):
        explained = _call(tools, "explain_run", {"sqid": run.sqid})
    assert explained["status"] == "SUCCEEDED" or explained["status"] == "succeeded"
    assert [step["node_key"] for step in explained["step_runs"]] == ["entry"]
