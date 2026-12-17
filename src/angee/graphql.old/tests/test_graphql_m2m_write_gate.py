"""Changing a configured server requires server write through its native M2M gate.

The backed configuration edge lends no server reads to an agent or its user.
Both the ORM manager and GraphQL mutation must enforce the same boundary.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from rebac import actor_context, system_context

from angee.agents.testing.schemas import console_schema as _schema
from angee.graphql.testing.documents import execute_schema
from angee.iam.testing import create_user

Agent = apps.get_model("agents", "Agent")
MCPServer = apps.get_model("agents", "MCPServer")

pytestmark = pytest.mark.django_db


def _fixture() -> tuple[Any, Any, Any, Any]:
    actor = create_user(username="m2m-gate-agent-actor")
    other = create_user(username="m2m-gate-other-actor")
    with system_context(reason="test.m2m_gate.fixture"):
        server = MCPServer.objects.create(name="private", url="http://mcp.example/private/")
        selecting = Agent.objects.create(name="Selecting", owner=actor, user=actor)
        selecting.mcp_servers.add(server)
        target = Agent.objects.create(name="Target", owner=actor, user=other)
    return actor, server, target, other


def test_manager_add_is_refused_without_server_write() -> None:
    actor, server, target, _other = _fixture()
    with actor_context(actor), pytest.raises(PermissionDenied):
        target.mcp_servers.add(server)


def test_graphql_list_update_is_refused_without_server_write() -> None:
    actor, server, target, other = _fixture()
    result = execute_schema(
        _schema(),
        "mutation($id: String!, $servers: [ID!]) {"
        " update_agents_by_pk(pk_columns: {id: $id}, _set: {mcp_servers: $servers}) { id } }",
        {"id": str(target.sqid), "servers": [str(server.sqid)]},
        user=actor,
    )
    with system_context(reason="test.m2m_gate.verify"):
        attached = target.mcp_servers.filter(pk=server.pk).exists()
    other_reads = MCPServer.objects.with_actor(other).filter(pk=server.pk).exists()
    assert result.errors, "the GraphQL update was accepted"
    assert not attached, "the server was attached without mcp_server#write"
    assert not other_reads
