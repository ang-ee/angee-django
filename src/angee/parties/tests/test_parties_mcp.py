"""The parties addon's MCP tool surface: every spec compiles against the parties ``public`` bucket.

Compiling against the real bucket (built standalone, as :mod:`angee.parties.tests.test_parties_graphql`
builds it) makes a drift between a tool spec and the schema fail here rather than at an
agent's first call.
"""

from __future__ import annotations

import asyncio
import importlib
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from fastmcp import FastMCP
from rebac import system_context

from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon

Circle = apps.get_model("parties", "Circle")
CircleMember = apps.get_model("parties", "CircleMember")
Person = apps.get_model("parties", "Person")
User = get_user_model()

parties_schema = importlib.import_module("angee.parties.schema")
parties_mcp_tools = importlib.import_module("angee.parties.mcp_tools")


@pytest.fixture
def parties_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point ``GraphQLSchemas.from_discovery`` at the parties-only ``public`` bucket."""

    parts = {key: tuple(parties_schema.schemas["public"].get(key, ())) for key in SCHEMA_PART_KEYS}
    schemas = GraphQLSchemas([SchemaAddon({"public": parts})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))


def _registered_tools() -> dict[str, Any]:
    server = FastMCP(name="test-parties")
    parties_mcp_tools.register(server)
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


@pytest.mark.usefixtures("parties_discovery")
def test_every_parties_tool_compiles_and_no_agent_merges_certain_pairs() -> None:
    """Merging the certain pairs is a person's action: no agent tool offers it."""

    tools = _registered_tools()

    assert "merge_parties" in tools
    assert not {"merge_certain_same_as_pairs", "merge_duplicates"} & set(tools)


@pytest.mark.usefixtures("parties_discovery")
def test_add_to_circle_is_the_persons_add_and_stores_it_confirmed(db: None) -> None:
    """The agent's tool runs the console's insert: the same verb, the same confirmed membership."""

    del db
    owner = User.objects.create_user(audience="member", username="circle-tool-owner")
    with system_context(reason="test circle tool"):
        circle = Circle._base_manager.create(name="Friends", created_by=owner)
        party = Person._base_manager.create(display_name="Ada", created_by=owner)
    tool = _registered_tools()["add_to_circle"]

    added = result_data(execute_schema(
        GraphQLSchemas.from_discovery().build("public"),
        tool.document,
        tool._variables({"circle": str(circle.sqid), "party": str(party.sqid)}),
        user=owner,
    ))["insert_circle_members_one"]

    member = CircleMember._base_manager.get(circle=circle, party=party)
    assert added["id"] == str(member.sqid)
    assert (member.is_confirmed, member.is_dismissed, member.confidence) == (True, False, 1.0)
