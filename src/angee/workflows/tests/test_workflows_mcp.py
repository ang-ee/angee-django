"""The six workflow assistant tools, compiled against the console bucket and run as their actor."""

from __future__ import annotations

import asyncio
import importlib
from typing import Any

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from rebac import actor_context

from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from angee.mcp.protocol import WRITTEN_RECORDS_META
from angee.mcp.resource_tools import register_resource_tools
from angee.mcp.tool_tags import RESOURCE_READER_TOOL_TAG
from angee.workflows.testing.drivers import load_workflow, run_until, start_run

workflows_schema = importlib.import_module("angee.workflows.schema")
workflows_mcp_tools = importlib.import_module("angee.workflows.mcp_tools")

pytestmark = pytest.mark.usefixtures("workflow_step_classes", "workflows_discovery")

ECHO = {"nodes": {"entry": {"step": "echo"}}, "results": [{"from": "entry"}]}
DENIED = "You do not have permission to perform this operation."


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


def _result(tools: dict[str, Any], name: str, arguments: dict[str, Any]) -> Any:
    return async_to_sync(tools[name].run)(arguments)


def _call(tools: dict[str, Any], name: str, arguments: dict[str, Any]) -> Any:
    return _result(tools, name, arguments).structured_content


def _steps(tools: dict[str, Any], workflow: str) -> list[dict[str, Any]]:
    """Every step type, paged as an assistant pages it."""
    steps: list[dict[str, Any]] = []
    while page := _call(tools, "list_step_types", {"sqid": workflow, "offset": len(steps), "limit": 50})["result"]:
        steps.extend(page)
    return steps


def _publish(workflow: str, revision: int, user: Any) -> None:
    """A person publishes in Studio: the same mutation, outside the tools."""
    schema = addon_schema(workflows_schema.schemas, "console")
    result_data(execute_schema(schema, "mutation($id: ID!, $revision: Int!) { "
                               "publish_workflow(id: $id, expected_revision: $revision) { number } }",
                               {"id": workflow, "revision": revision}, user=user))


def test_the_six_tools_compile_and_none_publishes() -> None:
    tools = _tools()
    assert set(tools) == {
        "create_workflow", "list_step_types", "read_workflow_draft", "edit_draft", "start_run", "explain_run",
    }
    assert {name for name, tool in tools.items() if not tool.annotations.readOnlyHint} == {
        "create_workflow", "edit_draft", "start_run",
    }
    assert "sqid" in tools["start_run"].parameters["properties"]
    for name in ("create_workflow", "read_workflow_draft"):
        assert "say so plainly" in tools[name].description


@pytest.mark.django_db(transaction=True)
def test_create_workflow_writes_an_unpublished_workflow_and_names_its_refusals(execution: Any) -> None:
    actor, _sent = execution
    tools = _tools()
    arguments = {"key": "finance_report", "name": "Finance report"}
    with actor_context(create_user("workflow-tool-outsider")), pytest.raises(ToolError, match=DENIED):
        _call(tools, "create_workflow", arguments)
    with actor_context(actor):
        created = _result(tools, "create_workflow", arguments)
        content = created.structured_content
        assert (content["key"], content["draft_revision"]) == ("finance_report", 0)
        assert created.meta[WRITTEN_RECORDS_META]["references"] == [
            {"model": "workflows.Workflow", "id": content["sqid"], "label": "Finance report", "operation": "created"}]
        assert _call(tools, "read_workflow_draft", {"sqid": content["sqid"]})["published"] is None
        with pytest.raises(ToolError, match="key"):
            _call(tools, "create_workflow", arguments)


@pytest.mark.django_db(transaction=True)
def test_every_listed_example_saves_as_a_draft_node(execution: Any) -> None:
    actor, _sent = execution
    workflow = load_workflow(ECHO, key="examples", actor=actor, publish=False)
    tools = _tools()
    with actor_context(actor):
        steps = _steps(tools, workflow.sqid)
        assert steps and all({"config_schema", "example", "outcomes"} <= set(step) for step in steps)
        for step in steps:
            revision = _call(tools, "read_workflow_draft", {"sqid": workflow.sqid})["draft_revision"]
            saved = _call(tools, "edit_draft", {"sqid": workflow.sqid, "draft": {"nodes": {"only": step["example"]}},
                                                "layout": {}, "expected_revision": revision})
            assert saved["ok"], (step["key"], saved["diagnostics"])


@pytest.mark.django_db(transaction=True)
def test_edit_draft_saves_with_issues_returns_a_blocked_save_and_refuses_a_stale_revision(execution: Any) -> None:
    actor, _sent = execution
    workflow = load_workflow(ECHO, key="assistant_edits", actor=actor)
    tools = _tools()
    with actor_context(actor):
        read = _call(tools, "read_workflow_draft", {"sqid": workflow.sqid})
        revision = read["draft_revision"]
        two_entries = {**read["draft"], "nodes": {**read["draft"]["nodes"], "after": {"step": "echo"}}}
        saved = _call(tools, "edit_draft", {"sqid": workflow.sqid, "draft": two_entries, "layout": {},
                                            "expected_revision": revision})
        assert (saved["ok"], saved["revision"]) == (True, revision + 1)
        assert saved["summary"].startswith(f"Saved revision {revision + 1}: 2 nodes, 1 result, ")
        assert saved["diagnostics"] and all(issue["message"] for issue in saved["diagnostics"])

        unknown = {"nodes": {"entry": {"step": "no_such_step"}}, "results": []}
        blocked = _call(tools, "edit_draft", {"sqid": workflow.sqid, "draft": unknown, "layout": {},
                                              "expected_revision": revision + 1})
        assert (blocked["ok"], blocked["revision"]) == (False, revision + 1)
        assert blocked["summary"].startswith("Not saved:")
        assert [(issue["code"], issue["path"][:2]) for issue in blocked["diagnostics"]] == [
            ("unknown_step", ["nodes", "entry"])]

        with pytest.raises(ToolError, match=f"its revision is now {revision + 1}. Read it again."):
            _call(tools, "edit_draft", {"sqid": workflow.sqid, "draft": two_entries, "layout": {},
                                        "expected_revision": revision})


@pytest.mark.django_db(transaction=True)
def test_start_run_starts_the_published_version_replays_its_key_and_refuses_in_band(execution: Any) -> None:
    actor, _sent = execution
    published = load_workflow(ECHO, key="assistant_starts", actor=actor)
    draft_only = load_workflow(ECHO, key="assistant_unpublished", actor=actor, publish=False)
    tools = _tools()
    arguments = {"sqid": published.sqid, "input": {"value": 1}, "request_key": "once"}
    with actor_context(create_user("workflow-start-outsider")):
        refused = _call(tools, "start_run", arguments)
        assert refused["ok"] is False and refused["message"]
    with actor_context(actor):
        started = _call(tools, "start_run", arguments)
        assert started["ok"] is True
        assert _call(tools, "start_run", arguments)["sqid"] == started["sqid"]
        unpublished = _call(tools, "start_run", {"sqid": draft_only.sqid, "input": {}, "request_key": "first"})
        assert (unpublished["ok"], unpublished["message"]) == (
            False, "A published version of this workflow is required.",
        )
    run = apps.get_model("workflows", "WorkflowRun").objects.with_actor(actor).get(sqid=started["sqid"])
    assert run.version.workflow_id == published.pk


@pytest.mark.django_db(transaction=True)
def test_explain_run_reads_each_step(execution: Any) -> None:
    actor, _sent = execution
    workflow = load_workflow(ECHO, key="assistant_explains", actor=actor)
    run = run_until(start_run(workflow, actor=actor, input={"value": 1}))
    with actor_context(actor):
        explained = _call(_tools(), "explain_run", {"sqid": run.sqid})
    assert explained["status"].lower() == "succeeded"
    assert [step["node_key"] for step in explained["step_runs"]] == ["entry"]


@pytest.mark.django_db(transaction=True)
def test_an_agent_goes_from_request_to_run_with_the_six_tools(execution: Any) -> None:
    """list_step_types → create_workflow → edit_draft → a person publishes → start_run → explain_run."""
    actor, _sent = execution
    tools = _tools()
    with actor_context(actor):
        created = _call(tools, "create_workflow", {"key": "agent_built", "name": "Agent built"})
        every = _steps(tools, created["sqid"])
        found = _call(tools, "list_step_types", {"sqid": created["sqid"], "search": "ECHO", "limit": 50})["result"]
        assert "echo" in {step["key"] for step in found} and len(found) < len(every)
        echo = next(step for step in found if step["key"] == "echo")
        draft = {"nodes": {"entry": echo["example"]}, "results": [{"from": "entry"}]}
        saved = _call(tools, "edit_draft", {"sqid": created["sqid"], "draft": draft, "layout": {},
                                            "expected_revision": created["draft_revision"]})
        assert saved["ok"] and saved["diagnostics"] == []

    _publish(created["sqid"], saved["revision"], actor)

    with actor_context(actor):
        started = _call(tools, "start_run", {"sqid": created["sqid"], "input": {"value": 1}, "request_key": "run"})
        assert started["ok"] is True
    run_until(apps.get_model("workflows", "WorkflowRun").objects.with_actor(actor).get(sqid=started["sqid"]))
    with actor_context(actor):
        explained = _call(tools, "explain_run", {"sqid": started["sqid"]})
    assert explained["status"].lower() == "succeeded"
    assert [(step["node_key"], step["status"].lower()) for step in explained["step_runs"]] == [("entry", "succeeded")]


def test_the_draft_reader_sits_beside_the_generated_workflow_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The generated ``read_workflow`` stays the catalogue's reader; ``read_workflow_draft`` adds the draft."""
    from fastmcp.server.providers.local_provider import local_provider

    warnings: list[str] = []
    monkeypatch.setattr(local_provider.logger, "warning", lambda message, *args, **kwargs: warnings.append(message))
    server = FastMCP(name="test-workflows-readers")
    register_resource_tools(server)
    workflows_mcp_tools.register(server)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    assert not [message for message in warnings if "already exists" in message]
    assert "say so plainly" in tools["read_workflow_draft"].description
    assert RESOURCE_READER_TOOL_TAG not in tools["read_workflow_draft"].tags
    assert RESOURCE_READER_TOOL_TAG in tools["read_workflow"].tags
    assert RESOURCE_READER_TOOL_TAG in tools["query_workflow"].tags
    catalogue = async_to_sync(tools["list_resources"].run)({}).structured_content["resources"]
    assert next(entry for entry in catalogue if entry["name"] == "workflow")["read_tool"] == "read_workflow"
