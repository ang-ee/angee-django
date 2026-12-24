"""Contracts for metadata-generated MCP resource readers."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from angee.graphql.data.contracts import (
    DataResourceFieldMetadata,
    DataResourceRoots,
)
from angee.graphql.schema import GraphQLSchemas
from angee.mcp.graphql import (
    ACTOR_EXECUTION_META,
    DEFAULT_QUERY_LIMIT,
    MAX_QUERY_LIMIT,
    GraphQLTool,
    _CompiledTool,
    register_graphql_tools,
    require_actor_tool,
    tool_view_defaults,
)
from angee.mcp.protocol import VIEW_DEFAULTS_META
from angee.mcp.resource_tools import (
    _resource_projections,
    check_resource_tool_specs,
    register_resource_tools,
    resource_tool_specs,
)
from angee.mcp.testing.resources import PROBE_DECLARATION
from angee.mcp.testing.resources import ResourceToolSchemas as _FakeSchemas
from angee.mcp.testing.resources import probe_resource as _resource
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG, RESOURCE_READER_TOOL_TAG


def _tool_map(server: FastMCP) -> dict[str, Any]:
    """Return registered FastMCP tools through its public async listing API."""

    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


def test_generated_resource_names_projections_and_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Generation sorts resources and omits declared gated non-null/redaction-breaking leaves."""

    schemas = _FakeSchemas((_resource("zeta"), _resource("alpha")))
    monkeypatch.setattr("angee.mcp.resource_tools.declared_rebac_definition", lambda model: PROBE_DECLARATION)

    specs, catalogue = resource_tool_specs(schemas)  # type: ignore[arg-type]

    assert [spec.name for spec in specs] == ["query_alpha", "read_alpha", "query_zeta", "read_zeta"]
    assert [entry.name for entry in catalogue] == ["alpha", "zeta"]
    assert specs[0].fields == ("sqid", "title", "status")
    assert specs[1].fields == ("sqid", "title", "body", "optional_secret", "status")
    assert specs[0].search_fields == ("title", "body")
    assert specs[0].filter_fields == ("status",)
    assert specs[1].filter_fields == ()
    assert all("secret" not in spec.fields for spec in specs)
    assert all(spec.tags == frozenset({RESOURCE_READER_TOOL_TAG}) for spec in specs)


def test_projection_reads_the_backing_field_of_an_aliased_wire_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """A wire alias keeps its model field's summary and redaction policy; an unbacked field is a plain leaf."""

    aliases = {"body": "content", "secret": "credential", "optional_secret": "optional_credential"}
    resource = _resource("probes")
    resource = replace(
        resource,
        fields=(
            *(replace(field, name=aliases.get(field.name, field.name)) for field in resource.fields),
            DataResourceFieldMetadata(name="computed", kind="scalar", scalar="String", readable=True),
        ),
        summary_fields=("title", "optional_credential", "computed"),
    )
    monkeypatch.setattr("angee.mcp.resource_tools.declared_rebac_definition", lambda model: PROBE_DECLARATION)

    summary, detail, _search = _resource_projections(resource)

    assert summary == ("sqid", "title", "optional_credential", "computed")
    assert detail == ("sqid", "title", "content", "optional_credential", "status", "computed")


def test_summary_defaults_to_representation_and_state_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undeclared, a row summary names the record and where it stands: representation, then state fields."""

    monkeypatch.setattr("angee.mcp.resource_tools.declared_rebac_definition", lambda model: PROBE_DECLARATION)
    resource = _resource("probes")

    assert _resource_projections(resource)[0] == ("sqid", "title", "status")
    # Without a representation the state fields remain; the public id is always first.
    assert _resource_projections(replace(resource, record_representation=None))[0] == ("sqid", "status")


@pytest.mark.parametrize(
    ("declared", "message"),
    [
        (("title", "body"), r"summary_fields \['body'\] that are not readable"),  # unbounded text stays with read_*
        (("title", "secret"), r"summary_fields \['secret'\] that are not readable"),  # a gated leaf cannot project
        (("title",) * 9, "declares 9 summary_fields; a summary row carries at most 8"),
    ],
)
def test_declared_summary_must_be_bounded_readable_leaves(
    monkeypatch: pytest.MonkeyPatch, declared: tuple[str, ...], message: str,
) -> None:
    """A declared summary names projectable bounded leaves only, so a wrong declaration fails E001."""

    monkeypatch.setattr("angee.mcp.resource_tools.declared_rebac_definition", lambda model: PROBE_DECLARATION)

    with pytest.raises(ImproperlyConfigured, match=message):
        _resource_projections(replace(_resource("probes"), summary_fields=declared))


def test_generated_query_filters_compose_the_resource_where(monkeypatch: pytest.MonkeyPatch) -> None:
    """A filter uses the resource's operators and value map, beside search in one ``where``."""

    schemas = _FakeSchemas((_resource("probes"),))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    specs, _catalogue = resource_tool_specs(schemas)  # type: ignore[arg-type]
    server = FastMCP(name="resource-filter-test")
    register_graphql_tools(server, list(specs))
    query = _tool_map(server)["query_probes"]
    assert isinstance(query, _CompiledTool)

    status = query.parameters["properties"]["filter"]["properties"]["status"]
    # The status filter's own operators and enum domain, as the resource declares them.
    assert status == {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "exact": {"type": "string", "enum": ["OPEN", "DONE"]},
            "inList": {"type": "array", "items": {"type": "string", "enum": ["OPEN", "DONE"]}},
            "isNull": {"type": "boolean"},
        },
    }
    assert query._variables({"filter": {"status": {"isNull": False}}})["where"] == {"status": {"_is_null": False}}
    assert query._variables({"filter": {"status": {"inList": ["OPEN", "DONE"]}}}) == {
        "limit": DEFAULT_QUERY_LIMIT,
        "where": {"status": {"_in": ["open", "done"]}},
    }
    assert query._variables({"search": "needle", "filter": {"status": {"exact": "DONE"}}})["where"] == {
        "_and": [
            {"_or": [{"title": {"_ilike": "%needle%"}}, {"body": {"_ilike": "%needle%"}}]},
            {"status": {"_eq": "done"}},
        ]
    }
    for requested, message in (
        ({"body": {"exact": "x"}}, "Cannot filter by 'body'. Filterable fields: status"),
        ({"status": {"gte": "OPEN"}}, "accepts exact, inList, isNull, not 'gte'"),
        ({"status": {"isNull": "yes"}}, "isNull takes true or false"),
        ({"status": {"inList": "OPEN"}}, "inList takes a list"),
        ({"status": {"exact": ["OPEN"]}}, "exact takes a single value"),
        ({"status": {"exact": "open"}}, "takes one of: OPEN, DONE"),
        ({"status": {"inList": ["OPEN", "other"]}}, "takes one of: OPEN, DONE"),
        ({"status": {}}, "needs one or more of"),
        (["status"], "object keyed by field"),
    ):
        with pytest.raises(ToolError, match=message):
            query._variables({"filter": requested})


def test_filter_fields_need_a_resource_list_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """Filters compile only onto a resource's list root, for a field it filters."""

    schemas = _FakeSchemas((_resource("probes"),))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    server = FastMCP(name="resource-filter-refusals")
    listing = GraphQLTool(
        operation="probes", name="list_probes", fields=("sqid",), limit_arg="limit", description="List.",
        schema="console",
    )

    with pytest.raises(ImproperlyConfigured, match="offers no list filter on 'secret'"):
        register_graphql_tools(server, [replace(listing, filter_fields=("secret",))])
    # The title only matches text (iContains), which a list filter does not offer.
    with pytest.raises(ImproperlyConfigured, match="offers no list filter on 'title'"):
        register_graphql_tools(server, [replace(listing, filter_fields=("title",))])
    with pytest.raises(ImproperlyConfigured, match="apply only to a list query"):
        register_graphql_tools(server, [GraphQLTool(
            operation="probes_by_pk", name="read_probe", fields=("sqid",), id_arg="id",
            description="Read.", schema="console", filter_fields=("status",),
        )])


def test_view_defaults_declare_an_optional_nullable_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """A binding by model label publishes its resource's REBAC type and keeps null as the unbound choice."""

    schemas = _FakeSchemas((_resource("probes"),))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    server = FastMCP(name="resource-view-defaults")
    listing = GraphQLTool(
        operation="probes", name="list_probes", fields=("sqid",), limit_arg="limit", args=("offset",),
        description="List.", schema="console", view_defaults={"offset": "agents.Probes"},
    )
    register_graphql_tools(server, [listing])
    tool = _tool_map(server)["list_probes"]

    assert tool.meta == {"angee": {"execution_context": "actor", VIEW_DEFAULTS_META: {"offset": "tests/probes"}}}
    assert tool_view_defaults(tool) == {"offset": "tests/probes"}
    assert require_actor_tool(tool) is True
    assert tool.parameters["properties"]["offset"] == {"type": ["integer", "null"]}
    assert "offset" not in tool.parameters["required"]
    with pytest.raises(ImproperlyConfigured, match=r"view_defaults \['sqid'\] must name optional arguments"):
        register_graphql_tools(server, [GraphQLTool(
            operation="probes_by_pk", name="read_probe", fields=("sqid",), id_arg="id",
            description="Read.", schema="console", view_defaults={"sqid": "agents.Probes"},
        )])
    with pytest.raises(ImproperlyConfigured, match=r"view_defaults name \['agents.Ghost'\], which console exposes"):
        register_graphql_tools(server, [replace(listing, name="list_ghosts", view_defaults={"offset": "agents.Ghost"})])


def test_generated_query_limits_and_search_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    """The compiler advertises/enforces <=50 and maps search to a Hasura where expression."""

    schemas = _FakeSchemas((_resource("probes"),))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    specs, _catalogue = resource_tool_specs(schemas)  # type: ignore[arg-type]
    server = FastMCP(name="resource-limit-test")
    register_graphql_tools(server, list(specs))
    query = _tool_map(server)["query_probes"]
    assert isinstance(query, _CompiledTool)
    assert query.op_type == "query"
    assert query.tags == {RESOURCE_READER_TOOL_TAG}

    assert query.parameters["properties"]["limit"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_QUERY_LIMIT,
        "default": DEFAULT_QUERY_LIMIT,
        "description": "Maximum rows to return.",
    }
    assert query._variables({"offset": 4}) == {"limit": DEFAULT_QUERY_LIMIT, "offset": 4}
    assert query._variables({"limit": 5, "offset": 1, "search": "needle"}) == {
        "limit": 5,
        "where": {
            "_or": [
                {"title": {"_ilike": "%needle%"}},
                {"body": {"_ilike": "%needle%"}},
            ]
        },
        "offset": 1,
    }
    with pytest.raises(ToolError, match="must not exceed 50"):
        query._variables({"limit": 51, "offset": 0})


def test_resource_registrar_adds_honest_catalogue_and_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MCP addon's explicit registrar contributes catalogue plus generated tools."""

    schemas = _FakeSchemas((_resource("probes"),))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    server = FastMCP(name="resource-registration-test")

    register_resource_tools(server)

    tools = _tool_map(server)
    assert set(tools) == {"list_resources", "query_probes", "read_probes"}
    assert tools["list_resources"].annotations.readOnlyHint is True
    assert tools["list_resources"].annotations.openWorldHint is False
    assert all(tool.meta == ACTOR_EXECUTION_META and require_actor_tool(tool) for tool in tools.values())
    assert tools["list_resources"].tags == {ALWAYS_LOADED_TOOL_TAG, RESOURCE_READER_TOOL_TAG}
    result = asyncio.run(tools["list_resources"].run({}))
    assert result.structured_content == {
        "resources": [
            {
                "name": "probes",
                "description": "probe records",
                "query_tool": "query_probes",
                "read_tool": "read_probes",
            }
        ]
    }


def test_mcp_conventional_module_owns_its_resource_tool_registrar() -> None:
    """The conventional MCP module owns the metadata-generated resource registrar."""

    from angee.mcp.mcp_tools import register
    from angee.mcp.server import tool_registrar

    assert tool_registrar(apps.get_app_config("mcp")) is register


def test_resource_without_detail_is_not_advertised() -> None:
    """A metadata contribution without both read roots cannot promise a reader pair."""

    resource = replace(_resource("partial"), roots=DataResourceRoots(list_name="partial"))
    schemas = _FakeSchemas((resource,))

    specs, catalogue = resource_tool_specs(schemas)  # type: ignore[arg-type]

    assert specs == ()
    assert catalogue == ()


def test_graphql_wire_root_is_normalized_only_for_tool_names() -> None:
    """Camel-case schema roots keep their operation but expose snake-safe grant ids."""

    resource = _resource("feedFollows")
    schemas = _FakeSchemas((resource,))

    specs, catalogue = resource_tool_specs(schemas)  # type: ignore[arg-type]

    assert [spec.operation for spec in specs] == ["feedFollows", "feedFollows_by_pk"]
    assert [spec.name for spec in specs] == ["query_feed_follows", "read_feed_follows"]
    assert catalogue[0].name == "feed_follows"


def test_resource_tool_system_check_reports_console_schema_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Django check surface converts compiler drift into a stable check error."""

    def drift() -> Any:
        raise ValueError("missing console root")

    monkeypatch.setattr("angee.mcp.resource_tools.resource_tool_specs", drift)
    errors = check_resource_tool_specs()

    assert len(errors) == 1
    assert errors[0].id == "angee.mcp.E001"
    assert "missing console root" in errors[0].msg


def test_resource_tool_system_check_compiles_every_generated_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """A summary leaf the final node cannot select fails E001, not the first turn that builds the server."""

    resource = _resource("probes")
    ghost = DataResourceFieldMetadata(name="ghost", kind="scalar", scalar="String", readable=True)
    resource = replace(resource, fields=(*resource.fields, ghost), summary_fields=("title", "ghost"))
    schemas = _FakeSchemas((resource,))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))

    errors = check_resource_tool_specs()

    assert [error.id for error in errors] == ["angee.mcp.E001"]
    assert "has no field(s) ['ghost']" in errors[0].msg


def test_generated_tools_and_check_follow_the_declared_policy_without_a_database(django_db_blocker: Any) -> None:
    """Tool shapes follow each model's composed declaration; neither generation nor E001 reads the database.

    ``parties/party`` declares ``read__notes``, ``read__first_met_note`` and
    ``read__handle_count``; the columns are non-null, so no generated projection names them.
    """

    with django_db_blocker.block():
        specs, _catalogue = resource_tool_specs()
        errors = check_resource_tool_specs()

    assert errors == []
    fields = {spec.name: spec.fields for spec in specs}
    assert "display_name" in fields["read_parties"]
    for name in ("query_parties", "read_parties"):
        assert {"notes", "first_met_note", "handle_count"}.isdisjoint(fields[name])
