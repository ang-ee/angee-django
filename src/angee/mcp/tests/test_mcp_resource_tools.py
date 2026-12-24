"""Contracts for metadata-generated MCP resource readers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

import pytest
import strawberry
import strawberry_django
from asgiref.sync import async_to_sync
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships
from rebac.backends import reset_backend
from rebac.schema import parse_zed
from rebac.testing import install_schema
from tests.scopedemo.models import Scope, ScopedDoc

from angee.graphql.data.contracts import (
    DataResourceFieldMetadata,
    DataResourceRoots,
)
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.node import AngeeNode
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon
from angee.iam.testing import create_user
from angee.mcp.graphql import (
    ACTOR_EXECUTION_META,
    DEFAULT_QUERY_LIMIT,
    MAX_QUERY_LIMIT,
    RECORD_REPRESENTATION,
    GraphQLTool,
    _CompiledTool,
    register_graphql_tools,
    require_actor_tool,
    tool_view_defaults,
)
from angee.mcp.protocol import PUBLIC_SOURCES_META, VIEW_DEFAULTS_META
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
    assert all(spec.source_label == RECORD_REPRESENTATION for spec in specs)


def test_readers_reference_rows_only_of_a_model_identified_by_a_public_id() -> None:
    """A computed resource, or one keyed by another scalar, has no record to reference."""

    resource = _resource("probes")
    integer_id = tuple(replace(field, scalar="Int") if field.name == "id" else field for field in resource.fields)

    for candidate, label in (
        (resource, RECORD_REPRESENTATION),
        (replace(resource, fields=integer_id), None),
        (replace(resource, model=None), None),
    ):
        specs, _catalogue = resource_tool_specs(_FakeSchemas((candidate,)))  # type: ignore[arg-type]
        assert [spec.source_label for spec in specs] == [label, label]


def test_record_representation_labels_by_the_projected_representation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The representation labels references only while the tool projects it; references themselves need sqid."""

    schemas = _FakeSchemas((_resource("probes"),))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    server = FastMCP(name="record-representation")
    listing = GraphQLTool(
        operation="probes", name="list_probes", fields=("sqid", "title"), limit_arg="limit", description="List.",
        schema="console", source_label=RECORD_REPRESENTATION,
    )

    register_graphql_tools(server, [listing, replace(listing, name="list_probe_bodies", fields=("sqid", "body"))])
    tools = _tool_map(server)
    assert tools["list_probes"].record_source == ("agents.ResourceToolProbe", "title")
    assert tools["list_probe_bodies"].record_source == ("agents.ResourceToolProbe", None)
    with pytest.raises(ImproperlyConfigured, match="source_label requires projected sqid"):
        register_graphql_tools(server, [replace(listing, name="unreferenced", fields=("title",))])


@strawberry_django.type(ScopedDoc)
class LinkedDocType(AngeeNode):
    """A scoped document read four ways: its title, an alias of it, a computed heading and its caption."""

    title: str
    label: str = strawberry_django.field(field_name="title")
    caption: str | None

    @strawberry.field
    def heading(self) -> str | None:
        """The title through a resolver, which no longer reads a plain text field; null where it is redacted."""

        return self.title


@strawberry.type
class UnboundedDocsQuery:
    """A curated list whose resolver returns every readable document whatever its bound."""

    @strawberry.field
    def every_doc(self, first: int = 10) -> list[LinkedDocType]:
        return cast(list[LinkedDocType], list(ScopedDoc.objects.order_by("pk")))


def _doc_policy(*, gated: str) -> str:
    """Documents a reader reads; a ``gated`` field is readable only by a secret reader."""

    gate = f"permission read__{gated} = secret_reader" if gated else ""
    return f"""
        definition auth/user {{}}
        definition scopedemo/scope {{
            relation reader: auth/user
            permission read = reader
        }}
        definition scopedemo/doc {{
            relation reader: auth/user
            relation secret_reader: auth/user
            permission read = reader + secret_reader
            {gate}
        }}
    """


@pytest.fixture
def strict_rebac(settings: Any) -> Any:
    """Enforce the installed policy for every actor, as a composed host does."""

    settings.REBAC_SUPERUSER_BYPASS = False
    settings.REBAC_STRICT_MODE = True
    settings.REBAC_FIELD_READ_MODE = "redact"
    reset_backend()
    yield
    reset_backend()


def _doc_readers(
    monkeypatch: pytest.MonkeyPatch, *, representation: str = "title", gated: str = "",
) -> dict[str, Any]:
    """Install the document policy and register the generated readers of a console document resource."""

    policy = parse_zed(_doc_policy(gated=gated))
    install_schema(policy)
    declaration = policy.get_definition("scopedemo/doc")
    for module in ("angee.mcp.graphql", "angee.mcp.resource_tools"):
        monkeypatch.setattr(f"{module}.declared_rebac_definition", lambda model: declaration)
    resource = hasura_model_resource(
        LinkedDocType, model=ScopedDoc, name="linked_docs", filterable=["id", "title"], sortable=["id"],
        aggregatable=["id"], insert=False, update=False, delete=False, record_representation=representation,
    )
    schemas = GraphQLSchemas([
        schema_addon({
            "console": {"query": (resource.query,), "types": tuple(resource.types)},
            "public": {"query": (UnboundedDocsQuery,)},
        }),
    ])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    server = FastMCP(name="linked-docs")
    register_resource_tools(server)
    return _tool_map(server)


def _docs(reader: Any, *titles: str, relation: str = "reader", caption: str | None = None) -> list[ScopedDoc]:
    """Create documents in one scope that only ``reader`` reads, through ``relation``."""

    with system_context(reason="test.mcp.linked_docs"):
        scope = Scope.objects.create(name="Linked documents")
        docs = [ScopedDoc.objects.create(scope=scope, title=title, caption=caption) for title in titles]
        write_relationships([RelationshipTuple(to_object_ref(doc), relation, to_subject_ref(reader)) for doc in docs])
    return docs


def _references(result: Any, label: Callable[[dict[str, Any]], str] = lambda row: "") -> dict[str, Any]:
    """The document references a result should publish: one per returned row, in row order, labelled by ``label``.

    The default is the empty label a reference carries when no admissible field labels it: the viewer's display
    reads the record's name.
    """

    rows = result.structured_content.get("result", [result.structured_content])
    return {PUBLIC_SOURCES_META: {"references": [
        {"model": "scopedemo.ScopedDoc", "id": row["sqid"], "label": label(row)} for row in rows
    ]}}


def _by_sqid(row: dict[str, Any]) -> str:
    return str(row["sqid"])


@pytest.mark.usefixtures("strict_rebac")
def test_query_reader_references_each_returned_row(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each row the query returns carries its record reference, labelled by the representation it projects."""

    viewer = create_user("mcp-link-reader")
    tools = _doc_readers(monkeypatch)
    docs = _docs(viewer, "Alpha", "Beta")

    with actor_context(viewer):
        result = async_to_sync(tools["query_linked_docs"].run)({})

    rows = result.structured_content["result"]
    assert sorted(rows, key=_by_sqid) == sorted(({"sqid": doc.sqid, "title": doc.title} for doc in docs), key=_by_sqid)
    assert result.meta == _references(result, lambda row: row["title"])


@pytest.mark.usefixtures("strict_rebac")
def test_reference_label_comes_from_the_declared_representation(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resource's declared display field labels its references, the one its summary row projects."""

    viewer = create_user("mcp-link-declared")
    tools = _doc_readers(monkeypatch, representation="label")
    [doc] = _docs(viewer, "Declared")

    with actor_context(viewer):
        result = async_to_sync(tools["query_linked_docs"].run)({})

    # The summary row projects only the declared field, so it alone can label the reference.
    assert result.structured_content == {"result": [{"sqid": doc.sqid, "label": "Declared"}]}
    assert result.meta == _references(result, lambda row: "Declared")


@pytest.mark.usefixtures("strict_rebac")
@pytest.mark.parametrize(
    ("representation", "gated"),
    [("heading", ""), ("title", "title")],
    ids=["computed-representation", "gated-title"],
)
def test_references_without_an_admissible_title_leave_the_label_to_the_viewer(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch, representation: str, gated: str,
) -> None:
    """A computed or field-gated representation never labels a reference: its label stays empty."""

    viewer = create_user("mcp-link-identity")
    tools = _doc_readers(monkeypatch, representation=representation, gated=gated)
    docs = _docs(viewer, "Unshown", "Also unshown")

    with actor_context(viewer):
        listed = async_to_sync(tools["query_linked_docs"].run)({})
        read = async_to_sync(tools["read_linked_docs"].run)({"sqid": docs[0].sqid})

    assert {row["sqid"] for row in listed.structured_content["result"]} == {doc.sqid for doc in docs}
    assert listed.meta == _references(listed)
    assert read.structured_content["sqid"] == docs[0].sqid
    assert read.meta == _references(read)


@pytest.mark.usefixtures("strict_rebac")
def test_a_gated_representation_the_agent_reads_never_labels_a_reference(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nullable gated representation is projected for an agent who reads it, yet its reference stays unlabelled.

    Everyone who reads the record sees a reference's label, so the viewer's display resolves the name instead.
    """

    agent = create_user("mcp-link-secret-reader")
    tools = _doc_readers(monkeypatch, representation="caption", gated="caption")
    [doc] = _docs(agent, "Titled", relation="secret_reader", caption="Gated caption")

    with actor_context(agent):
        listed = async_to_sync(tools["query_linked_docs"].run)({})
        read = async_to_sync(tools["read_linked_docs"].run)({"sqid": doc.sqid})

    assert listed.structured_content == {"result": [{"sqid": doc.sqid, "caption": "Gated caption"}]}
    assert listed.meta == _references(listed)
    assert read.structured_content["caption"] == "Gated caption"
    assert read.meta == _references(read)


@pytest.mark.usefixtures("strict_rebac")
def test_a_row_with_a_blank_title_publishes_an_empty_label(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The representation labels each row that has one; a blank row's reference carries an empty label."""

    viewer = create_user("mcp-link-blank")
    tools = _doc_readers(monkeypatch)
    titled, blank = _docs(viewer, "Titled", "")

    with actor_context(viewer):
        result = async_to_sync(tools["query_linked_docs"].run)({})

    assert {row["sqid"] for row in result.structured_content["result"]} == {titled.sqid, blank.sqid}
    assert result.meta == _references(result, lambda row: row["title"])


@pytest.mark.usefixtures("strict_rebac")
def test_an_answer_carries_at_most_the_list_limit_of_references(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generated reader's limit bounds its references; a resolver returning more still references only 50."""

    viewer = create_user("mcp-link-cap")
    tools = _doc_readers(monkeypatch)
    docs = _docs(viewer, *(f"Doc {index}" for index in range(MAX_QUERY_LIMIT + 5)))
    unbounded = GraphQLTool(
        operation="every_doc", name="every_doc", fields=("sqid", "title"), limit_arg="first",
        source_label="title", description="List every document.",
    )
    server = FastMCP(name="linked-docs-unbounded")
    register_graphql_tools(server, [unbounded])

    with actor_context(viewer):
        bounded = async_to_sync(tools["query_linked_docs"].run)({"limit": MAX_QUERY_LIMIT})
        overflowing = async_to_sync(_tool_map(server)["every_doc"].run)({"first": 1})

    assert len(bounded.structured_content["result"]) == MAX_QUERY_LIMIT
    assert bounded.meta == _references(bounded, lambda row: row["title"])
    # The resolver ignores its bound: every row returns, and only the first 50 are referenced.
    assert overflowing.structured_content["result"] == [{"sqid": doc.sqid, "title": doc.title} for doc in docs]
    assert overflowing.meta == {PUBLIC_SOURCES_META: {"references": [
        {"model": "scopedemo.ScopedDoc", "id": doc.sqid, "label": doc.title} for doc in docs[:MAX_QUERY_LIMIT]
    ]}}


@pytest.mark.usefixtures("strict_rebac")
def test_read_reader_references_its_single_record(transactional_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A read returns one record and publishes exactly its reference."""

    viewer = create_user("mcp-link-single")
    tools = _doc_readers(monkeypatch)
    first, _second = _docs(viewer, "First", "Second")

    with actor_context(viewer):
        result = async_to_sync(tools["read_linked_docs"].run)({"sqid": first.sqid})

    assert result.structured_content is not None
    assert result.structured_content["sqid"] == first.sqid
    assert result.meta == {PUBLIC_SOURCES_META: {"references": [
        {"model": "scopedemo.ScopedDoc", "id": first.sqid, "label": "First"},
    ]}}


@pytest.mark.usefixtures("strict_rebac")
def test_rows_the_actor_cannot_read_are_never_referenced(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Links come only from the actor-scoped rows a tool returned, so a hidden record has none."""

    viewer = create_user("mcp-link-viewer")
    owner = create_user("mcp-link-owner")
    tools = _doc_readers(monkeypatch)
    [visible] = _docs(viewer, "Visible")
    [hidden] = _docs(owner, "Hidden")

    with actor_context(viewer):
        listed = async_to_sync(tools["query_linked_docs"].run)({})
        searched = async_to_sync(tools["query_linked_docs"].run)({"search": "Hidden"})
        with pytest.raises(ToolError, match="No matching record"):
            async_to_sync(tools["read_linked_docs"].run)({"sqid": hidden.sqid})
    with actor_context(owner):
        owned = async_to_sync(tools["query_linked_docs"].run)({})

    assert listed.structured_content == {"result": [{"sqid": visible.sqid, "title": "Visible"}]}
    assert listed.meta == _references(listed, lambda row: "Visible")
    assert searched.structured_content == {"result": []}
    assert searched.meta is None
    # Positive control: the owner reads the hidden record, so its own query references it.
    assert owned.structured_content == {"result": [{"sqid": hidden.sqid, "title": "Hidden"}]}
    assert owned.meta == _references(owned, lambda row: "Hidden")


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
