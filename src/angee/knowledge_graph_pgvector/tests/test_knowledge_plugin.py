"""The pgvector addon composes knowledge's registry, schema and MCP contracts."""

from __future__ import annotations

import asyncio
import importlib
from typing import cast
from unittest.mock import Mock

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from graphql import GraphQLObjectType
from rebac import actor_context

from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from angee.knowledge.retrieval import RetrievalBackend, RetrievalHit, RetrievalResult
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector.constants import RECONCILE_TASK
from angee.knowledge_graph_pgvector.retrieval import PgvectorRetrievalBackend
from angee.mcp.graphql import DEFAULT_QUERY_LIMIT, MAX_QUERY_LIMIT

knowledge_schema = importlib.import_module("angee.knowledge.schema")
plugin_schema = importlib.import_module("angee.knowledge_graph_pgvector.schema")
plugin_mcp_tools = importlib.import_module("angee.knowledge_graph_pgvector.mcp_tools")
plugin_autoconfig = importlib.import_module("angee.knowledge_graph_pgvector.autoconfig")

Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")


def _merged_schemas() -> GraphQLSchemas:
    return GraphQLSchemas(
        [
            SchemaAddon(
                {
                    schema: {key: tuple(module.schemas[schema].get(key, ())) for key in SCHEMA_PART_KEYS}
                    for schema in ("public", "console")
                }
            )
            for module in (knowledge_schema, plugin_schema)
        ]
    )


def test_pgvector_provider_and_reconciler_resolve_from_declared_settings():
    field = apps.get_model("knowledge", "Vault")._meta.get_field("retrieval_class")
    assert field.resolve_class("pgvector") is PgvectorRetrievalBackend
    assert issubclass(PgvectorRetrievalBackend, RetrievalBackend)
    schedule = plugin_autoconfig.SETTINGS["CELERY_BEAT_SCHEDULE:append"][RECONCILE_TASK]
    assert schedule["task"] == RECONCILE_TASK
    assert schedule["schedule"] > 0


class GroupedSearchPlugin(RetrievalBackend):
    key = "lexical"


def test_grouped_and_bound_search_dispatch_to_hit_contract(db, settings, monkeypatch):
    settings.ANGEE_KNOWLEDGE_RETRIEVAL_CLASSES = {
        **settings.ANGEE_KNOWLEDGE_RETRIEVAL_CLASSES,
        "lexical": f"{GroupedSearchPlugin.__module__}.{GroupedSearchPlugin.__name__}",
    }
    owner = create_user("plugin-search-owner")
    first, second = vault_for(owner, name="First"), vault_for(owner, name="Second")
    with actor_context(owner):
        page = Page.objects.create_in(first, title="Evidence", kind="folder")
    hit = RetrievalHit(page=page, rank=1)
    calls = []

    def search_many(cls, vaults, query, *, first=20):
        calls.append(([vault.pk for vault in vaults], query, first))
        return RetrievalResult(hits=[hit])

    monkeypatch.setattr(GroupedSearchPlugin, "search_many", classmethod(search_many))
    with actor_context(owner):
        assert first.retrieval.search("query", first=3).hits == [hit]
        assert Vault.objects.search_pages("query", first=7) == [page]
    assert calls == [([first.pk], "query", 3), ([first.pk, second.pk], "query", 7)]


def test_related_pages_and_vault_model_extend_the_knowledge_schema():
    schema = _merged_schemas().graphql_schema("public")
    assert "related_pages" not in cast(GraphQLObjectType, schema.type_map["PageType"]).fields
    assert "embedding_model" in cast(GraphQLObjectType, schema.type_map["VaultType"]).fields
    assert {"search_pages", "search_passages", "related_pages"} <= schema.query_type.fields.keys()
    assert "semantic_search" not in schema.query_type.fields
    assert "search_sources" not in schema.query_type.fields
    console = _merged_schemas().graphql_schema("console")
    assert "search_sources" in console.query_type.fields


@pytest.mark.skipif(connection.vendor != "sqlite", reason="SQLite has no vector storage")
def test_sqlite_refuses_search_selection_and_reports_unavailable_search(db, monkeypatch):
    for label in ("messaging.Channel", "parties.Party"):
        selected = apps.get_model(label)(search_index_enabled=True)
        with pytest.raises(ValidationError) as raised:
            selected.clean()
        assert "PostgreSQL" in raised.value.message_dict["search_index_enabled"][0]

    send = Mock()
    monkeypatch.setattr("angee.knowledge_graph_pgvector.managers.enqueue_task", send)
    assert apps.get_model("knowledge_graph_pgvector", "Passage").objects.reconcile() == 0
    send.assert_not_called()

    schema = _merged_schemas().build("console")
    result = result_data(execute_schema(
        schema,
        '{ search_sources(query: "probe") { hits { id } truncated failures { backend arm message } } }',
        {},
        user=create_user("sqlite-search-owner"),
    ))["search_sources"]
    assert result["hits"] == []
    assert result["truncated"] is False
    (failure,) = result["failures"]
    assert (failure["backend"], failure["arm"]) == ("pgvector", "database")
    assert "PostgreSQL" in failure["message"]


@pytest.fixture
def plugin_discovery(monkeypatch):
    schemas = _merged_schemas()
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))


@pytest.mark.usefixtures("plugin_discovery")
def test_related_pages_tool_compiles_with_bounded_inputs():
    server = FastMCP(name="test-knowledge-pgvector")
    plugin_mcp_tools.register(server)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    assert set(tools) == {"related_pages", "search_sources"}
    search_tool = tools["search_sources"]
    assert search_tool.annotations.readOnlyHint is True
    assert set(search_tool.parameters["properties"]) == {"query", "first"}
    assert "search_sources(first: $first, query: $query)" in search_tool.document
    assert search_tool.parameters["required"] == ["query"]
    assert search_tool._variables({"query": "knowledge storage"})["first"] == DEFAULT_QUERY_LIMIT
    with pytest.raises(ToolError, match="must not exceed"):
        search_tool._variables({"query": "knowledge storage", "first": MAX_QUERY_LIMIT + 1})
    tool = tools["related_pages"]
    assert tool.annotations.readOnlyHint is True
    assert set(tool.parameters["properties"]) == {"page", "first"}
    assert tool.parameters["required"] == ["page"]
    assert "related_pages(first: $first, page: $page)" in tool.document
    assert tool._variables({"page": "page-id"})["first"] == DEFAULT_QUERY_LIMIT
    with pytest.raises(ToolError, match="must not exceed"):
        tool._variables({"page": "page-id", "first": MAX_QUERY_LIMIT + 1})


def test_related_pages_resolver_refuses_an_unreadable_source(db, monkeypatch):
    owner, outsider = create_user("related-owner"), create_user("related-outsider")
    vault = vault_for(owner)
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Private source")
    monkeypatch.setattr(PgvectorRetrievalBackend, "related_to", classmethod(lambda cls, *args, **kwargs: []))
    schema = _merged_schemas().build("public")
    document = "query ($page: ID!) { related_pages(page: $page) { id title } }"
    assert execute_schema(schema, document, {"page": str(page.sqid)}, user=outsider).errors
    assert result_data(execute_schema(schema, document, {"page": str(page.sqid)}, user=owner))["related_pages"] == []


def test_manifest_and_native_config_wire_addon_contributions():
    from django_compose.components import enabled_apps

    from angee.graphql.schema import schema_parts_for
    from angee.mcp.server import tool_registrar

    config = apps.get_app_config("knowledge_graph_pgvector")
    dependencies = enabled_apps((config.name,), group="angee.addons").dependencies[config.name]
    assert {"angee.knowledge", "angee.mcp", "angee.agents", "angee.jobs"} <= set(dependencies)
    assert "public" in schema_parts_for(config)
    assert tool_registrar(config) is plugin_mcp_tools.register
