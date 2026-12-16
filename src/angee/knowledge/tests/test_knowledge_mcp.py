"""Tests for the knowledge addon's MCP tool surface — the spec→schema contract.

The knowledge tools are declared in :mod:`angee.knowledge.mcp_tools` and registered
through the same compiler the notes example uses. These tests compile every spec against
the real knowledge ``public`` schema bucket (built standalone, like
:mod:`angee.knowledge.tests.test_knowledge_graphql`), so a drift between a tool spec and the schema —
an unknown field, a missing argument, a renamed operation, an over-deep projection —
fails here at compile time rather than at the agent's first call. Composed search
contracts also exercise the tools against actor-scoped persisted records.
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
from rebac import actor_context

from angee.base.testing.permissions import grant_test_relation
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.mcp.graphql import DEFAULT_QUERY_LIMIT, MAX_QUERY_LIMIT, view_default_arguments
from angee.mcp.protocol import PUBLIC_SOURCES_META, WRITTEN_RECORDS_META
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG
from angee.provenance.evidence import EvidenceReference, readable_evidence

knowledge_schema = importlib.import_module("angee.knowledge.schema")
knowledge_mcp_tools = importlib.import_module("angee.knowledge.mcp_tools")

_EXPECTED_TOOLS = {
    "create_page",
    "list_vaults",
    "read_page",
    "search_pages",
    "search_passages",
    "patch_page_section",
    "replace_page_text",
    "append_to_page",
    "page_backlinks",
}


@pytest.fixture
def knowledge_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point ``GraphQLSchemas.from_discovery`` at the knowledge-only ``public`` bucket.

    The compiler resolves each spec against ``from_discovery().graphql_schema(...)``;
    pinning it to the knowledge bucket (built the way ``addon_schema`` builds it) compiles
    the real operations without standing up the whole discovery schema.
    """

    parts = {key: tuple(knowledge_schema.schemas["public"].get(key, ())) for key in SCHEMA_PART_KEYS}
    schemas = GraphQLSchemas([SchemaAddon({"public": parts})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))


def _registered_tools() -> dict[str, Any]:
    """Compile and register every knowledge spec, returning the tool-name → tool map.

    Calling ``register`` runs the compiler's ``_compile``/``_validate`` for every spec, so
    a bad spec raises here (the contract check); the returned tools carry the derived
    document, input schema, and output projection for the per-tool assertions below.
    """

    server = FastMCP(name="test-knowledge")
    knowledge_mcp_tools.register(server)
    # fastmcp 3.x dropped the private _tool_manager; list_tools() (async) returns
    # the registered _CompiledTool objects, which still carry .document/.parameters.
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


@pytest.mark.usefixtures("knowledge_discovery")
def test_all_knowledge_tools_compile_and_register() -> None:
    """Every declared knowledge spec compiles and registers under its expected name."""

    tools = _registered_tools()
    assert set(tools) == _EXPECTED_TOOLS
    assert {name for name, tool in tools.items() if ALWAYS_LOADED_TOOL_TAG in tool.tags} == {
        "list_vaults", "read_page", "search_pages",
    }


@pytest.mark.usefixtures("knowledge_discovery")
def test_create_page_requires_a_vault_and_is_a_write_tool() -> None:
    tool = _registered_tools()["create_page"]
    assert set(tool.parameters["required"]) == {"vault", "title"}
    assert tool.annotations.readOnlyHint is False
    assert "create_page(vault: $vault" in tool.document


@pytest.mark.usefixtures("knowledge_discovery")
def test_read_page_projects_outline_and_backlinks() -> None:
    """read_page reads one page by sqid with a nested markdown/outline + backlinks projection."""

    tool = _registered_tools()["read_page"]

    assert tool.annotations is not None and tool.annotations.readOnlyHint is True
    assert tool.parameters["required"] == ["sqid"]
    assert tool.document == (
        "query ($id: String!) { pages_by_pk(id: $id) { "
        "id title kind "
        "markdown { body body_hash word_count outline { level text slug } } "
        "backlinks { page title display_text } "
        "} }"
    )
    # Nullable fields list null among their types, so a binding path still reads through them.
    markdown = tool.output_schema["properties"]["markdown"]
    assert markdown["type"] == ["object", "null"]
    assert set(markdown["properties"]) == {"body", "body_hash", "word_count", "outline"}
    outline = markdown["properties"]["outline"]
    assert outline["type"] == ["array", "null"]
    assert outline["items"]["properties"] == {
        "level": {"type": "integer"},
        "text": {"type": "string"},
        "slug": {"type": "string"},
    }
    backlinks = tool.output_schema["properties"]["backlinks"]
    assert backlinks["type"] == ["array", "null"]
    assert set(backlinks["items"]["properties"]) == {"page", "title", "display_text"}


@pytest.mark.usefixtures("knowledge_discovery")
def test_search_pages_passes_named_arguments() -> None:
    """search_pages threads vault/query/first through as top-level tool arguments."""

    tool = _registered_tools()["search_pages"]

    assert set(tool.parameters["properties"]) == {"vault", "query", "first"}
    assert tool.parameters["required"] == ["query"]
    assert tool.document == (
        "query ($first: Int! = 20, $vault: ID, $query: String!) "
        "{ search_pages(first: $first, vault: $vault, query: $query) { id title kind } }"
    )
    # A list operation projects its rows under ``result``.
    assert set(tool.output_schema["properties"]) == {"result"}


@pytest.mark.usefixtures("knowledge_discovery")
def test_searches_default_to_the_viewed_vault() -> None:
    """Both searches take the viewed vault when they name none; a named vault or another record wins."""

    tools = _registered_tools()
    viewed = {"kind": "record", "type": "knowledge/vault", "sqid": "vlt_viewed"}
    for name in ("search_pages", "search_passages"):
        tool = tools[name]
        assert tool.meta["angee"]["view_defaults"] == {"vault": "knowledge/vault"}
        assert view_default_arguments(tool, {"query": "q"}, viewed) == {"query": "q", "vault": "vlt_viewed"}
        assert view_default_arguments(tool, {"query": "q", "vault": "vlt_named"}, viewed)["vault"] == "vlt_named"
        page = {"kind": "record", "type": "knowledge/page", "sqid": "pg_open"}
        assert view_default_arguments(tool, {"query": "q"}, page) == {"query": "q"}
    assert "view_defaults" not in tools["read_page"].meta["angee"]


@pytest.mark.usefixtures("knowledge_discovery")
def test_page_tools_publish_only_returned_pages_as_sources(transactional_db: None) -> None:
    owner = create_user("knowledge-mcp-owner")
    reader = create_user("knowledge-mcp-reader")
    outsider = create_user("knowledge-mcp-outsider")
    page_model = apps.get_model("knowledge", "Page")
    vault = vault_for(owner, name="Research")
    private_vault = vault_for(owner, name="Private")
    grant_test_relation(vault, "viewer", reader)
    with actor_context(owner):
        body = "# Octopus\n\nAn octopus has three hearts."
        page = page_model.objects.create_in(vault, title="Octopus facts", body=body)
        other_page = page_model.objects.create_in(vault, title="Octopus habitat")
        private_page = page_model.objects.create_in(private_vault, title="Octopus private notes")
    tools = _registered_tools()
    expected = {str(item.sqid): item.title for item in (page, other_page)}

    with actor_context(reader):
        search = async_to_sync(tools["search_pages"].run)({"query": "octopus"})
        detail = async_to_sync(tools["read_page"].run)({"sqid": str(page.sqid)})
        empty = async_to_sync(tools["search_pages"].run)({"query": "no-matching-pages"})
        with pytest.raises(ToolError, match="No matching record"):
            async_to_sync(tools["read_page"].run)({"sqid": str(private_page.sqid)})

    assert search.structured_content is not None
    rows = search.structured_content["result"]
    assert {row["sqid"]: row["title"] for row in rows} == expected
    assert all(set(row) == {"sqid", "title", "kind"} for row in rows)
    assert search.meta == {PUBLIC_SOURCES_META: {"references": [
        {"model": "knowledge.Page", "id": row["sqid"], "label": expected[row["sqid"]]} for row in rows
    ]}}
    assert detail.structured_content is not None
    assert detail.structured_content["markdown"]["body"] == body
    assert detail.meta == {PUBLIC_SOURCES_META: {"references": [
        {"model": "knowledge.Page", "id": str(page.sqid), "label": page.title}
    ]}}
    assert empty.structured_content == {"result": []}
    assert empty.meta is None

    refs = [
        EvidenceReference(model=ref["model"], id=ref["id"])
        for ref in search.meta[PUBLIC_SOURCES_META]["references"]
    ]
    assert readable_evidence(refs, reader) == refs
    assert readable_evidence(refs, outsider) == []


@pytest.mark.usefixtures("knowledge_discovery")
def test_create_page_publishes_the_page_it_created(transactional_db: None) -> None:
    """A caller learns which record the write created, not as a cited source but as written."""
    owner = create_user("knowledge-mcp-writer")
    vault = vault_for(owner, name="Briefs")
    with actor_context(owner):
        created = async_to_sync(_registered_tools()["create_page"].run)({"vault": str(vault.sqid), "title": "Brief"})
    sqid = created.structured_content["sqid"]
    assert created.meta == {WRITTEN_RECORDS_META: {"references": [
        {"model": "knowledge.Page", "id": sqid, "label": "Brief", "operation": "created"},
    ]}}


@pytest.mark.usefixtures("knowledge_discovery")
def test_create_page_updates_the_titled_page_only_when_asked(transactional_db: None) -> None:
    """A writer that runs again keeps one page: it changes it, and says it changed it."""
    owner = create_user("knowledge-mcp-rewriter")
    vault = vault_for(owner, name="Daily")
    create = _registered_tools()["create_page"].run
    with actor_context(owner):
        first = async_to_sync(create)({"vault": str(vault.sqid), "title": "Today", "body": "one"})
        with pytest.raises(ToolError, match="already exists"):
            async_to_sync(create)({"vault": str(vault.sqid), "title": "Today", "body": "two"})
        again = async_to_sync(create)(
            {"vault": str(vault.sqid), "title": "Today", "body": "two", "if_exists": "UPDATE"},
        )
        body = apps.get_model("knowledge", "MarkdownPage").objects.get(sqid=first.structured_content["sqid"]).body
    sqid = first.structured_content["sqid"]
    assert again.structured_content["sqid"] == sqid
    assert again.meta == {WRITTEN_RECORDS_META: {"references": [
        {"model": "knowledge.Page", "id": sqid, "label": "Today", "operation": "changed"},
    ]}}
    assert body == "two"


@pytest.mark.usefixtures("knowledge_discovery")
def test_create_page_reports_the_operation_the_write_performed(transactional_db: None) -> None:
    """The write says what it did: an update-or-create that found no page created one; a rewrite changed it."""
    owner = create_user("knowledge-mcp-upserter")
    vault = vault_for(owner, name="Weekly")
    create = _registered_tools()["create_page"].run
    arguments = {"vault": str(vault.sqid), "title": "Week", "body": "same", "if_exists": "UPDATE"}
    with actor_context(owner):
        made = async_to_sync(create)(arguments)
        kept = async_to_sync(create)(arguments)
    assert made.structured_content["write_operation"] == "created"
    assert kept.structured_content["write_operation"] == "changed"
    assert [item["operation"] for item in kept.meta[WRITTEN_RECORDS_META]["references"]] == ["changed"]


@pytest.mark.usefixtures("knowledge_discovery")
def test_search_passages_projects_ranked_evidence() -> None:
    tool = _registered_tools()["search_passages"]
    assert tool.annotations.readOnlyHint is True
    assert tool.parameters["required"] == ["query"]
    assert set(tool.parameters["properties"]) == {"vault", "query", "first"}
    fields = tool.output_schema["properties"]["hits"]["items"]["properties"]
    assert set(fields) == {"page", "heading_path", "start", "end", "text", "rank", "score"}
    assert "page { id title kind }" in tool.document


@pytest.mark.usefixtures("knowledge_discovery")
def test_list_vaults_projects_the_readable_catalogue() -> None:
    tool = _registered_tools()["list_vaults"]
    assert tool.annotations.readOnlyHint is True
    assert "limit" in tool.parameters["properties"]
    assert set(tool.output_schema["properties"]["result"]["items"]["properties"]) == {"sqid", "name", "description"}


@pytest.mark.usefixtures("knowledge_discovery")
def test_curated_search_is_bounded_by_the_compiler() -> None:
    tool = _registered_tools()["search_pages"]
    arguments = {"vault": "vault-id", "query": "needle"}
    assert tool._variables(arguments) == {"first": DEFAULT_QUERY_LIMIT, **arguments}
    assert tool._variables({**arguments, "first": MAX_QUERY_LIMIT})["first"] == MAX_QUERY_LIMIT
    with pytest.raises(ToolError, match="must not exceed"):
        tool._variables({**arguments, "first": MAX_QUERY_LIMIT + 1})
    with pytest.raises(ToolError, match="at least 1"):
        tool._variables({**arguments, "first": 0})


@pytest.mark.usefixtures("knowledge_discovery")
@pytest.mark.parametrize(
    ("name", "args", "required"),
    [
        (
            "patch_page_section",
            {"page", "heading_path", "op", "content", "expected_hash"},
            ["page", "heading_path", "op", "content"],
        ),
        ("replace_page_text", {"page", "old", "new", "expected_hash"}, ["page", "old", "new"]),
        ("append_to_page", {"page", "content", "expected_hash"}, ["page", "content"]),
    ],
)
def test_body_write_tools_project_the_payload(
    name: str, args: set[str], required: list[str]
) -> None:
    """Each body-write tool takes bare arguments and projects the shared PageBodyPayload."""

    tool = _registered_tools()[name]

    assert tool.annotations is not None and tool.annotations.readOnlyHint is False
    assert set(tool.parameters["properties"]) == args
    assert tool.parameters["required"] == required
    assert set(tool.output_schema["properties"]) == {"ok", "error", "error_code", "markdown"}
    assert tool.output_schema["properties"]["markdown"] == {
        "type": ["object", "null"], "properties": {"body_hash": {"type": ["string", "null"]}},
    }


@pytest.mark.usefixtures("knowledge_discovery")
def test_patch_page_section_advertises_enum_and_list_inputs() -> None:
    """The section op is advertised as an enum and the heading path as a string array."""

    tool = _registered_tools()["patch_page_section"]

    assert tool.parameters["properties"]["op"] == {"type": "string", "enum": ["REPLACE", "APPEND", "PREPEND"]}
    assert tool.parameters["properties"]["heading_path"] == {"type": "array", "items": {"type": "string"}}


@pytest.mark.usefixtures("knowledge_discovery")
def test_page_backlinks_projects_only_backlinks() -> None:
    """page_backlinks is a read-only convenience that projects the backlink list."""

    tool = _registered_tools()["page_backlinks"]

    assert tool.annotations is not None and tool.annotations.readOnlyHint is True
    assert tool.document == (
        "query ($id: String!) { pages_by_pk(id: $id) { id title backlinks { page title display_text } } }"
    )


def test_appconfig_wires_the_registrar() -> None:
    """The MCP owner loads knowledge's conventional registrar from its native config."""

    from angee.mcp.server import tool_registrar

    assert tool_registrar(apps.get_app_config("knowledge")) is knowledge_mcp_tools.register
