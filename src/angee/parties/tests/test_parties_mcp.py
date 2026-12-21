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
from asgiref.sync import async_to_sync
from django.apps import apps
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from rebac import actor_context, system_context

from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user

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


def _run(tool: Any, actor: Any, **arguments: Any) -> Any:
    """Call one compiled tool as ``actor``, the way the MCP middleware brackets a call."""

    with actor_context(actor):
        return async_to_sync(tool.run)(arguments).structured_content


def _shared_number(owner: Any) -> tuple[Any, Any, Any]:
    """Two parties ``owner`` holds one number on, and a chat handle of it the twin rule suggests both for."""

    party, handle = apps.get_model("parties", "Party"), apps.get_model("parties", "Handle")
    with system_context(reason="tests.parties_mcp.shared_number"):
        cards = []
        for name, platform, value in (
            ("Ada", handle.Platform.PHONE, "+44 20 7946 0958"),
            ("Ada L", handle.Platform.WHATSAPP, "+442079460958"),
        ):
            card = party._base_manager.create(display_name=name, created_by=owner)
            number = handle._base_manager.create(platform=platform, value=value, created_by=owner)
            party.objects.assert_handle(card, number, asserted_by=owner, confidence=1.0)
            cards.append(card)
        chat = handle._base_manager.create(platform=handle.Platform.SIGNAL, value="+442079460958", created_by=owner)
        party.objects.reconcile_suggestions()
    return cards[0], cards[1], chat


@pytest.mark.usefixtures("parties_discovery")
def test_the_review_tools_read_and_decide_as_the_calling_person(transactional_db: None) -> None:
    """The queue, merge, rename and statement verbs run as the caller: an outsider reads nothing and changes nothing."""

    del transactional_db
    owner, outsider = create_user("parties-mcp-owner"), create_user("parties-mcp-outsider")
    ada, twin, chat = _shared_number(owner)
    tools = _registered_tools()

    queue = _run(tools["list_review_queue"], owner)["result"]
    pending = {row["subject"]["sqid"]: row for row in queue if row["handle"]["sqid"] == chat.sqid}
    assert set(pending) == {ada.sqid, twin.sqid}
    assert all(row["confidence"] == 0.3 and row["subject"]["concrete_kind"] is None for row in pending.values())
    assert _run(tools["list_review_queue"], outsider)["result"] == []
    assert _run(tools["list_review_queue"], owner, offset=len(queue))["result"] == []
    with pytest.raises(ToolError):
        _run(tools["merge_parties"], outsider, into_id=ada.sqid, from_id=twin.sqid)
    with pytest.raises(ToolError):
        _run(tools["dismiss_party_statement"], outsider, sqid=pending[twin.sqid]["sqid"])

    merged = _run(
        tools["merge_parties"], owner, into_id=ada.sqid, from_id=twin.sqid, field_overrides={"display_name": "Ada L"}
    )
    renamed = _run(tools["update_party"], owner, sqid=ada.sqid, display_name="Ada Lovelace")
    with system_context(reason="tests.parties_mcp.readback"):
        survivor = apps.get_model("parties", "Party")._base_manager.get(pk=ada.pk)
        gone = apps.get_model("parties", "Party")._base_manager.get(pk=twin.pk)
        (statement,) = apps.get_model("parties", "Party").statements.filter(handle=chat).current()

    assert merged["sqid"] == ada.sqid and merged["display_name"] == "Ada L" and gone.merged_into_id == ada.pk
    assert renamed["display_name"] == survivor.display_name == "Ada Lovelace"
    dismissed = _run(tools["dismiss_party_statement"], owner, sqid=statement.sqid)
    assert dismissed["is_dismissed"] and dismissed["handle"]["sqid"] == chat.sqid


@pytest.mark.usefixtures("parties_discovery")
def test_same_as_pairs_list_and_a_kept_separate_pair_leaves_the_list(transactional_db: None) -> None:
    """An open same-person pair is listed for its owner only; keeping it separate as the owner closes it."""

    del transactional_db
    owner, outsider = create_user("parties-mcp-pairs"), create_user("parties-mcp-pairs-outsider")
    party, handle = apps.get_model("parties", "Party"), apps.get_model("parties", "Handle")
    with system_context(reason="tests.parties_mcp.pair"):
        left = party._base_manager.create(display_name="Grace", created_by=owner)
        right = party._base_manager.create(display_name="Grace H", created_by=owner)
        # One address: its holder, and another source's party claiming it, as an importer does.
        address = handle._base_manager.create(
            platform=handle.Platform.EMAIL, value="grace@example.com", created_by=owner
        )
        party.objects.assert_handle(left, address, asserted_by=owner)
        party.objects.propose_claimed_handle_as_system(right, address, evidence=address, reason="tests.claim")
        party.objects.reconcile_same_as()
    tools = _registered_tools()

    listed = _run(tools["list_same_as_pairs"], owner)["result"]
    assert [{row["left"]["sqid"], row["right"]["sqid"]} for row in listed] == [{left.sqid, right.sqid}]
    assert _run(tools["list_same_as_pairs"], outsider)["result"] == []
    with pytest.raises(ToolError):
        _run(tools["dismiss_same_as"], outsider, a_id=left.sqid, b_id=right.sqid)

    kept = _run(tools["dismiss_same_as"], owner, a_id=left.sqid, b_id=right.sqid)
    assert kept["sqid"]
    with system_context(reason="tests.parties_mcp.kept_separate"):
        assert party.same_as.kept_separate(left, right)
    assert _run(tools["list_same_as_pairs"], owner)["result"] == []
