"""Generated MCP readers summarize tasks and projects and take the task resource's own filters."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

import pytest
from django.apps import apps
from fastmcp import FastMCP
from rebac import actor_context, system_context

from angee.iam.testing import create_user
from angee.mcp.graphql import _CompiledTool, register_graphql_tools
from angee.mcp.resource_tools import check_resource_tool_specs, resource_tool_specs

Project = apps.get_model("projects", "Project")
Task = apps.get_model("projects", "Task")


def _readers(*names: str) -> dict[str, _CompiledTool]:
    """Compile the named generated readers from this host's composed console schema."""

    specs, _catalogue = resource_tool_specs()
    server = FastMCP(name="projects-readers")
    register_graphql_tools(server, [spec for spec in specs if spec.name in names])
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    assert set(tools) == set(names)
    return tools  # type: ignore[return-value]


def _rows(tool: _CompiledTool, arguments: dict[str, Any]) -> list[dict[str, Any]]:
    result = asyncio.run(tool.run(arguments)).structured_content
    assert result is not None
    return list(result["result"])


def test_task_and_project_summaries_and_filters_come_from_their_resources() -> None:
    """A task row names its title and state; its filters are the resource's, with their own value domains."""

    tools = _readers("query_project_tasks", "query_projects")
    tasks, projects = tools["query_project_tasks"], tools["query_projects"]

    assert [leaf.key for leaf in tasks.leaves] == ["sqid", "title", "status", "priority", "due_date"]
    assert [leaf.key for leaf in projects.leaves] == ["sqid", "title", "status", "start_date", "target_date"]
    filters = tasks.parameters["properties"]["filter"]["properties"]
    assert set(filters["project"]["properties"]) == {"exact", "inList", "isNull"}
    assert filters["project"]["properties"]["exact"] == {"type": "string", "description": "Public id."}
    assert set(filters["due_date"]["properties"]) == {"exact", "inList", "gt", "gte", "lt", "lte", "isNull"}
    assert {"OPEN", "DONE"} <= set(filters["status"]["properties"]["inList"]["items"]["enum"])
    assert check_resource_tool_specs() == []


@pytest.mark.django_db(transaction=True)
def test_filtered_task_reader_runs_the_resource_read_as_its_actor() -> None:
    """Project, state and due-date filters narrow the actor's own scoped read; a stranger still reads nothing."""

    owner = create_user("mcp-task-owner")
    stranger = create_user("mcp-task-stranger")
    with system_context(reason="tests.projects.mcp_readers.seed"):
        alpha = Project.objects.create(title="Alpha", owner=owner)
        beta = Project.objects.create(title="Beta", owner=owner)
        march = Task.objects.create(title="Due in March", owner=owner, project=alpha, due_date=date(2026, 3, 2))
        Task.objects.create(title="Due in May", owner=owner, project=alpha, due_date=date(2026, 5, 2))
        Task.objects.create(title="Other project", owner=owner, project=beta, due_date=date(2026, 3, 3))
        closed = Task.objects.create(title="Closed in March", owner=owner, project=alpha, due_date=date(2026, 3, 4))
    with actor_context(owner):
        closed.complete()
    query = _readers("query_project_tasks")["query_project_tasks"]
    request = {
        "filter": {
            "project": {"exact": alpha.sqid},
            "status": {"inList": ["OPEN"]},
            "due_date": {"gte": "2026-03-01", "lte": "2026-03-31"},
        },
    }

    with actor_context(owner):
        rows = _rows(query, request)
        everything_in_alpha = _rows(query, {"filter": {"project": {"exact": alpha.sqid}}})
    with actor_context(stranger):
        hidden = _rows(query, request)

    assert [(row["sqid"], row["title"], row["status"], row["due_date"]) for row in rows] == [
        (march.sqid, "Due in March", "OPEN", "2026-03-02"),
    ]
    assert {row["title"] for row in everything_in_alpha} == {"Due in March", "Due in May", "Closed in March"}
    assert hidden == []
