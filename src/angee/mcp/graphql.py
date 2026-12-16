"""Expose curated GraphQL operations as MCP tools, scoped to the request actor.

The reuse seam for the MCP tool layer: instead of re-deriving CRUD, projection, and
permission gating per model, an MCP tool runs the *same* GraphQL operation a browser
would, under the agent's REBAC actor — so strawberry's own ``permission_classes`` and
``RebacManager`` scoping do the authorization.

An addon declares a :class:`GraphQLTool` per operation and calls :func:`register`; the
compiler introspects the named schema bucket (graphql-core) to derive the tool's input
schema, response projection, and operation document, then registers a FastMCP tool whose
:meth:`_CompiledTool.run` executes the operation through :func:`execute_under_actor`.

Boundary conventions (the agent surface differs from the GraphQL wire):
- ids are public ``sqid`` values; GraphQL ``id`` inputs and outputs use ``sqid``.
  Domain-named identity arguments compose the native ``args`` declaration.
- field names are ``snake_case`` for the agent; the compiler uses the schema's
  actual wire name, whether camelCase or Hasura snake_case.
- a single input object (``createNote(data:)`` / ``insert_notes_one(object:)``)
  is flattened to top-level tool args.
- an offset-paginated list exposes ``limit`` → ``pagination.limit`` and projects
  ``results``; a Hasura list uses top-level ``limit`` and returns rows directly.

Compiled tools observe mutation commit through construction of their ToolResult.
FastMCP serializes it after run returns. Failures there are masked by FastMCP
and a remote client cannot infer whether a change committed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import partial
from types import SimpleNamespace
from typing import Any, Literal

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import close_old_connections, connection, models, transaction
from django.http import HttpRequest
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool, ToolResult
from graphql import (
    GraphQLEnumType,
    GraphQLID,
    GraphQLInputObjectType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLScalarType,
    GraphQLString,
    OperationType,
    Undefined,
    assert_input_object_type,
    ast_from_value,
    get_named_type,
    get_nullable_type,
    get_operation_ast,
    parse,
    print_ast,
)
from pydantic import BaseModel
from rebac import current_actor, system_context
from strawberry import Schema
from strawberry.schema.schema_converter import GraphQLCoreConverter
from strawberry.types import ExecutionResult, get_object_definition
from strawberry.types.base import StrawberryObjectDefinition
from strawberry.utils.str_converters import to_camel_case, to_snake_case
from strawberry_django.fields.field import StrawberryDjangoField

from angee.base.permissions import actor_user_id, declared_rebac_definition
from angee.graphql.access import assert_no_gated_read_fields
from angee.graphql.actions import ActionResult
from angee.graphql.data.query import hasura_comparison_operator
from angee.graphql.introspection import django_model
from angee.graphql.schema import GraphQLSchemas
from angee.mcp.protocol import PUBLIC_SOURCES_META, WRITTEN_RECORDS_META
from mcp.types import ToolAnnotations

_SCALAR_JSON = {
    "Int": "integer",
    "Float": "number",
    "Boolean": "boolean",
    "ID": "string",
    "String": "string",
    "DateTime": "string",
    "Date": "string",
    "Decimal": "string",
}
"""GraphQL scalar name → JSON Schema ``type``. ``JSON`` maps to an unconstrained schema."""

DEFAULT_QUERY_LIMIT = 25
"""Rows returned by a collection tool when its caller omits the limit."""

MAX_QUERY_LIMIT = 50
"""Maximum rows a caller may request from a collection tool."""

FILTER_OPERATORS = ("exact", "inList", "gte", "lte")
"""Canonical filter operators a list tool offers: equality, membership and an inclusive range.

Each passes its operand through unchanged, so the resource's own ``where`` evaluator decides.
"""

ACTOR_EXECUTION_META: dict[str, Any] = {"angee": {"execution_context": "actor"}}
"""Native ``Tool.meta`` of a tool that runs under the ambient REBAC actor outside a FastMCP request."""

ACTION_RESULT = tuple(
    "sqid" if field.python_name == "id" else field.python_name
    for field in get_object_definition(ActionResult, strict=True).fields
)
"""Whole public ActionResult contract, with the compiler's public-id spelling."""


MUTATION_SAVED_UNREADABLE = (
    "The change was saved, but the result could not be read. Check the records and do not repeat it."
)
MUTATION_UNCONFIRMED = (
    "The change may have been saved, but this could not be confirmed. Check the records before repeating it."
)
MUTATION_NOT_SAVED = "The change was not saved."


class MutationUnconfirmed(ToolError):
    """A writer returned without proof of either commit or rollback."""


class MutationOutcome(Enum):
    """Evidence from the transaction, shared across the thread-sensitive bridge."""
    NONE = auto()
    ROLLED_BACK = auto()
    SENT = auto()
    COMMITTED = auto()


@dataclass
class MutationBoundary:
    guard: Callable[[], None] | None
    _outcome: MutationOutcome = field(default=MutationOutcome.NONE, init=False)
    _started: bool = field(default=False, init=False)

    @property
    def outcome(self) -> MutationOutcome:
        """The evidence available from this invocation's transaction."""
        return self._outcome

    def _committed(self) -> None:
        self._outcome = MutationOutcome.COMMITTED

    def may_have_written(self, error: Exception) -> bool:
        """Only a proved refusal can safely invite another write."""
        return self.outcome in (MutationOutcome.COMMITTED, MutationOutcome.SENT) or isinstance(
            error, MutationUnconfirmed
        )

    def require_commit(self) -> None:
        """A normal writer return without a commit witness is never a successful result."""
        if self.outcome is not MutationOutcome.COMMITTED:
            raise MutationUnconfirmed(MUTATION_UNCONFIRMED)

    @contextmanager
    def write(self) -> Iterator[None]:
        """Own one commit. Register its witness before any resolver can schedule callbacks."""
        if self._started:
            raise ImproperlyConfigured("An MCP mutation boundary owns exactly one write.")
        self._started = True
        if connection.in_atomic_block or not connection.get_autocommit():
            raise ImproperlyConfigured("An MCP mutation must own its transaction.")
        try:
            # A resolver or commit callback can start a different operation.
            # It must never acquire this transaction's witness or guard.
            with independent_mutations(), transaction.atomic(durable=True):
                transaction.on_commit(self._committed)
                yield
                if self.guard is not None and not transaction.get_rollback():
                    # Resolve deferred foreign keys before locking the source turn.
                    # Only the read-only guard and commit remain after this point.
                    connection.check_constraints()
                    self.guard()
                self._outcome = MutationOutcome.SENT
        except Exception as error:
            if self.outcome is MutationOutcome.COMMITTED:
                raise ToolError(MUTATION_SAVED_UNREADABLE) from error
            if self.outcome is MutationOutcome.SENT:
                raise MutationUnconfirmed(MUTATION_UNCONFIRMED) from error
            self._outcome = MutationOutcome.ROLLED_BACK
            raise
        if self.outcome is not MutationOutcome.COMMITTED:
            self._outcome = MutationOutcome.ROLLED_BACK
            raise ToolError(MUTATION_NOT_SAVED)


_mutation: ContextVar[MutationBoundary | None] = ContextVar("mcp_mutation", default=None)


@contextmanager
def independent_mutations() -> Iterator[None]:
    """Start an independent execution without borrowing a caller's guard or commit witness."""
    with _mutation.set(None):
        yield


@contextmanager
def mutation_boundary(guard: Callable[[], None] | None = None) -> Iterator[MutationBoundary]:
    """Start a distinct tool invocation, even inside another adapter or commit callback."""
    boundary = MutationBoundary(guard)
    with _mutation.set(boundary):
        yield boundary


def _operation_boundary() -> AbstractContextManager[MutationBoundary]:
    """Only the compiler and its synchronous executor can join an unused adapter witness."""
    active = _mutation.get()
    return nullcontext(active) if active is not None and not active._started else mutation_boundary()


async def execute_under_actor(schema: str, document: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute ``document`` against the named schema bucket under the ambient actor.

    Returns the operation's ``data``. Raises the first GraphQL error so the MCP layer
    surfaces it as a tool error rather than returning a partial result. The actor is
    whatever ``rebac.current_actor()`` holds — set per call by
    :class:`angee.mcp.middleware.ActorMiddleware`; the schema's ``RebacExtension`` opens
    its own scopes and pins every queryset to that actor. A synthetic Django request
    carries that same user through the shared GraphQL session and action gates.

    Schema construction and execution run in the same synchronous thread. A cold schema
    can import addons that use the ORM, and resolvers can use the ORM like the sync Django
    GraphQL view. Thread-sensitive ``sync_to_async`` carries the ambient actor to that thread.
    """

    build_schema = partial(GraphQLSchemas.from_discovery().build, schema)
    result = await sync_to_async(_execute_sync)(build_schema, document, variables)
    return dict(result.data or {})


def _execute_sync(
    build_schema: Callable[[], Schema], document: str, variables: dict[str, Any] | None,
) -> ExecutionResult:
    """Preserve the ambient actor and isolate every MCP operation's attribution.

    Only mutations own a transaction. Queries isolate database errors with a
    savepoint when the caller already has an atomic block.
    Recycle connections outside it, without obscuring the observed outcome.
    """
    operation = get_operation_ast(parse(document))
    mutation = operation is not None and operation.operation == OperationType.MUTATION
    # Django's connection recycler can close a caller's manually managed connection.
    recycle = connection.connection is None or (not connection.in_atomic_block and connection.get_autocommit())
    if recycle:
        close_old_connections()
    try:

        def execute(built: Schema) -> ExecutionResult:
            user = _actor_user()
            request = HttpRequest()
            request.user = (
                user if user is not None and ModelBackend().user_can_authenticate(user) else AnonymousUser()
            )
            result = built.execute_sync(
                document,
                variable_values=dict(variables or {}),
                context_value=SimpleNamespace(request=request, separate_write=True, owns_transaction=mutation),
            )
            if result.errors:
                if mutation:
                    transaction.set_rollback(True)
                raise _tool_error(result.errors[0])
            return result

        if not mutation:
            with transaction.atomic() if connection.in_atomic_block else nullcontext():
                return execute(build_schema())
        built = build_schema()
        with _operation_boundary() as boundary, boundary.write():
            return execute(built)
    finally:
        try:
            if recycle:
                close_old_connections()
        except Exception:
            logging.getLogger(__name__).exception("Could not recycle the MCP connection after execution.")


def _actor_user() -> Any | None:
    """Return the ambient MCP user's eligible session identity.

    Resolve the actor copied into this worker thread to its user row, returning
    ``None`` for a non-user subject. The explicit system read avoids loading a
    guarded user row through the actor's own scope.
    """

    user_id = actor_user_id(current_actor())
    if user_id is None:
        return None
    with system_context(reason="mcp.graphql.actor_user"):
        return get_user_model()._default_manager.filter(pk=user_id).first()


def _tool_error(error: Any) -> ToolError:
    """Translate a GraphQL error into an agent-safe ``ToolError`` (no internals leaked).

    ``AngeeSchema.process_errors`` has already classified rebac denials and Django
    validation onto ``error.extensions``; reuse that instead of forwarding the raw
    message, which can carry ORM/model internals. A form-level validation error and any
    other expected refusal keep the public message ``process_errors`` already set; only an
    ``INTERNAL`` error stays generic. FastMCP masks every *other* exception
    (``mask_error_details``), so only this curated text reaches the agent.
    """

    extensions = error.extensions or {}
    if extensions.get("code") == "PERMISSION_DENIED":
        return ToolError("You do not have permission to perform this operation.")
    if extensions.get("code") == "UNAUTHENTICATED":
        return ToolError("This operation requires an authenticated actor.")
    if extensions.get("validationErrors"):
        return ToolError(f"Invalid input: {extensions['validationErrors']}.")
    if extensions.get("formErrors"):
        return ToolError(f"Invalid input: {' '.join(extensions['formErrors'])}")
    if extensions.get("code") == "STALE_REVISION":
        current = extensions.get("current_revision")
        if current is None:
            return ToolError("The record no longer exists.")
        return ToolError(f"The record changed since it was read: its revision is now {current}. Read it again.")
    if extensions.get("code") not in (None, "INTERNAL") and error.path is not None and error.message:
        # A resolver's expected refusal already carries the public text ``process_errors`` gave every
        # client. A request-level error (no path) can echo submitted values, so it stays generic.
        return ToolError(error.message)
    return ToolError("The operation could not be completed.")


type ProjectionSpec = str | tuple[str, tuple["ProjectionSpec", ...]]
"""One ``fields`` entry: a scalar leaf name, or ``(object_name, (child, ...))`` branch.

A branch projects a nested object or list of objects by naming its own children; the
children may themselves be branches up to a total nesting depth of two
(``markdown { body outline { level } }``). ``sqid`` selects a node's public id at any
level (the GraphQL ``id`` field). Deeper nesting fails fast at compile time.
"""


@dataclass(frozen=True)
class GraphQLTool:
    """Declaration of one MCP tool backed by a GraphQL operation.

    ``operation`` is the root field name in the ``schema`` bucket; ``name`` is the MCP
    tool name. ``fields`` is the response projection in snake_case (``sqid`` selects the
    node's public id). Each entry is a scalar leaf or a ``(name, (child, ...))`` branch
    that projects a nested object/list one or two levels deep (see
    :data:`ProjectionSpec`). The compiler derives the document and tool schemas
    from GraphQL and preserves projected field descriptions.
    ``flatten`` lifts an input object's fields to top-level args, ``id_arg`` exposes a
    scalar GraphQL id arg as ``sqid``, ``limit_arg`` maps a top-level int to
    ``pagination.limit`` for an offset-paginated list, ``args`` passes named root
    arguments straight through as top-level tool inputs (scalars, enums, or lists
    thereof — for operations whose inputs are bare arguments rather than one input
    object), ``fixed`` injects constant GraphQL arguments the agent never sees
    (e.g. ``confirm`` on a delete).
    ``search_fields`` adds one optional text query mapped into a Hasura ``where``
    ``_or`` over the named string fields. ``filter_fields`` names fields of the
    operation's resource (``DataResourceMetadata.query``) offered through one
    optional ``filter`` argument, keyed by field, with the resource's own
    :data:`FILTER_OPERATORS` (``{"status": {"inList": ["OPEN"]}}``). Enum operands
    are the symbols the tool returns, translated through the filter's value map;
    relations take public ids. Search and filters combine with ``_and`` in the
    same ``where``, evaluated by the resource's scoped read. List-returning queries must declare
    ``limit_arg``; the compiler applies :data:`DEFAULT_QUERY_LIMIT` and
    :data:`MAX_QUERY_LIMIT`. ``open_world`` declares whether the operation can
    communicate beyond the deployment; queries default closed-world. ``tags``
    carries registration-owned classification such as the generated-resource-reader
    bundle marker. ``result_metadata`` explicitly
    names projected fields to include under each FastMCP result metadata key
    for a single-object query. Tool authors choose what to publish to transports.
    ``source_label`` publishes record references for a model-backed query's
    returned rows. It names a projected, directly backed Django text field
    readable by every record reader and requires projected ``sqid``. The model
    comes from the schema's Django type. References travel in result metadata
    alongside the regular structured content.
    """

    operation: str
    name: str
    fields: tuple[ProjectionSpec, ...]
    description: str
    schema: str = "public"
    flatten: str | None = None
    id_arg: str | None = None
    limit_arg: str | None = None
    args: tuple[str, ...] = ()
    fixed: dict[str, Any] = field(default_factory=dict)
    search_fields: tuple[str, ...] = ()
    filter_fields: tuple[str, ...] = ()
    open_world: bool = False
    tags: frozenset[str] = frozenset()
    result_metadata: dict[str, tuple[str, ...]] = field(default_factory=dict)
    source_label: str | None = None
    writes: Literal["created", "changed", "created_or_changed"] | None = None
    """On a mutation with ``source_label``: the record it returns was created or changed, published under
    :data:`WRITTEN_RECORDS_META` so a caller (a workflow step) can record what the call wrote.
    ``created_or_changed`` reads the projected ``write_operation`` the mutation sets on the record it returns."""
    view_defaults: dict[str, str] = field(default_factory=dict)
    """Optional argument → REBAC resource type: when the caller omits the argument and is viewing one record
    of that type, :func:`view_default_arguments` passes the record's public id (``{"vault": "knowledge/vault"}``).
    Published under ``Tool.meta["angee"]["view_defaults"]``; a transport without a view passes nothing."""


def register_graphql_tools(server: Any, specs: list[GraphQLTool]) -> None:
    """Compile each spec against its schema bucket and add it to the FastMCP server."""

    for spec in specs:
        server.add_tool(_compile(spec))


class _Projection(BaseModel):
    """One node in a tool's response projection tree (object nesting ≤ 2 levels).

    Resolved once at compile time so the runtime carries no closures and no live
    schema reference: ``wire`` is the schema field name, ``key`` the agent-facing
    snake_case name, ``is_id`` marks the public-id (``sqid``) translation, ``is_list``
    a list-valued branch, and ``children`` the nested projection for an object/list
    branch (empty for a scalar leaf). The node owns its own document fragment,
    output schema, and value extraction.
    """

    key: str
    wire: str
    is_id: bool = False
    is_list: bool = False
    children: tuple[_Projection, ...] = ()

    def selection(self) -> str:
        """Render this node's GraphQL selection: a leaf ``wire`` or ``wire { ... }``."""

        if not self.children:
            return self.wire
        inner = " ".join(child.selection() for child in self.children)
        return f"{self.wire} {{ {inner} }}"

    def json_schema(self, node: Any) -> dict[str, Any]:
        """Build this node's JSON schema from its GraphQL field and projected children."""

        field = node.fields.get(self.wire)
        schema: dict[str, Any]
        if self.is_id:
            schema = {"type": "string"}
        elif not self.children:
            schema, _ = _json_type(field.type)
        else:
            child_node = get_named_type(field.type)
            properties = {child.key: child.json_schema(child_node) for child in self.children}
            obj = {"type": "object", "properties": properties}
            schema = {"type": "array", "items": obj} if self.is_list else obj
        if field is not None and not isinstance(field.type, GraphQLNonNull) and schema:
            # A nullable GraphQL field may answer null; advertise that so consumers validate real results.
            schema = _nullable(schema)
        if field is not None and field.description:
            schema["description"] = field.description
        return schema

    def value(self, row: dict[str, Any]) -> Any:
        """Extract this node's projected value from a parent GraphQL ``row``."""

        raw = row.get(self.wire)
        if not self.children:
            return raw
        if self.is_list:
            return [project_row(self.children, element) for element in (raw or [])]
        return None if raw is None else project_row(self.children, raw)


_Projection.model_rebuild()


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    """Admit null: a typed node lists ``null`` among its types, so paths through it still read its properties
    and items; an untyped one gains a null branch."""

    kind = schema.get("type")
    if isinstance(kind, str):
        nullable = {**schema, "type": [kind, "null"]}
        if isinstance(schema.get("enum"), list) and None not in schema["enum"]:
            nullable["enum"] = [*schema["enum"], None]
        return nullable
    if isinstance(kind, list):
        return schema if "null" in kind else {**schema, "type": [*kind, "null"]}
    return {"anyOf": [schema, {"type": "null"}]}


def project_row(projections: tuple[_Projection, ...], row: dict[str, Any]) -> dict[str, Any]:
    """Project one GraphQL ``row`` into the agent shape (snake keys, id→sqid, nesting)."""

    return {projection.key: projection.value(row) for projection in projections}


class _FilterPlan(BaseModel):
    """One filterable field of a compiled list tool: its ``where`` key, operators and operand domain."""

    field: str
    operators: dict[str, str]
    """Offered canonical operator → Hasura comparison spelling."""
    symbols: tuple[str, ...] = ()
    """Enum symbols the agent may pass; empty for an open scalar domain."""
    values: dict[str, Any] = {}
    """The resource's value map from a returned enum symbol to its filter operand."""

    def operand(self, name: str, value: Any) -> Any:
        """Check one enum symbol against the domain and map it to the filter's operand."""

        if self.symbols and value not in self.symbols:
            raise ToolError(f"filter {name!r} takes one of: {', '.join(self.symbols)}.")
        return self.values.get(value, value)


class _CompiledTool(Tool):
    """A FastMCP tool that runs a GraphQL operation under the request actor.

    Carries the introspection-derived execution plan as data (no closures) so the
    subclass stays a plain pydantic model; :meth:`run` interprets it.
    """

    schema_name: str
    op_type: str
    document: str
    payload_field: str
    node_type: str
    is_list: bool
    list_result_field: str | None = None
    leaves: tuple[_Projection, ...]
    flatten_arg: str | None = None
    flatten_fields: dict[str, str] = {}
    passthrough_args: dict[str, str] = {}
    id_arg: str | None = None
    id_arg_is_input: bool = False
    limit_arg: str | None = None
    limit_wire_arg: str | None = None
    fixed: dict[str, Any] = {}
    search_fields: tuple[str, ...] = ()
    filters: dict[str, _FilterPlan] = {}
    result_metadata: dict[str, tuple[str, ...]] = {}
    record_source: tuple[str, str] | None = None
    writes: str | None = None

    def _written(self, row: dict[str, Any]) -> str:
        """Whether the call created or changed one returned record, as the mutation says."""
        if self.writes != "created_or_changed":
            return str(self.writes)
        operation = row.get("write_operation")
        if operation not in ("created", "changed"):
            raise ToolError("The write did not say whether it created or changed the record.")
        return str(operation)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Return the actor-scoped projection with any declared result metadata."""

        with _operation_boundary() as boundary:
            try:
                data = await execute_under_actor(self.schema_name, self.document, self._variables(arguments))
                if self.op_type == "mutation":
                    boundary.require_commit()
                return self._result(data)
            except Exception as error:
                if boundary.outcome is MutationOutcome.COMMITTED:
                    raise ToolError(MUTATION_SAVED_UNREADABLE) from error
                raise

    def _result(self, data: dict[str, Any]) -> ToolResult:
        payload = data.get(self.payload_field)
        if self.is_list:
            rows = ((payload or {}).get(self.list_result_field) if self.list_result_field else payload) or []
            projected = [self._project(row) for row in rows]
            structured_content: dict[str, Any] = {"result": projected}
        else:
            if payload is None:
                raise ToolError("No matching record.")
            structured_content = self._project(payload)
            projected = [structured_content]
        metadata = {
            key: {name: structured_content[name] for name in fields}
            for key, fields in self.result_metadata.items()
        }
        if self.record_source is not None:
            model, label_field = self.record_source
            written = [
                ({"model": model, "id": sqid, "label": label}, row)
                for row in projected
                if isinstance(sqid := row["sqid"], str) and sqid
                and isinstance(label := row[label_field], str) and label.strip()
            ]
            references = [reference for reference, _ in written]
            if references and self.writes is not None:
                metadata[WRITTEN_RECORDS_META] = {"references": [
                    {**reference, "operation": self._written(row)} for reference, row in written]}
            elif references:
                metadata[PUBLIC_SOURCES_META] = {"references": references}
        return ToolResult(structured_content=structured_content, meta=metadata or None)

    def _variables(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Map tool inputs to native limits, identity, named arguments and input objects."""

        args = dict(arguments)
        sqid = args.pop("sqid", None)
        variables: dict[str, Any] = {}
        if self.limit_arg:
            value = int(args.pop(self.limit_arg, DEFAULT_QUERY_LIMIT))
            if value < 1:
                raise ToolError("limit must be at least 1.")
            if value > MAX_QUERY_LIMIT:
                raise ToolError(f"limit must not exceed {MAX_QUERY_LIMIT}.")
            if self.limit_wire_arg == "pagination":
                variables["pagination"] = {"limit": value}
            elif self.limit_wire_arg:
                variables[self.limit_wire_arg] = value
        clauses: list[dict[str, Any]] = []
        search = str(args.pop("search", "") or "").strip() if self.search_fields else ""
        if search:
            matches = [{name: {"_ilike": f"%{search}%"}} for name in self.search_fields]
            clauses.append(matches[0] if len(matches) == 1 else {"_or": matches})
        requested = args.pop("filter", None) if self.filters else None
        if requested:
            clauses.append(self._filter_where(requested))
        if clauses:
            variables["where"] = clauses[0] if len(clauses) == 1 else {"_and": clauses}
        if self.id_arg and sqid is not None:
            variables[self.id_arg] = {"id": str(sqid)} if self.id_arg_is_input else str(sqid)
        for agent_name, wire in self.passthrough_args.items():
            if agent_name in args:
                variables[wire] = args.pop(agent_name)
        if self.flatten_arg:
            obj: dict[str, Any] = {
                self.flatten_fields.get(key, to_camel_case(key)): value for key, value in args.items()
            }
            if sqid is not None and (not self.id_arg or "id" in self.flatten_fields.values()):
                obj["id"] = str(sqid)
            variables[self.flatten_arg] = obj
        variables.update(self.fixed)
        return variables

    def _filter_where(self, requested: Any) -> dict[str, Any]:
        """Translate the agent's ``filter`` into the resource's Hasura comparisons, refusing what it does not offer."""

        if not isinstance(requested, dict):
            raise ToolError("filter must be an object keyed by field.")
        where: dict[str, Any] = {}
        for name, conditions in requested.items():
            plan = self.filters.get(name)
            if plan is None:
                raise ToolError(f"Cannot filter by {name!r}. Filterable fields: {', '.join(sorted(self.filters))}.")
            if not isinstance(conditions, dict) or not conditions:
                raise ToolError(f"filter {name!r} needs one or more of: {', '.join(plan.operators)}.")
            comparison: dict[str, Any] = {}
            for operator, operand in conditions.items():
                wire = plan.operators.get(operator)
                if wire is None:
                    raise ToolError(f"filter {name!r} accepts {', '.join(plan.operators)}, not {operator!r}.")
                if operator == "inList":
                    if not isinstance(operand, list):
                        raise ToolError(f"filter {name!r} inList takes a list.")
                    comparison[wire] = [plan.operand(name, item) for item in operand]
                else:
                    comparison[wire] = plan.operand(name, operand)
            where[plan.field] = comparison
        return where

    def _project(self, row: dict[str, Any]) -> dict[str, Any]:
        """Project one GraphQL node into the agent shape (snake keys, id→sqid, nesting)."""

        return project_row(self.leaves, row)


def _compile(spec: GraphQLTool) -> _CompiledTool:
    """Introspect the schema bucket and build the runnable tool for ``spec``."""

    schemas = GraphQLSchemas.from_discovery()
    gc = schemas.graphql_schema(spec.schema)
    op_type, field = _root_field(gc, spec.operation)
    node, is_list, list_result_field = _return_node(field.type)
    _validate(spec, field, node, op_type=op_type, is_list=is_list)
    leaves = _plan(node, spec.fields)
    if spec.result_metadata:
        keys = {projection.key for projection in leaves}
        requested = {name for fields in spec.result_metadata.values() for name in fields}
        if is_list or op_type != "query" or not requested <= keys:
            raise ImproperlyConfigured(
                f"MCP tool {spec.name!r}: result_metadata must select projected fields from a single query result."
            )
    flatten_fields = _flatten_fields(field, spec)
    id_arg_is_input = _id_arg_is_input(field, spec)
    limit_wire_arg = _limit_wire_arg(field, spec)
    filters, filter_schema = _filter_plan(spec, schemas, field)
    parameters = _input_schema(field, spec, filter_schema)
    document = _document(
        op_type,
        spec,
        field,
        leaves,
        is_list,
        list_result_field,
        limit_wire_arg,
    )
    return _CompiledTool(
        name=spec.name,
        description=spec.description,
        parameters=parameters,
        output_schema=_output_schema(node, leaves, is_list),
        annotations=ToolAnnotations(readOnlyHint=(op_type == "query"), openWorldHint=spec.open_world),
        meta=_tool_meta(spec, parameters),
        tags=set(spec.tags),
        schema_name=spec.schema,
        op_type=op_type,
        document=document,
        payload_field=spec.operation,
        node_type=node.name,
        is_list=is_list,
        list_result_field=list_result_field,
        leaves=leaves,
        flatten_arg=spec.flatten,
        flatten_fields=flatten_fields,
        passthrough_args={name: _arg_wire(field, name) for name in spec.args},
        id_arg=spec.id_arg,
        id_arg_is_input=id_arg_is_input,
        limit_arg=spec.limit_arg,
        limit_wire_arg=limit_wire_arg,
        fixed=spec.fixed,
        search_fields=spec.search_fields,
        filters=filters,
        result_metadata=spec.result_metadata,
        record_source=_record_source(spec, schemas, node, leaves, op_type),
        writes=spec.writes,
    )


def _record_source(
    spec: GraphQLTool, schemas: GraphQLSchemas, node: Any, leaves: tuple[_Projection, ...], op_type: str,
) -> tuple[str, str] | None:
    """Resolve a declared source to its Django model label and projected label field."""

    label = spec.source_label
    if label is None:
        return None
    if (op_type == "query") == (spec.writes is not None) or PUBLIC_SOURCES_META in spec.result_metadata:
        raise ImproperlyConfigured(
            f"MCP tool {spec.name!r}: source_label requires a query without explicit source metadata, "
            "or a mutation that declares what it writes."
        )
    fields = {leaf.key: node.fields[leaf.wire] for leaf in leaves if not leaf.children and leaf.wire in node.fields}
    if spec.writes == "created_or_changed" and "write_operation" not in fields:
        raise ImproperlyConfigured(f"MCP tool {spec.name!r}: created_or_changed reads the projected write_operation.")
    sqid_field = fields.get("sqid")
    label_field = fields.get(label)
    if (
        sqid_field is None or get_nullable_type(sqid_field.type) is not GraphQLID
        or label_field is None or get_nullable_type(label_field.type) is not GraphQLString
    ):
        raise ImproperlyConfigured(f"MCP tool {spec.name!r}: source_label requires projected sqid and a string label.")
    definition = schemas.build(spec.schema).get_type_by_name(node.name)
    try:
        if not isinstance(definition, StrawberryObjectDefinition):
            raise ImproperlyConfigured(f"{node.name} is not a Strawberry object type.")
        model = django_model(definition.origin)
    except ImproperlyConfigured as exc:
        raise ImproperlyConfigured(
            f"MCP tool {spec.name!r}: source_label requires a Django-backed query result."
        ) from exc
    source = label_field.extensions.get(GraphQLCoreConverter.DEFINITION_BACKREF)
    error = f"MCP tool {spec.name!r}: source_label {label!r} must directly read a Django text field."
    if not isinstance(source, StrawberryDjangoField) or source.base_resolver is not None or source.extensions:
        raise ImproperlyConfigured(error)
    try:
        model_field = model._meta.get_field(source.django_name or source.python_name)
    except FieldDoesNotExist as exc:
        raise ImproperlyConfigured(error) from exc
    if not isinstance(model_field, models.CharField | models.TextField) or not model_field.concrete:
        raise ImproperlyConfigured(error)
    assert_no_gated_read_fields(
        model, (model_field.name,), f"MCP tool {spec.name!r} source_label",
        "source labels must be readable by every record reader",
        definition_for=declared_rebac_definition,
    )
    return model._meta.label, label


def _root_field(gc: Any, operation: str) -> tuple[str, Any]:
    """Return ``("query"|"mutation", GraphQLField)`` for the named root operation."""

    if gc.query_type and operation in gc.query_type.fields:
        return "query", gc.query_type.fields[operation]
    if gc.mutation_type and operation in gc.mutation_type.fields:
        return "mutation", gc.mutation_type.fields[operation]
    raise ValueError(f"Operation {operation!r} is not a root field of the schema.")


def _return_node(rtype: Any) -> tuple[Any, bool, str | None]:
    """Unwrap the return type to its node type and list payload shape."""

    node = rtype.of_type if isinstance(rtype, GraphQLNonNull) else rtype
    if isinstance(node, GraphQLList):
        element = get_named_type(node.of_type)
        return element, True, None
    # graphql-core exposes fields only on object, interface, and input-object types.
    fields = getattr(node, "fields", {})
    if "results" in fields:
        element = get_named_type(fields["results"].type)
        return element, True, "results"
    return node, False, None


def _wire_field(node: Any, name: str) -> str:
    """Return the schema-owned wire field for one agent snake_case field."""

    return name if name in node.fields else to_camel_case(name)


def _arg_wire(field: Any, name: str) -> str:
    """Return the schema-owned wire argument for one agent snake_case arg name."""

    return name if name in field.args else to_camel_case(name)


def _plan(node: Any, fields: tuple[ProjectionSpec, ...]) -> tuple[_Projection, ...]:
    """Resolve a spec's ``fields`` into a projection tree against ``node``.

    Runs after :func:`_validate`, so every wire resolves and nesting is within range.
    """

    return tuple(_projection(node, entry) for entry in fields)


def _projection(node: Any, entry: ProjectionSpec) -> _Projection:
    """Resolve one ``fields`` entry against ``node`` into a :class:`_Projection`."""

    if isinstance(entry, str):
        if entry == "sqid":
            return _Projection(key="sqid", wire="id", is_id=True)
        return _Projection(key=entry, wire=_wire_field(node, entry))
    name, children = entry
    wire = _wire_field(node, name)
    gql_field = node.fields[wire]
    return _Projection(
        key=name,
        wire=wire,
        is_list=_is_list_type(gql_field.type),
        children=_plan(get_named_type(gql_field.type), children),
    )


def _is_list_type(gql_type: Any) -> bool:
    """Return whether a GraphQL field type is (or wraps) a list."""

    while isinstance(gql_type, GraphQLNonNull | GraphQLList):
        if isinstance(gql_type, GraphQLList):
            return True
        gql_type = gql_type.of_type
    return False


def _flatten_fields(field: Any, spec: GraphQLTool) -> dict[str, str]:
    """Return agent-name → input-wire-name mapping for a flattened input."""

    if spec.flatten is None:
        return {}
    input_fields = assert_input_object_type(get_named_type(field.args[spec.flatten].type)).fields
    return {to_snake_case(name): name for name in input_fields}


def _id_arg_is_input(field: Any, spec: GraphQLTool) -> bool:
    """Return whether the configured id arg is an input object."""

    if spec.id_arg is None:
        return False
    return isinstance(get_named_type(field.args[spec.id_arg].type), GraphQLInputObjectType)


def _limit_wire_arg(field: Any, spec: GraphQLTool) -> str | None:
    """Return the root argument that carries an agent ``limit`` value."""

    if spec.limit_arg is None:
        return None
    return spec.limit_arg if spec.limit_arg in field.args else "pagination"


def _filter_plan(
    spec: GraphQLTool, schemas: GraphQLSchemas, field: Any,
) -> tuple[dict[str, _FilterPlan], dict[str, Any] | None]:
    """Resolve ``filter_fields`` against the operation's resource filters and its final ``where`` input."""

    if not spec.filter_fields:
        return {}, None
    resource = next(
        (item for item in schemas.resources(spec.schema) if item.roots.list_name == spec.operation), None,
    )
    if resource is None:
        raise ImproperlyConfigured(
            f"MCP tool {spec.name!r}: filter_fields need {spec.operation!r} to be a resource list."
        )
    where = assert_input_object_type(get_named_type(field.args["where"].type))
    plans: dict[str, _FilterPlan] = {}
    properties: dict[str, Any] = {}
    for name in spec.filter_fields:
        query_field = resource.query.fields.get(name)
        declared = query_field.filter if query_field is not None else None
        if declared is None or declared.field not in where.fields:
            raise ImproperlyConfigured(f"MCP tool {spec.name!r}: {spec.operation} cannot filter by {name!r}.")
        comparison = assert_input_object_type(get_named_type(where.fields[declared.field].type))
        operators = {
            operator: wire
            for operator in FILTER_OPERATORS
            if operator in declared.operators and (wire := hasura_comparison_operator(operator)) in comparison.fields
        }
        if not operators:
            raise ImproperlyConfigured(f"MCP tool {spec.name!r}: {spec.operation} offers no list filter on {name!r}.")
        domain = (query_field.values if query_field is not None else ()) or declared.values
        symbols = tuple(item.value for item in domain)
        plans[name] = _FilterPlan(
            field=declared.field,
            operators=operators,
            symbols=symbols,
            values={item.from_value: item.to_value for item in declared.value_map},
        )
        properties[name] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                operator: _filter_operand_schema(
                    comparison.fields[wire].type, symbols, public_id=query_field is not None and (
                        query_field.relation is not None or declared.field == resource.query.identity.field
                    ),
                )
                for operator, wire in operators.items()
            },
        }
    return plans, {
        "type": "object",
        "additionalProperties": False,
        "description": (
            "Narrow rows by field. Each key names a field and maps operators to values: "
            "exact (equals), inList (any of), gte and lte (inclusive range). "
            "Enum fields take the values this tool returns; relations take public ids."
        ),
        "properties": properties,
    }


def _filter_operand_schema(gql_type: Any, symbols: tuple[str, ...], *, public_id: bool) -> dict[str, Any]:
    """Describe one comparison operand: the enum symbols when the domain is closed, else its scalar."""

    nullable = get_nullable_type(gql_type)
    if isinstance(nullable, GraphQLList):
        return {"type": "array", "items": _filter_operand_schema(nullable.of_type, symbols, public_id=public_id)}
    if symbols:
        return {"type": "string", "enum": list(symbols)}
    schema, _ = _json_type(nullable)
    return {**schema, "description": "Public id."} if public_id else schema


def _validate(spec: GraphQLTool, field: Any, node: Any, *, op_type: str, is_list: bool) -> None:
    """Fail fast with a clear message when a spec names a field or arg the schema lacks.

    ``_plan``/``_output_schema``/``_document`` index ``node.fields[wire]`` and
    ``field.args[arg]`` directly, so an unknown name would otherwise surface as a bare
    ``KeyError`` deep in introspection. Validate here so a bad :class:`GraphQLTool` breaks
    ``angee dev`` startup naming the operation and the offending name (matching
    ``_root_field``'s fail-fast).
    """

    if op_type == "query" and is_list and not spec.limit_arg:
        raise ImproperlyConfigured(f"MCP tool {spec.name!r}: list query {spec.operation!r} must declare limit_arg.")
    _validate_fields(spec, node, spec.fields, depth=1)
    if spec.filter_fields and not (op_type == "query" and is_list):
        raise ImproperlyConfigured(f"MCP tool {spec.name!r}: filter_fields apply only to a list query.")
    driven = [arg for arg in (_limit_wire_arg(field, spec), spec.id_arg, spec.flatten) if arg]
    if spec.search_fields or spec.filter_fields:
        driven.append("where")
    driven += [_arg_wire(field, name) for name in spec.args]
    driven += list(spec.fixed)
    unknown_args = [arg for arg in driven if arg not in field.args]
    if unknown_args:
        raise ImproperlyConfigured(f"MCP tool {spec.name!r}: {spec.operation} takes no argument(s) {unknown_args}.")
    if spec.search_fields:
        where = assert_input_object_type(get_named_type(field.args["where"].type))
        unknown_search_fields = [name for name in spec.search_fields if name not in where.fields]
        if unknown_search_fields:
            raise ImproperlyConfigured(
                f"MCP tool {spec.name!r}: {spec.operation} cannot search field(s) {unknown_search_fields}."
            )


def _validate_fields(spec: GraphQLTool, node: Any, fields: tuple[ProjectionSpec, ...], *, depth: int) -> None:
    """Recurse the projection tree, rejecting unknown fields and nesting beyond depth 2.

    A branch entry projects a nested object/list; its children are checked against the
    branch's own node. ``sqid`` is always valid (it maps to the GraphQL ``id`` field).
    """

    unknown: list[str] = []
    for entry in fields:
        if isinstance(entry, str):
            if entry != "sqid" and _wire_field(node, entry) not in node.fields:
                unknown.append(_wire_field(node, entry))
            continue
        name, children = entry
        wire = _wire_field(node, name)
        if wire not in node.fields:
            unknown.append(wire)
            continue
        if depth > 2:
            raise ImproperlyConfigured(
                f"MCP tool {spec.name!r}: projection {name!r} nests deeper than the 2-level "
                f"limit (projected by {spec.operation})."
            )
        _validate_fields(spec, get_named_type(node.fields[wire].type), children, depth=depth + 1)
    if unknown:
        raise ImproperlyConfigured(
            f"MCP tool {spec.name!r}: {node.name} has no field(s) {unknown} (projected by {spec.operation})."
        )


def _input_schema(field: Any, spec: GraphQLTool, filter_schema: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the tool's JSON input schema from the one arg the spec drives."""

    properties: dict[str, Any] = {}
    required: list[str] = []
    if spec.limit_arg:
        properties[spec.limit_arg] = {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_QUERY_LIMIT,
            "default": DEFAULT_QUERY_LIMIT,
            "description": "Maximum rows to return.",
        }
    if spec.search_fields:
        properties["search"] = {
            "type": "string",
            "description": "Case-insensitive text contained in a searchable summary field.",
        }
    if filter_schema:
        properties["filter"] = filter_schema
    if spec.id_arg:
        properties["sqid"] = {"type": "string", "description": "Public id of the target record."}
        required.append("sqid")
    if spec.flatten:
        for name, input_field in assert_input_object_type(get_named_type(field.args[spec.flatten].type)).fields.items():
            if name == "id":
                properties["sqid"] = {"type": "string", "description": "Public id of the target record."}
                required.append("sqid")
                continue
            schema, non_null = _json_type(input_field.type)
            properties[to_snake_case(name)] = schema
            if non_null and input_field.default_value is Undefined:
                required.append(to_snake_case(name))
    for name in spec.args:
        arg = field.args[_arg_wire(field, name)]
        schema, non_null = _json_type(arg.type)
        properties[name] = schema if not arg.description else {**schema, "description": arg.description}
        if non_null and arg.default_value is Undefined:
            required.append(name)
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _document(
    op_type: str,
    spec: GraphQLTool,
    field: Any,
    leaves: tuple[_Projection, ...],
    is_list: bool,
    list_result_field: str | None,
    limit_wire_arg: str | None,
) -> str:
    """Render the GraphQL operation document with variable defs and the selection set."""

    used = [arg for arg in (limit_wire_arg, spec.id_arg, spec.flatten) if arg]
    if spec.search_fields or spec.filter_fields:
        used.append("where")
    used += [_arg_wire(field, name) for name in spec.args]
    used += list(spec.fixed)
    used = list(dict.fromkeys(used))
    definitions = []
    for name in used:
        argument = field.args[name]
        variable_type = argument.type
        default = None
        if isinstance(argument.type, GraphQLNonNull) and argument.default_value is not Undefined:
            try:
                default = ast_from_value(argument.default_value, argument.type)
            except Exception:  # noqa: BLE001 - scalar literal conversion must not disable other tools.
                # An omitted nullable variable lets the field apply its native
                # default, including custom scalar values with no literal form.
                variable_type = argument.type.of_type
            if default is None:
                variable_type = argument.type.of_type
        definition = f"${name}: {variable_type}"
        if default is not None:
            definition += f" = {print_ast(default)}"
        definitions.append(definition)
    var_defs = ", ".join(definitions)
    call_args = ", ".join(f"{arg}: ${arg}" for arg in used)
    selection = " ".join(projection.selection() for projection in leaves)
    body = f"{list_result_field} {{ {selection} }}" if list_result_field else selection
    call = f"{spec.operation}({call_args})" if call_args else spec.operation
    header = f"({var_defs})" if var_defs else ""
    return f"{op_type} {header} {{ {call} {{ {body} }} }}"


def _output_schema(node: Any, leaves: tuple[_Projection, ...], is_list: bool) -> dict[str, Any]:
    """Build the advertised output schema (an object; a list wraps under ``result``)."""

    properties = {projection.key: projection.json_schema(node) for projection in leaves}
    row_schema = {"type": "object", "properties": properties}
    if is_list:
        return {"type": "object", "properties": {"result": {"type": "array", "items": row_schema}}}
    return row_schema


def _json_type(gql_type: Any) -> tuple[dict[str, Any], bool]:
    """Map a GraphQL input/output type to ``(JSON Schema, is_non_null)``."""

    if isinstance(gql_type, GraphQLNonNull):
        schema, _ = _json_type(gql_type.of_type)
        return schema, True
    if isinstance(gql_type, GraphQLList):
        item, _ = _json_type(gql_type.of_type)
        return {"type": "array", "items": item}, False
    if isinstance(gql_type, GraphQLEnumType):
        return {"type": "string", "enum": list(gql_type.values)}, False
    if isinstance(gql_type, GraphQLScalarType):
        name = _SCALAR_JSON.get(gql_type.name)
        return ({"type": name} if name else {}), False
    if isinstance(gql_type, GraphQLInputObjectType):
        return {"type": "object"}, False
    return {}, False


def _tool_meta(spec: GraphQLTool, parameters: dict[str, Any]) -> dict[str, Any]:
    """Publish the actor execution contract, with the view-bound defaults of optional arguments."""

    if not spec.view_defaults:
        return ACTOR_EXECUTION_META
    unbound = [
        argument for argument in spec.view_defaults
        if argument not in parameters["properties"] or argument in parameters["required"]
    ]
    if unbound:
        raise ImproperlyConfigured(f"MCP tool {spec.name!r}: view_defaults {unbound} must name optional arguments.")
    return {"angee": {**ACTOR_EXECUTION_META["angee"], "view_defaults": dict(spec.view_defaults)}}


def view_default_arguments(tool: Tool, arguments: Mapping[str, Any], view: Mapping[str, Any] | None) -> dict[str, Any]:
    """Fill a tool's omitted view-bound arguments from the one record the caller is viewing.

    The tool declares the binding (``GraphQLTool.view_defaults``); an argument the caller passed always
    wins. The caller owns which view is in effect and admits it first, as the agents runtime does for a
    conversation's attached view; the filled call still runs the tool's own scoped read.
    """

    filled = dict(arguments)
    contract = (tool.meta or {}).get("angee")
    defaults = contract.get("view_defaults") if isinstance(contract, dict) else None
    if not defaults or not view or view.get("kind") != "record" or not isinstance(sqid := view.get("sqid"), str):
        return filled
    for argument, resource_type in defaults.items():
        if filled.get(argument) in (None, "") and view.get("type") == resource_type:
            filled[argument] = sqid
    return filled


def require_actor_tool(tool: Tool) -> bool:
    """Validate a built-in tool's actor-only execution contract and return its read posture.

    The in-process runtime runs ``Tool.run`` outside any FastMCP request, where
    request-scoped ``Context`` injection and ``get_access_token`` are unavailable.
    A tool admitted there declares :data:`ACTOR_EXECUTION_META` in its native
    ``Tool.meta``; the declaration, never an inspection of the callable, carries
    that fact, and a tool without it fails closed. Every tool explicitly declares
    both ``ToolAnnotations.readOnlyHint`` and ``openWorldHint``; a compiled GraphQL
    tool's read hint must also agree with its root operation type. Only a
    compiled GraphQL mutation can own the transaction required of a writer.
    FastMCP enters through ``Tool._run`` over HTTP and calls the compiler's
    ``run`` method. Both entry points must be intact.
    """

    annotations = tool.annotations
    if annotations is None or annotations.readOnlyHint is None:
        raise ImproperlyConfigured(
            f"Built-in MCP tool {tool.name!r} must explicitly declare ToolAnnotations.readOnlyHint."
        )
    if annotations.openWorldHint is None:
        raise ImproperlyConfigured(
            f"Built-in MCP tool {tool.name!r} must explicitly declare ToolAnnotations.openWorldHint."
        )
    if isinstance(tool, _CompiledTool):
        if tool.op_type not in {"query", "mutation"}:
            raise ImproperlyConfigured(f"GraphQL MCP tool {tool.name!r} has invalid operation type {tool.op_type!r}.")
        if annotations.readOnlyHint is not (tool.op_type == "query"):
            raise ImproperlyConfigured(
                f"GraphQL MCP tool {tool.name!r} readOnlyHint disagrees with its {tool.op_type} operation."
            )
    if not annotations.readOnlyHint and (
        type(tool) is not _CompiledTool
        or tool.run != _CompiledTool.run.__get__(tool)
        or tool._run != Tool._run.__get__(tool)
    ):
        raise ImproperlyConfigured(f"Built-in MCP writer {tool.name!r} must be a compiled GraphQL mutation.")
    contract = (tool.meta or {}).get("angee")
    if not isinstance(contract, dict) or contract.get("execution_context") != "actor":
        raise ImproperlyConfigured(
            f"Built-in MCP tool {tool.name!r} must declare actor-only execution in Tool.meta; "
            "request-scoped FastMCP Context is unavailable in process."
        )
    return annotations.readOnlyHint
