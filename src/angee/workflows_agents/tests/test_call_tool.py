"""A graph calls one built-in assistant tool as the run's actor."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import strawberry
import strawberry_django
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from fastmcp import FastMCP
from fastmcp.tools import Tool
from fastmcp.tools.tool import ToolResult
from mcp.types import ToolAnnotations
from pydantic import BaseModel
from rebac import current_actor, system_context
from rebac.actors import to_subject_ref

from angee.agents import models as agent_models
from angee.graphql.node import AngeeNode
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon
from angee.iam.testing import create_user
from angee.mcp import checks
from angee.mcp import graphql as mcp_graphql
from angee.mcp import server as mcp_server
from angee.mcp.graphql import ACTOR_EXECUTION_META
from angee.mcp.protocol import SOURCE_LABEL_MAX_CHARS, WRITTEN_RECORDS_META
from angee.mcp.testing.tools import lose_commit_acknowledgement
from angee.provenance.timeline import what_happened
from angee.workflows.definition import DefinitionInvalid
from angee.workflows.states import RunStatus
from angee.workflows.steps import STEP_OUTPUT_MAX_BYTES
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows_agents import tool_steps

StepRun = apps.get_model("workflows", "StepRun")

pytestmark = pytest.mark.django_db(transaction=True)


@strawberry.type
class Query:
    ready: bool = True


@strawberry.type
class Note:
    id: strawberry.ID
    title: str


@strawberry_django.type(apps.get_model("workflows", "Workflow"))
class WrittenWorkflow(AngeeNode):
    description: strawberry.auto


class Created(BaseModel):
    sqid: str
    title: str


class Echo(BaseModel):
    """Echo the result back as the consumer declares it."""

    sqid: str


def serve(monkeypatch: pytest.MonkeyPatch, server: FastMCP) -> None:
    """Serve ``server`` as the built-in registry and mirror it into the tool catalogue the gate reads."""
    monkeypatch.setattr(agent_models, "mcp_server", lambda: server)
    with system_context(reason="tests.call_tool catalogue"):
        apps.get_model("agents", "MCPTool").objects.sync_builtin()


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the live tool server with one actor-scoped write tool and one tool without the contract."""
    calls: dict[str, Any] = {}
    server = FastMCP("call tool fixtures")

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def create_note(self, vault: str, title: str) -> Note | None:
            calls["args"] = (vault, title)
            calls["actor"] = current_actor()
            ContentType.objects.create(app_label="tool_fixture", model="note")
            if calls.get("failure") == "sent":
                lose_commit_acknowledgement(monkeypatch)
            if calls.get("failure") == "callback":

                def fail():
                    raise ValueError("callback failed")

                transaction.on_commit(fail)
            if calls.get("failure") == "empty":
                return None
            if calls.get("failure") == "large":
                title = "x" * STEP_OUTPUT_MAX_BYTES
            return Note(id=strawberry.ID("pg_invented"), title=title)

        @strawberry.mutation
        def create_written(self, vault: str, title: str) -> WrittenWorkflow:
            workflow = calls["workflow"]
            workflow.description = title
            workflow.save(update_fields=["description"])
            return workflow

    schemas = GraphQLSchemas([schema_addon({"public": {"query": (Query,), "mutation": (Mutation,)}})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    mcp_graphql.register_graphql_tools(
        server,
        [
            mcp_graphql.GraphQLTool(
                name="create_note",
                operation="create_note",
                description="Create note.",
                fields=("sqid", "title"),
                args=("vault", "title"),
            ),
            mcp_graphql.GraphQLTool(
                name="create_written",
                operation="create_written",
                description="Record change.",
                fields=("sqid", "description"),
                args=("vault", "title"),
                source_label="description",
                writes="changed",
            ),
        ],
    )

    def find_note(title: str) -> Created:
        calls["read"] = title
        return Created(sqid="pg_invented", title=title)

    def unscoped() -> str:
        return "no"

    server.add_tool(Tool.from_function(
        find_note, name="find_note",
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False), meta=ACTOR_EXECUTION_META,
    ))
    server.add_tool(Tool.from_function(unscoped, name="unscoped"))
    serve(monkeypatch, server)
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
    return run_until(start_run(workflow, actor=actor, input={"title": "Weekly summary"}))


def test_the_tool_runs_once_as_the_run_actor_with_bound_arguments(execution: Any, registry: dict[str, Any]) -> None:
    actor, _sent = execution

    run = run_tool(actor, "create_note")

    assert run.status == RunStatus.SUCCEEDED
    assert registry["args"] == ("vault_invented", "Weekly summary")
    assert registry["actor"] == to_subject_ref(actor)
    row = StepRun.system_queryset().get(run=run, node_key="save")
    assert row.output == {"sqid": "pg_invented", "title": "Weekly summary"}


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

    run = run_until(start_run(workflow, actor=starter, input={"title": "Weekly summary"}))

    assert run.status == RunStatus.FAILED
    assert "publisher" in (run.failure_reason or "")
    assert "args" not in registry


def test_the_step_is_grouped_under_its_addons_readable_name() -> None:
    assert tool_steps.CallTool.choice().category == "Agents"


def test_records_the_tool_says_it_wrote_become_run_records(execution, registry):
    actor, _sent = execution
    workflow = load_workflow(graph("create_written"), key="test-call-tool-written", actor=actor, subject_model="")
    registry["workflow"] = workflow
    original = workflow.description

    run = run_until(start_run(workflow, actor=actor, input={"title": "Weekly summary"}))

    assert run.status == RunStatus.SUCCEEDED, run.failure_reason
    records = apps.get_model("workflows", "StepRecord").system_queryset().filter(run=run)
    assert [(row.operation, row.label, row.record_public_id) for row in records] == [
        ("changed", "Weekly summary", workflow.sqid),
    ]
    with system_context(reason="test.workflow.attribution"):
        change = workflow.history.filter(description="Weekly summary").latest().changeset
        assert change.origin == run
        assert (change.state, change.outcome) == ("closed", "success")
        assert what_happened(change.action, change.activity) == "Changed by a workflow"
        change.revert()
        workflow.refresh_from_db()
        assert workflow.description == original


@pytest.mark.parametrize(
    ("title", "label"),
    [("", ""), ("x" * (SOURCE_LABEL_MAX_CHARS + 1), "x" * SOURCE_LABEL_MAX_CHARS)],
    ids=["blank", "long"],
)
def test_a_written_record_keeps_the_label_the_tool_published(execution, registry, title, label):
    """A blank label stays empty, so readers show the record's own name; a long one is cut to the published cap."""
    actor, _sent = execution
    workflow = load_workflow(
        graph("create_written"), key="test-call-tool-written-label", actor=actor, subject_model="",
    )
    registry["workflow"] = workflow

    run = run_until(start_run(workflow, actor=actor, input={"title": title}))

    assert run.status == RunStatus.SUCCEEDED, run.failure_reason
    records = apps.get_model("workflows", "StepRecord").system_queryset().filter(run=run)
    assert [(row.operation, row.label, row.record_public_id) for row in records] == [
        ("changed", label, workflow.sqid),
    ]


def test_unreadable_written_references_do_not_become_run_records(execution):
    ctx = SimpleNamespace(actor=execution[0], record=Mock())
    hidden = {"model": "workflows.Workflow", "id": "wfl_unknown", "label": "Hidden", "operation": "created"}
    tool_steps.CallTool._record_written(ctx, {WRITTEN_RECORDS_META: {"references": [hidden]}})
    ctx.record.assert_not_called()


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

    run = run_until(start_run(workflow, actor=starter, input={"title": "Weekly summary"}))

    assert run.status == RunStatus.FAILED
    assert "publisher" in (run.failure_reason or "")
    assert "read" not in registry


@pytest.mark.parametrize("change", [{"enabled": False}, {"requires_approval": True}])
def test_a_tool_the_catalogue_disables_or_holds_for_approval_is_refused(
    execution: Any, registry: dict[str, Any], change: dict[str, bool],
) -> None:
    """``call_tool`` passes the assistant's own tool gate, at publication and when the step runs."""
    actor, _sent = execution
    workflow = load_workflow(graph("create_note"), key="test-call-tool-gate", actor=actor, subject_model="")
    # The catalogue's own write scope: an operator's catalogue edit, as the console makes it.
    tools = apps.get_model("agents", "MCPTool").objects.system_context(reason="agents.builtin_tools.sync")
    tools.filter(name="create_note").update(**change)

    run = run_until(start_run(workflow, actor=actor, input={"title": "Weekly summary"}))
    assert run.status == RunStatus.FAILED
    assert "without approval" in (run.failure_reason or "")
    assert "args" not in registry
    with pytest.raises(DefinitionInvalid, match="without approval"):
        load_workflow(graph("create_note"), key="test-call-tool-gate-again", actor=actor, subject_model="")


def test_a_binding_reads_through_a_nullable_nested_output(execution: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A GraphQL tool's nullable object lists null among its types, so a later binding still reads its fields."""
    actor, _sent = execution
    server = FastMCP("nullable fixtures")
    kept: dict[str, Any] = {}

    def make_page(title: str) -> ToolResult:
        return ToolResult(structured_content={"markdown": {"body": f"# {title}"}})

    def keep(value: Any) -> Echo:
        kept["value"] = value
        return Echo(sqid="kept")

    server.add_tool(Tool.from_function(
        make_page, name="make_page", output_schema={"type": "object", "properties": {"markdown": {
            "type": ["object", "null"], "properties": {"body": {"type": ["string", "null"]}},
        }}},
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False), meta=ACTOR_EXECUTION_META,
    ))
    server.add_tool(Tool.from_function(
        keep, name="keep", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
        meta=ACTOR_EXECUTION_META,
    ))
    serve(monkeypatch, server)
    document = {
        "nodes": {
            "page": {"step": "call_tool", "config": {"tool": "make_page"},
                     "input": {"title": {"from": "input", "path": ["title"]}}, "next": {"done": "keep"}},
            "keep": {"step": "call_tool", "config": {"tool": "keep"},
                     "input": {"value": {"from": "page", "path": ["markdown", "body"]}}},
        },
        "results": [{"from": "keep"}],
    }
    workflow = load_workflow(document, key="test-call-tool-nullable", actor=actor, subject_model="")

    run = run_until(start_run(workflow, actor=actor, input={"title": "Weekly summary"}))

    assert run.status == RunStatus.SUCCEEDED, run.failure_reason
    assert kept["value"] == "# Weekly summary"


def test_the_retired_close_conversation_stays_registered_as_an_internal_pass_through() -> None:
    from angee.workflows.steps import resolve_step

    step = resolve_step("close_conversation")
    assert step.internal is True


@pytest.mark.parametrize("hidden", [False, True])
def test_writer_rule_fails_everywhere(monkeypatch, hidden):
    def register(registry):
        registry.add_tool(
            Tool.from_function(
                lambda: "write",
                name="unsafe",
                annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False),
                meta=ACTOR_EXECUTION_META,
            )
        )

        if hidden:
            registry.disable(names={"unsafe"})

    module = SimpleNamespace(register=register, __name__="fixtures.mcp_tools")
    monkeypatch.setattr(mcp_server, "addon_modules", lambda name: [(None, module)])
    mcp_server._registrars.cache_clear()
    mcp_server.mcp_server.cache_clear()
    try:
        with pytest.raises(ImproperlyConfigured, match="compiled GraphQL mutation"):
            mcp_server.mcp_server()
        assert [error.id for error in checks.check_actor_tool_contracts()] == ["angee.mcp.E002"]
    finally:
        mcp_server.mcp_server.cache_clear()
        mcp_server._registrars.cache_clear()
    registry = FastMCP(name="invalid")
    register(registry)
    if hidden:
        registry.enable(names={"unsafe"})
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    manager = apps.get_model("agents", "MCPTool").objects
    with pytest.raises(ImproperlyConfigured, match="compiled GraphQL mutation"):
        async_to_sync(manager.registered_native_tool)("unsafe", restricted=True)
    with pytest.raises(ValidationError, match="cannot run in a workflow"):
        tool_steps.native_tool("unsafe")


@pytest.mark.parametrize("failure", ["sent", "empty", "callback", "large", "schema"])
def test_call_tool_failure_reports_commit_evidence(execution, registry, monkeypatch, failure):
    registry["failure"] = failure
    if failure == "schema":
        monkeypatch.setattr(
            tool_steps.CallTool,
            "output_schema",
            classmethod(
                lambda cls, **kw: {"type": "object", "required": ["missing"]},
            ),
        )
    run = run_tool(execution[0], "create_note")
    assert ContentType.objects.filter(app_label="tool_fixture", model="note").count() == 1
    assert run.status == RunStatus.FAILED
    expected = "may have saved" if failure == "sent" else "saved its change, but"
    assert expected in run.failure_reason and "Check the records before running it again." in run.failure_reason
