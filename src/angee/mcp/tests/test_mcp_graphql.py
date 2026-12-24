"""MCP GraphQL compilation, nested projection and actor-scoped read contracts.

Builds a tiny Strawberry schema shaped like the knowledge ``read_page`` projection
(a nullable nested object, a nested list, a list of objects) and drives the compiler
in :mod:`angee.mcp.graphql` directly, so the assertions cover the document rendering,
output schema, and row projection without standing up the full discovery schema.
Native scoped documents also exercise the synthetic-request MCP execution boundary.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
import strawberry
import strawberry_django
from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connection, transaction
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware.tool_injection import ToolInjectionMiddleware
from fastmcp.tools import Tool, ToolResult
from graphql import (
    GraphQLArgument,
    GraphQLError,
    GraphQLField,
    GraphQLInt,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLString,
    graphql_sync,
)
from rebac import (
    LocalBackend,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    backend,
    current_actor,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.models import PermissionAuditEvent
from rebac.schema import parse_zed
from rebac.testing import install_schema
from strawberry.schema.config import StrawberryConfig
from tests.scopedemo.models import Scope, ScopedDoc

from angee.graphql.actions import ActionResult, action_guard, session_user
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.node import AngeeNode
from angee.graphql.relations import actor_scoped_to_one
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from angee.mcp import graphql as mcp_graphql
from angee.mcp import mcp_tools, server
from angee.mcp.checks import check_actor_tool_contracts
from angee.mcp.graphql import (
    ACTION_RESULT,
    ACTOR_EXECUTION_META,
    RECORD_REPRESENTATION,
    GraphQLTool,
    _compile,
    execute_under_actor,
    register_graphql_tools,
)
from angee.mcp.protocol import PUBLIC_SOURCES_META
from angee.mcp.testing.tools import mounted_client
from mcp.types import ToolAnnotations


@pytest.mark.parametrize("custom_default", [False, True])
def test_domain_arguments_and_non_null_defaults_execute_without_breaking_registry(
    monkeypatch: pytest.MonkeyPatch, custom_default: bool,
) -> None:
    """Named ids use args; non-literal scalar defaults stay owned by the schema."""
    scalar = GraphQLScalarType("Settings", serialize=lambda value: value) if custom_default else GraphQLInt
    default = {"enabled": True} if custom_default else 8
    item = GraphQLObjectType("Item", {"id": GraphQLField(GraphQLString), "value": GraphQLField(scalar)})
    schema = GraphQLSchema(query=GraphQLObjectType("Query", {"item": GraphQLField(
        item,
        args={"message_id": GraphQLArgument(GraphQLNonNull(GraphQLString)),
              "value": GraphQLArgument(GraphQLNonNull(scalar), default_value=default)},
        resolve=lambda source, info, message_id, value: {"id": message_id, "value": value},
    )}))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(
        lambda cls: SimpleNamespace(graphql_schema=lambda name: schema),
    ))
    spec = GraphQLTool(operation="item", name="read_item", fields=("sqid", "value"),
                       description="Read an item.", args=("message_id", "value"))
    server = FastMCP(name="defaults")
    register_graphql_tools(server, [spec, GraphQLTool(
        operation="item", name="read_other_item", fields=("sqid",), description="Read another item.",
        args=("message_id", "value"),
    )])
    assert len(async_to_sync(server.list_tools)()) == 2
    tool = _compile(spec)
    assert tool.parameters["required"] == ["message_id"]
    result = graphql_sync(schema, tool.document, variable_values=tool._variables({"message_id": "msg_example"}))
    assert result.errors is None
    assert result.data == {"item": {"id": "msg_example", "value": default}}
    if not custom_default:
        result = graphql_sync(schema, tool.document,
                              variable_values=tool._variables({"message_id": "msg_example", "value": 3}))
        assert result.errors is None
        assert result.data["item"]["value"] == 3


@strawberry.type
class ReportValue:
    amount: Decimal


@strawberry.type
class ScalarQuery:
    @strawberry.field
    def scalar_value(self, report_date: date, minimum: Decimal) -> ReportValue:
        assert report_date == date(2026, 11, 1)
        return ReportValue(amount=minimum)


def test_date_and_decimal_use_native_string_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = strawberry.Schema(query=ScalarQuery, config=StrawberryConfig(auto_camel_case=False))
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(
        lambda cls: SimpleNamespace(graphql_schema=lambda name: schema._schema),
    ))
    tool = _compile(GraphQLTool(
        operation="scalar_value",
        name="scalar_value",
        fields=("amount",),
        args=("report_date", "minimum"),
        description="Read the invented exact amount as of the given date.",
    ))
    assert tool.parameters["properties"] == {"report_date": {"type": "string"}, "minimum": {"type": "string"}}
    variables = tool._variables({"report_date": "2026-11-01", "minimum": "123.45"})
    result = graphql_sync(schema._schema, tool.document, variable_values=variables)
    assert result.errors is None
    assert result.data == {"scalar_value": {"amount": "123.45"}}


@strawberry.type
class AnchorT:
    """A third object level — only reachable by an (illegal) depth-3 projection."""

    href: str


@strawberry.type
class OutlineEntryT:
    level: int
    text: str
    slug: str
    anchor: AnchorT | None


@strawberry.type
class MarkdownT:
    body: str
    body_hash: str
    outline: list[OutlineEntryT] = strawberry.field(description="Headings in document order.")


@strawberry.type
class BacklinkT:
    page: strawberry.ID
    title: str
    display_text: str


@strawberry.type
class PageT:
    id: strawberry.ID = strawberry.field(description="Public identity of the page.")
    title: str = strawberry.field(description="Title as stored in the source.")
    kind: str
    markdown: MarkdownT | None = strawberry.field(description="Markdown source and its revision.")
    backlinks: list[BacklinkT]


@strawberry.type
class PageQuery:
    @strawberry.field
    def page(self, id: strawberry.ID) -> PageT | None:
        """Stub root field — only its signature/return type is introspected."""

        del id
        return None


@strawberry.type
class PageResultsT:
    results: list[PageT]


@strawberry.type
class CollectionQuery:
    @strawberry.field
    def pages(self, first: int = 10) -> list[PageT]:
        return []

    @strawberry.field
    def page_results(self, first: int = 10) -> PageResultsT:
        return PageResultsT(results=[])


@strawberry.type
class CollectionMutation:
    @strawberry.mutation
    def bulk_action(self) -> list[ActionResult]:
        return []


@pytest.fixture
def collection_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    schemas = GraphQLSchemas([
        SchemaAddon({"public": {"query": (CollectionQuery,), "mutation": (CollectionMutation,)}}),
    ])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))


@pytest.mark.usefixtures("collection_schema")
@pytest.mark.parametrize("operation", ["pages", "page_results"])
@pytest.mark.parametrize("limit_arg", [None, ""])
def test_list_queries_require_a_bound(operation: str, limit_arg: str | None) -> None:
    spec = GraphQLTool(
        operation=operation, name="list_pages", fields=("sqid",), description="List pages.", limit_arg=limit_arg,
    )
    with pytest.raises(ImproperlyConfigured, match="must declare limit_arg"):
        _compile(spec)


@pytest.mark.usefixtures("collection_schema")
def test_bulk_mutation_does_not_require_a_query_bound() -> None:
    spec = GraphQLTool(
        operation="bulk_action", name="bulk_action", fields=ACTION_RESULT, description="Act on selected rows.",
    )
    tool = _compile(spec)
    assert tool.op_type == "mutation"
    assert tool.is_list
    assert tool._variables({}) == {}
    assert set(tool.output_schema["properties"]["result"]["items"]["properties"]) == set(ACTION_RESULT)
    with pytest.raises(ImproperlyConfigured, match="source_label requires a query"):
        _compile(replace(spec, source_label="message"))


@pytest.fixture
def caller_schema(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any]]:
    observed = []

    @strawberry.type
    class CallerActions:
        @strawberry.mutation
        def inspect_caller(self, info: strawberry.Info) -> ActionResult:
            observed.append((info.context.request.user, current_actor()))
            return ActionResult(ok=True, message="Caller inspected.")

        @strawberry.mutation
        def write_without_payload(self) -> ActionResult | None:
            ContentType.objects.create(app_label="mutation", model="written")
            return None

        @strawberry.mutation
        @action_guard("Caller refused.")
        def require_caller(self, info: strawberry.Info) -> ActionResult:
            observed.append((session_user(info), current_actor()))
            return ActionResult(ok=True, message="Caller authenticated.")

    schemas = GraphQLSchemas([
        SchemaAddon({"public": {"query": (PageQuery,), "mutation": (CallerActions,)}}),
    ])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    return observed


@pytest.mark.parametrize("user_actor", [True, False])
def test_action_request_user_matches_ambient_caller(
    transactional_db: None, caller_schema: list[tuple[Any, Any]], user_actor: bool,
) -> None:
    user = create_user("mcp-action-caller")
    actor = to_subject_ref(user) if user_actor else SubjectRef.parse("auth/group:non-user#member")
    tool = _compile(GraphQLTool(
        operation="inspect_caller", name="inspect_caller", fields=ACTION_RESULT, description="Inspect the caller.",
    ))
    with actor_context(actor):
        result = async_to_sync(tool.run)({}).structured_content
    assert result["ok"] is True
    request_user, ambient = caller_schema.pop()
    assert ambient == actor
    if user_actor:
        assert request_user == user
        assert to_subject_ref(request_user) == ambient
    else:
        assert isinstance(request_user, AnonymousUser)
        assert not request_user.is_authenticated


def test_action_tool_denies_inactive_user(transactional_db: None, caller_schema: list[tuple[Any, Any]]) -> None:
    user = create_user("mcp-inactive-caller")
    tool = _compile(GraphQLTool(
        operation="require_caller", name="require_caller", fields=ACTION_RESULT, description="Require a caller.",
    ))
    with actor_context(user):
        assert async_to_sync(tool.run)({}).structured_content["ok"] is True
    caller_schema.clear()
    with system_context(reason="test.mcp.action.deactivate"):
        user.is_active = False
        user.save(update_fields=["is_active"])
    with actor_context(user), pytest.raises(ToolError, match="permission"):
        async_to_sync(tool.run)({})
    assert caller_schema == []


@pytest.fixture
def tiny_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point ``GraphQLSchemas.from_discovery`` at a one-bucket schema of the types above."""

    schemas = GraphQLSchemas([SchemaAddon({"public": {"query": (PageQuery,)}})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))


_NESTED_FIELDS = (
    "sqid",
    "title",
    "kind",
    ("markdown", ("body", "body_hash", ("outline", ("level", "text", "slug")))),
    ("backlinks", ("page", "title", "display_text")),
)


def _read_page(fields: tuple[Any, ...] = _NESTED_FIELDS) -> GraphQLTool:
    return GraphQLTool(
        operation="page",
        name="read_page",
        fields=fields,
        id_arg="id",
        description="Read one page by sqid.",
    )


@pytest.mark.usefixtures("tiny_schema")
@pytest.mark.parametrize(
    ("fields", "label", "metadata", "message"),
    [
        (("title",), "title", {}, "projected sqid"),
        (_NESTED_FIELDS, "backlinks", {}, "a string label"),
        (_NESTED_FIELDS, "title", {PUBLIC_SOURCES_META: ("title",)}, "without explicit source metadata"),
        (_NESTED_FIELDS, "title", {}, "Django-backed query result"),
        (_NESTED_FIELDS, RECORD_REPRESENTATION, {}, "data resource's list or detail root"),
    ],
)
def test_record_source_declaration_validation(fields, label, metadata, message) -> None:
    with pytest.raises(ImproperlyConfigured, match=message):
        _compile(replace(_read_page(fields), source_label=label, result_metadata=metadata))


@pytest.mark.usefixtures("tiny_schema")
def test_flat_spec_still_compiles() -> None:
    """A scalar-only spec keeps the flat behavior: a flat selection and flat projection."""

    compiled = _compile(_read_page(fields=("sqid", "title", "kind")))

    assert compiled.document == "query ($id: ID!) { page(id: $id) { id title kind } }"
    assert compiled._project({"id": "P1", "title": "Hi", "kind": "note"}) == {
        "sqid": "P1",
        "title": "Hi",
        "kind": "note",
    }
    assert compiled.output_schema is not None
    assert compiled.output_schema["properties"]["sqid"] == {
        "type": "string", "description": "Public identity of the page.",
    }
    assert compiled.annotations.openWorldHint is False


@pytest.mark.usefixtures("tiny_schema")
def test_graphql_spec_can_explicitly_declare_open_world() -> None:
    """The compiler owns both protocol posture hints and permits an explicit external query."""

    compiled = _compile(replace(_read_page(), open_world=True))

    assert compiled.annotations.readOnlyHint is True
    assert compiled.annotations.openWorldHint is True


def test_actor_tool_system_check_names_a_missing_posture_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed third-party registrar fails manage.py check before a turn lists tools."""

    server = FastMCP(name="invalid-actor-tool")
    server.add_tool(Tool.from_function(
        lambda: "ok",
        name="missing_open_world_posture",
        annotations=ToolAnnotations(readOnlyHint=True),
        meta=ACTOR_EXECUTION_META,
    ))
    monkeypatch.setattr("angee.mcp.checks.mcp_server", lambda: server)

    errors = check_actor_tool_contracts()

    assert len(errors) == 1
    assert errors[0].id == "angee.mcp.E002"
    assert "missing_open_world_posture" in errors[0].msg
    assert "openWorldHint" in errors[0].msg


@pytest.mark.usefixtures("tiny_schema")
def test_nested_spec_compiles_to_a_nested_document() -> None:
    """A depth-2 spec renders ``wire { children }`` with the schema's own wire names."""

    compiled = _compile(_read_page())

    # Angee builds schemas with a snake_case name converter (``hasura_config``), so the
    # wire names the compiler emits stay snake_case — children resolve their own wire.
    assert compiled.document == (
        "query ($id: ID!) { page(id: $id) { "
        "id title kind "
        "markdown { body body_hash outline { level text slug } } "
        "backlinks { page title display_text } "
        "} }"
    )


@pytest.mark.usefixtures("tiny_schema")
def test_nested_output_schema_describes_projected_graphql_fields() -> None:
    """FastMCP advertises GraphQL field descriptions with the projected shape."""

    schema = _compile(_read_page()).to_mcp_tool().outputSchema
    assert schema is not None
    properties = schema["properties"]

    assert properties["sqid"] == {"type": "string", "description": "Public identity of the page."}
    assert properties["title"] == {"type": "string", "description": "Title as stored in the source."}
    assert properties["kind"] == {"type": "string"}
    # A page without a Markdown body answers null: the nullable child lists null among its types, so a binding
    # path still reads its properties.
    assert properties["markdown"] == {
        "type": ["object", "null"],
        "description": "Markdown source and its revision.",
        "properties": {
            "body": {"type": "string"},
            "body_hash": {"type": "string"},
            "outline": {
                "type": "array",
                "description": "Headings in document order.",
                "items": {
                    "type": "object",
                    "properties": {
                        "level": {"type": "integer"},
                        "text": {"type": "string"},
                        "slug": {"type": "string"},
                    },
                },
            },
        },
    }
    assert properties["backlinks"] == {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "page": {"type": "string"},
                "title": {"type": "string"},
                "display_text": {"type": "string"},
            },
        },
    }


@pytest.mark.usefixtures("tiny_schema")
def test_project_shapes_a_nested_row() -> None:
    """Projection recurses: id→sqid, wire→snake child keys, list per-element."""

    compiled = _compile(_read_page())
    row = {
        "id": "PAGE1",
        "title": "Hello",
        "kind": "note",
        "markdown": {
            "body": "# Hi\n\nbody",
            "body_hash": "abc123",
            "outline": [
                {"level": 1, "text": "Hi", "slug": "hi"},
                {"level": 2, "text": "Body", "slug": "body"},
            ],
        },
        "backlinks": [{"page": "PAGE2", "title": "Other", "display_text": "see here"}],
    }

    assert compiled._project(row) == {
        "sqid": "PAGE1",
        "title": "Hello",
        "kind": "note",
        "markdown": {
            "body": "# Hi\n\nbody",
            "body_hash": "abc123",
            "outline": [
                {"level": 1, "text": "Hi", "slug": "hi"},
                {"level": 2, "text": "Body", "slug": "body"},
            ],
        },
        "backlinks": [{"page": "PAGE2", "title": "Other", "display_text": "see here"}],
    }


@pytest.mark.usefixtures("tiny_schema")
def test_project_handles_nullable_object_and_empty_list() -> None:
    """A null single object stays null; a missing list projects to an empty list."""

    compiled = _compile(_read_page())

    assert compiled._project({"id": "P", "title": "t", "kind": "k", "markdown": None}) == {
        "sqid": "P",
        "title": "t",
        "kind": "k",
        "markdown": None,
        "backlinks": [],
    }


@pytest.mark.usefixtures("tiny_schema")
def test_depth_over_two_fails_fast() -> None:
    """A third object level (markdown → outline → anchor) is rejected at compile time."""

    deep = (
        "sqid",
        ("markdown", (("outline", (("anchor", ("href",)),)),)),
    )
    with pytest.raises(ImproperlyConfigured, match="nests deeper than the 2-level limit"):
        _compile(_read_page(fields=deep))


@pytest.mark.usefixtures("tiny_schema")
def test_unknown_nested_child_fails_fast() -> None:
    """An unknown child on a nested object is named at compile time, not at runtime."""

    bad = ("sqid", ("markdown", ("body", "nonexistent")))
    with pytest.raises(ImproperlyConfigured, match="has no field"):
        _compile(_read_page(fields=bad))


def test_module_exposes_project_row_helper() -> None:
    """``project_row`` is the public projection seam downstream stages reuse."""

    assert callable(mcp_graphql.project_row)


@strawberry_django.type(Scope)
class McpScopeType(AngeeNode):
    name: strawberry.auto


@strawberry_django.type(ScopedDoc)
class McpDocType(AngeeNode):
    title: str | None
    label: str | None = strawberry_django.field(field_name="title")
    scope: McpScopeType | None = actor_scoped_to_one("scope")


def test_mcp_reads_conceal_gated_fields_rows_totals_and_group_keys(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch, settings: Any,
) -> None:
    """G3/G5 hold through the actual MCP execution and actor binding."""

    settings.REBAC_SUPERUSER_BYPASS = False
    settings.REBAC_STRICT_MODE = True
    # Bare test settings omit this base autoconfig default; match composed hosts.
    settings.REBAC_FIELD_READ_MODE = "redact"
    viewer = create_user("mcp-reader")
    owner = create_user("mcp-owner")
    assert not viewer.is_superuser and not viewer.is_staff
    reset_backend()
    active = backend()
    assert isinstance(active, LocalBackend)
    policy = parse_zed("""
        definition auth/user {}
        definition scopedemo/scope {
            relation reader: auth/user
            permission read = reader
        }
        definition scopedemo/doc {
            relation reader: auth/user
            relation secret_reader: auth/user
            permission read = reader + secret_reader
            permission read__title = secret_reader
        }
    """)
    install_schema(policy)
    try:
        resource = hasura_model_resource(
            McpDocType, model=ScopedDoc, name="mcp_docs",
            filterable=["id", "scope"], sortable=["id"], aggregatable=["id"], groupable=["scope"],
            insert=False, update=False, delete=False,
        )
        schemas = GraphQLSchemas([
            SchemaAddon({"public": {"query": (resource.query,), "types": tuple(resource.types)}}),
        ])
        monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
        with system_context(reason="MCP hidden-read fixture"):
            visible_scope = Scope.objects.create(name="Visible scope")
            hidden_scope = Scope.objects.create(name="Hidden parent")
            hidden_row_scope = Scope.objects.create(name="Only the hidden row uses this group")
            visible = ScopedDoc.objects.create(scope=visible_scope, title="Gated visible title")
            redacted_parent = ScopedDoc.objects.create(scope=hidden_scope, title="Gated nested title")
            hidden = ScopedDoc.objects.create(scope=hidden_row_scope, title="Hidden row title")
            write_relationships([
                *(RelationshipTuple(to_object_ref(row), "reader", to_subject_ref(viewer))
                  for row in (visible_scope, hidden_row_scope, visible, redacted_parent)),
                *(RelationshipTuple(to_object_ref(row), "reader", to_subject_ref(owner))
                  for row in (visible_scope, hidden_scope, hidden_row_scope)),
                *(RelationshipTuple(to_object_ref(row), "secret_reader", to_subject_ref(owner))
                  for row in (visible, redacted_parent, hidden)),
            ])
        document = """
            query HiddenReads($id: String!) {
              detail: mcp_docs_by_pk(id: $id) { id title }
              rows: mcp_docs { id title scope { id name } }
              totals: mcp_docs_aggregate { aggregate { count } }
              groups: mcp_docs_groups(group_by: [{field: SCOPE}]) {
                key { scope_id }
                aggregate { count }
              }
            }
        """
        declaration = policy.get_definition("scopedemo/doc")
        monkeypatch.setattr(mcp_graphql, "declared_rebac_definition", lambda model: declaration)
        spec = GraphQLTool(
            operation="mcp_docs", name="mcp_docs", fields=("sqid", "title", "label", "display_name"),
            limit_arg="limit", description="Read scoped documents.",
        )
        for label in ("title", "label"):
            with pytest.raises(ImproperlyConfigured, match="text field every record reader may read"):
                _compile(replace(spec, source_label=label))
        with pytest.raises(ImproperlyConfigured, match="must directly read a Django text field"):
            _compile(replace(spec, source_label="display_name"))

        tool = _compile(replace(spec, fields=("sqid", "title")))
        with actor_context(viewer):
            data = async_to_sync(execute_under_actor)("public", document, {"id": hidden.sqid})
            redacted = async_to_sync(tool.run)({})
        assert data["detail"] is None
        assert {row["id"]: row for row in data["rows"]} == {
            visible.sqid: {
                "id": visible.sqid, "title": None,
                "scope": {"id": visible_scope.sqid, "name": "Visible scope"},
            },
            redacted_parent.sqid: {
                "id": redacted_parent.sqid, "title": None,
                "scope": {"id": hidden_scope.sqid, "name": None},
            },
        }
        assert data["totals"] == {"aggregate": {"count": 2}}
        assert {row["key"]["scope_id"]: row["aggregate"]["count"] for row in data["groups"]} == {
            visible_scope.sqid: 1, hidden_scope.sqid: 1,
        }
        assert redacted.meta is None
        assert redacted.structured_content is not None
        assert {row["sqid"]: row["title"] for row in redacted.structured_content["result"]} == {
            visible.sqid: None, redacted_parent.sqid: None,
        }
        # Positive control: the same entry point exposes the data when its actor holds the grants.
        with actor_context(owner):
            readable = async_to_sync(execute_under_actor)("public", document, {"id": hidden.sqid})
            private = async_to_sync(tool.run)({"limit": 1})
        assert readable["detail"] == {"id": hidden.sqid, "title": "Hidden row title"}
        assert all(row["title"] is not None and row["scope"] is not None for row in readable["rows"])
        assert readable["totals"] == {"aggregate": {"count": 3}}
        assert private.structured_content is not None
        [private_row] = private.structured_content["result"]
        assert private_row["title"] in {visible.title, redacted_parent.title, hidden.title}
        assert private.meta is None
        assert {row["key"]["scope_id"] for row in readable["groups"]} == {
            visible_scope.sqid, hidden_scope.sqid, hidden_row_scope.sqid,
        }
    finally:
        reset_backend()



@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mutation", [False, True])
def test_mcp_cold_schema_can_use_orm_and_only_mutations_hold_an_outer_transaction(
    mutation: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, bool]] = []

    def execute(document, **kwargs):
        seen.append(("execute", connection.in_atomic_block))
        return SimpleNamespace(data={"operation": True}, errors=None)

    def build(bucket: str) -> SimpleNamespace:
        assert bucket == "public"
        # Simulate a cold schema import that touches Django's synchronous database API.
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        seen.append(("build", connection.in_atomic_block))
        return SimpleNamespace(execute_sync=execute)

    schemas = SimpleNamespace(build=build)
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    document = "mutation { operation }" if mutation else "query { operation }"
    result = async_to_sync(execute_under_actor)("public", document)
    assert result == {"operation": True}
    assert seen == [("build", False), ("execute", mutation)]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("phase", ["build", "actor"])
def test_mcp_query_database_error_preserves_the_callers_write(settings, phase):
    settings.REBAC_AUDIT_BYPASSES = True
    user = create_user("mcp-query-caller")

    def fail_audit(execute, sql, params, many, context):
        if sql.startswith("INSERT") and PermissionAuditEvent._meta.db_table in sql:
            raise OperationalError("audit unavailable")
        return execute(sql, params, many, context)

    def build():
        if phase == "build":
            with system_context(reason="test.mcp.cold_schema"):
                pytest.fail("Expected an audit insert during schema construction")
        return strawberry.Schema(query=PageQuery)

    with actor_context(user), transaction.atomic():
        before = ContentType.objects.create(app_label="caller", model="before")
        with connection.execute_wrapper(fail_audit), pytest.raises(OperationalError, match="audit unavailable"):
            mcp_graphql._execute_sync(build, "{ page }", None)
    assert ContentType.objects.filter(pk=before.pk).exists()


def test_mcp_cold_schema_error_recycles_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def build(bucket: str) -> None:
        seen.append("build")
        raise ValueError("Broken schema.")

    schemas = SimpleNamespace(build=build)
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    monkeypatch.setattr(mcp_graphql, "close_old_connections", lambda: seen.append("recycle"))

    with pytest.raises(ValueError, match="Broken schema"):
        async_to_sync(execute_under_actor)("public", "query { operation }")
    assert seen == ["recycle", "build", "recycle"]


def test_a_stale_revision_tells_the_agent_to_read_again() -> None:
    from graphql import GraphQLError

    from angee.mcp.graphql import _tool_error

    stale = GraphQLError("STALE_REVISION", extensions={"code": "STALE_REVISION", "current_revision": 4})
    gone = GraphQLError("STALE_REVISION", extensions={"code": "STALE_REVISION", "current_revision": None})
    assert str(_tool_error(stale)) == "The record changed since it was read: its revision is now 4. Read it again."
    assert str(_tool_error(gone)) == "The record no longer exists."


def test_a_refusal_keeps_its_public_cause_and_an_internal_error_stays_generic() -> None:
    from graphql import GraphQLError

    from angee.mcp.graphql import _tool_error

    form = GraphQLError("Title is required.", extensions={
        "code": "VALIDATION", "validationErrors": {}, "formErrors": ["Title is required."],
    })
    refused = GraphQLError("The parent page is archived.", path=["create_page"], extensions={"code": "BAD_USER_INPUT"})
    echoed = GraphQLError("Variable '$title' got invalid value 'secret'.", extensions={"code": "BAD_USER_INPUT"})
    internal = GraphQLError("Internal server error.", path=["create_page"], extensions={"code": "INTERNAL"})
    assert str(_tool_error(form)) == "Invalid input: Title is required."
    assert str(_tool_error(refused)) == "The parent page is archived."
    assert str(_tool_error(echoed)) == "The operation could not be completed."
    assert str(_tool_error(internal)) == "The operation could not be completed."


@pytest.fixture
def mutation(transactional_db):
    rows = ContentType.objects

    def run(effect=lambda: None, *, errors=None):
        def execute(document, **kwargs):
            rows.create(app_label="mutation", model="mutated")
            effect()
            return SimpleNamespace(data={"write": True}, errors=errors)

        schema = SimpleNamespace(execute_sync=execute)
        return mcp_graphql._execute_sync(lambda: schema, "mutation { write }", None)

    return run, rows


@pytest.mark.parametrize("manual", [False, True])
def test_mutation_must_own_its_transaction(mutation, manual):
    run, rows = mutation
    if manual:
        transaction.set_autocommit(False)
        try:
            with pytest.raises(ImproperlyConfigured):
                run()
        finally:
            transaction.rollback()
            transaction.set_autocommit(True)
    else:
        with transaction.atomic(), pytest.raises(ImproperlyConfigured):
            run()
    assert not rows.filter(app_label="mutation", model="mutated").exists()


def test_silent_rollback_is_not_a_success(mutation):
    run, rows = mutation
    with mcp_graphql.mutation_boundary() as boundary, pytest.raises(ToolError) as caught:
        run(lambda: transaction.set_rollback(True))
    assert str(caught.value) == mcp_graphql.MUTATION_NOT_SAVED
    assert boundary.outcome is mcp_graphql.MutationOutcome.ROLLED_BACK
    assert not rows.filter(app_label="mutation", model="mutated").exists()


def test_failure_after_commit_is_saved_unreadable(mutation):
    run, rows = mutation

    def fail():
        raise ValueError("callback")

    with mcp_graphql.mutation_boundary() as boundary, pytest.raises(ToolError) as caught:
        run(lambda: transaction.on_commit(fail))
    assert str(caught.value) == mcp_graphql.MUTATION_SAVED_UNREADABLE
    assert boundary.outcome is mcp_graphql.MutationOutcome.COMMITTED
    assert rows.filter(app_label="mutation", model="mutated").exists()


def test_unconfirmed_commit_is_uncertain(monkeypatch, mutation):
    run, _ = mutation

    def fail():
        raise OperationalError("connection lost")

    with (
        monkeypatch.context() as context,
        mcp_graphql.mutation_boundary() as boundary,
        pytest.raises(ToolError) as caught,
    ):
        context.setattr(connection, "commit", fail)
        run()
    assert str(caught.value) == mcp_graphql.MUTATION_UNCONFIRMED
    assert boundary.outcome is mcp_graphql.MutationOutcome.SENT


def test_guard_refusal_rolls_back_the_mutation(mutation):
    run, rows = mutation

    def refuse():
        assert connection.in_atomic_block and rows.filter(app_label="mutation", model="mutated").exists()
        raise ToolError("guard")

    with mcp_graphql.mutation_boundary(refuse) as boundary, pytest.raises(ToolError, match="guard"):
        run()
    assert boundary.outcome is mcp_graphql.MutationOutcome.ROLLED_BACK
    assert not rows.filter(app_label="mutation", model="mutated").exists()


def test_mutation_with_graphql_errors_commits_nothing(mutation):
    run, rows = mutation
    with pytest.raises(ToolError):
        run(errors=[GraphQLError("failed")])
    assert not rows.filter(app_label="mutation", model="mutated").exists()


def test_http_mutation_classification_survives_projection(transactional_db, caller_schema):
    tool = _compile(
        GraphQLTool(operation="write_without_payload", name="write", fields=ACTION_RESULT, description="Write.")
    )
    registry = FastMCP("mounted", mask_error_details=True)
    registry.add_tool(tool)

    async def invoke():
        async with mounted_client(registry) as client:
            return await client.call_tool(tool.name, {}, raise_on_error=False)

    result = async_to_sync(invoke)()
    assert result.is_error and result.content[0].text == mcp_graphql.MUTATION_SAVED_UNREADABLE
    assert ContentType.objects.filter(app_label="mutation", model="written").exists()


@pytest.mark.parametrize("override", ["class", "instance"])
def test_compiled_writer_cannot_delegate_around_the_transaction(caller_schema, override):
    class DelegatingWriter(mcp_graphql._CompiledTool):
        async def run(self, arguments):
            raise AssertionError("Handwritten writer ran")

    compiled = _compile(
        GraphQLTool(operation="inspect_caller", name="write", fields=ACTION_RESULT, description="Write.")
    )
    writer = (
        DelegatingWriter.model_construct(**dict(compiled))
        if override == "class"
        else compiled.model_copy(update={"run": DelegatingWriter.run})
    )
    with pytest.raises(ImproperlyConfigured, match="compiled GraphQL mutation"):
        mcp_graphql.require_actor_tool(writer)


def test_compiled_writer_needs_confirmation(caller_schema, monkeypatch):
    async def missing_transaction(*args):
        return {"inspect_caller": {"ok": True, "message": "ok"}}

    monkeypatch.setattr(mcp_graphql, "execute_under_actor", missing_transaction)
    tool = _compile(GraphQLTool(operation="inspect_caller", name="write", fields=ACTION_RESULT, description="Write."))
    with pytest.raises(ToolError, match="confirmed"):
        async_to_sync(tool.run)({})


def test_middleware_writer_fails_registry_construction_and_e002(monkeypatch):
    writer = Tool.from_function(
        lambda: "written",
        name="injected_writer",
        annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False),
        meta=ACTOR_EXECUTION_META,
    )

    def register(registry):
        registry.add_middleware(ToolInjectionMiddleware([writer]))

    registry = FastMCP("middleware")
    register(registry)
    monkeypatch.setattr("angee.mcp.checks.mcp_server", lambda: registry)
    errors = check_actor_tool_contracts()
    assert [error.id for error in errors] == ["angee.mcp.E002"]
    assert writer.name in errors[0].msg and "compiled GraphQL mutation" in errors[0].msg
    monkeypatch.setattr(mcp_tools, "register_resource_tools", register)
    with pytest.raises(ImproperlyConfigured, match=writer.name):
        server.mcp_server.__wrapped__()


@pytest.mark.parametrize("replacement", ["handwritten", "_run"])
def test_http_rechecks_the_resolved_writer(monkeypatch, settings, request, replacement):
    effects = []
    monkeypatch.setattr(server, "RebacTokenVerifier", lambda: None)
    settings.ANGEE_MCP_TOOL_ACCESS = ""
    registry = server.mcp_server.__wrapped__()
    # Build the ordinary registry before substituting the late writer's schema.
    caller_schema = request.getfixturevalue("caller_schema")

    async def late_writer(arguments=None, task_meta=None):
        effects.append("written")
        return ToolResult(content="ok")

    if replacement == "_run":
        compiled = _compile(
            GraphQLTool(operation="inspect_caller", name="late_writer", fields=ACTION_RESULT, description="Write.")
        )
        registry.add_tool(compiled.model_copy(update={"_run": late_writer}))
    else:
        registry.tool(
            late_writer,
            annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False),
            meta=ACTOR_EXECUTION_META,
        )

    async def invoke():
        async with mounted_client(registry) as client:
            return await client.call_tool("late_writer", {}, raise_on_error=False)

    result = async_to_sync(invoke)()
    assert not effects and not caller_schema
    assert result.is_error


def test_nested_callback_cannot_overwrite_a_commit(mutation):
    run, rows = mutation

    def nested():
        with mcp_graphql.mutation_boundary() as inner, inner.write():
            rows.create(app_label="mutation", model="nested")
            transaction.set_rollback(True)

    with mcp_graphql.mutation_boundary() as outer:
        run(lambda: transaction.on_commit(nested, robust=True))
        assert outer.outcome is mcp_graphql.MutationOutcome.COMMITTED
        with pytest.raises(ImproperlyConfigured), outer.write():
            pytest.fail("a second transaction reused a committed witness")
        assert outer.outcome is mcp_graphql.MutationOutcome.COMMITTED
    assert list(rows.filter(app_label="mutation").values_list("model", flat=True)) == ["mutated"]


def test_nested_guard_is_independent(mutation):
    run, rows = mutation
    guards = []

    with mcp_graphql.mutation_boundary(lambda: guards.append("outer")) as outer:
        with mcp_graphql.mutation_boundary(lambda: guards.append("inner")) as inner:
            run()
        assert guards == ["inner"]
        assert outer.outcome is mcp_graphql.MutationOutcome.NONE
        assert inner.outcome is mcp_graphql.MutationOutcome.COMMITTED
    assert rows.filter(app_label="mutation", model="mutated").exists()


def test_deferred_checks_precede_guard(mutation, monkeypatch):
    run, _ = mutation
    sequence = []
    check = connection.check_constraints

    def constraints():
        sequence.append("constraints")
        check()

    monkeypatch.setattr(connection, "check_constraints", constraints)
    with mcp_graphql.mutation_boundary(lambda: sequence.append("guard")):
        run(lambda: sequence.append("mutation"))
    assert sequence == ["mutation", "constraints", "guard"]
