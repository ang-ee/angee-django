"""Classify native Django query captures by their outer statement, and explain them on PostgreSQL.

CTE definitions are part of one statement, not extra application reads. Use the
sqlparse lexer rather than grouping the full syntax tree: permission plans can
exceed the parser's grouping limits. This module imports before Django setup.
"""

from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from django.db import NotSupportedError, connection, transaction
from sqlparse import keywords
from sqlparse.lexer import Lexer
from sqlparse.tokens import DML, Comment, Punctuation, String, Whitespace

# Django's SQLite and PostgreSQL SQL uses standard quoted strings. A bare
# backslash does not escape a quote (SQLite emits ESCAPE '\' for LIKE).
# PostgreSQL's explicit E strings retain their native backslash escapes.
_STATEMENT_LEXER = Lexer()
_STATEMENT_LEXER.default_initialization()
_STATEMENT_LEXER.set_SQL_REGEX([
    (r"(?:E'(?:''|\\.|[^'])*'|'(?:''|[^'])*')", token) if token is String.Single else (pattern, token)
    for pattern, token in keywords.SQL_REGEX
])

# What stands before the parenthesis that opens a compound outer statement:
# nothing, the end of the last CTE, or a cursor declaration's FOR. A CTE's body
# follows AS or MATERIALIZED and its column list follows its name.
_BEFORE_COMPOUND = (None, ")", "FOR")


def statement_body(sql: str) -> str:
    """Return the data statement after CTEs or a PostgreSQL cursor declaration.

    Parentheses inside comments, literals and quoted identifiers do not alter
    nesting. Preserve the outer projection and predicates verbatim so callers
    can still assert their shape. Statements without a data verb are unchanged.

    A compound outer statement whose members are parenthesised, as PostgreSQL
    receives a Django ``union()``: ``(SELECT …) UNION ALL (SELECT …)``, is
    returned from its first member's verb, so it is classified by that member.
    """

    tokens = _STATEMENT_LEXER.get_tokens(sql)
    depth = 0
    # Inside the parentheses that open a compound outer statement.
    compound = False
    # The last token met outside every parenthesis, comments and spaces aside.
    previous: str | None = None
    for kind, value in tokens:
        if kind is DML and (depth == 0 or compound):
            return value + "".join(value for _, value in tokens)
        if kind is Punctuation and value == "(":
            if depth == 0:
                compound = previous in _BEFORE_COMPOUND
            depth += 1
        elif kind is Punctuation and value == ")":
            depth -= 1
            if depth == 0:
                compound, previous = False, ")"
        elif depth == 0 and kind not in Whitespace and kind not in Comment:
            previous = value.upper()
    return sql


def statement_startswith(sql: str, prefix: str | tuple[str, ...]) -> bool:
    """Match an exact outer-statement prefix, excluding cursor wrappers and CTEs.

    A table/column prefix distinguishes application projections from permission
    reads; a verb prefix counts all reads or writes. Matching is case-sensitive,
    like the SQL Django emits. Each captured entry still counts as one statement.
    """

    return statement_body(sql).startswith(prefix)


def is_rebac_revision_read(sql: str) -> bool:
    """Identify revision witnesses without excluding fenced permission reads."""

    return statement_startswith(sql, 'SELECT "rebac_schemageneration"."revision"')


def assert_flat_list_queries(
    read: Callable[..., Any],
    *,
    root: str,
    selection: str,
    make_rows: Callable[[int], Any],
    actor: Any,
    arguments: str = "",
) -> tuple[Any, Any]:
    """Assert a real GraphQL list uses equal SQL counts for 2 and 12 rows.

    ``read`` is ``measure_graphql_document`` bound to the caller's real schema
    with ``functools.partial``. The GraphQL addon owns execution; this foundation
    helper owns the comparison. ``make_rows(12)`` seeds outside measurement.
    ``arguments`` adds literal filters/order to ``limit`` and ``offset``.
    Each page gets a warm request. Exact cardinalities prevent an empty or
    redacted list from passing. Returned reads expose the answers for assertions.
    Failures include the extra captured, parameterized SQL statements.
    """

    make_rows(12)
    document = (
        f"query ListQueryCount($limit: Int!) {{ {root}(limit: $limit, offset: 0"
        f"{', ' + arguments if arguments else ''}) {{ {selection} }} }}"
    )
    reads = []
    for size in (2, 12):
        read(document, {"limit": size}, actor=actor)
        measured = read(document, {"limit": size}, actor=actor)
        assert len(measured.data[root]) == size, (
            f"{root}: expected {size} rows, received {len(measured.data[root])}; the fixture must fill both pages."
        )
        reads.append(measured)
    small, large = reads
    delta = large.statements - small.statements
    extra = Counter(large.sql) - Counter(small.sql)
    assert delta == 0, (
        f"{root} {{ {selection} }}: 2 rows={small.statements} queries; 12 rows={large.statements} queries; "
        f"delta={delta}; queries/row={delta / 10:g}.\nExtra SQL:\n"
        + "\n".join(f"{count}x {sql}" for sql, count in extra.items())
    )
    return small, large


@dataclass(frozen=True)
class PlannerMemory:
    """PostgreSQL's planning allocation for one captured, parameterized statement, in KiB."""

    used_kib: int
    allocated_kib: int


def supports_planner_memory() -> bool:
    """Whether the active database supports PostgreSQL's EXPLAIN MEMORY contract."""

    return connection.vendor == "postgresql" and connection.get_database_version() >= (17,)


@contextmanager
def _explained_on_exit(
    match: Callable[[str], bool], options: str, *, refuse: Callable[[str], str | None] = lambda sql: None,
) -> Iterator[list[Any]]:
    """Capture matching statements with their parameters; EXPLAIN each with ``options`` on exit.

    Django's execute wrapper keeps SQL and parameters together. A statement is
    recorded once it has run, so one that failed is not explained; ``refuse``
    names why a matched statement must not run at all, and it then raises
    before the statement reaches the database. One EXPLAIN needs one set of
    parameters, so a matched ``executemany`` raises too. The explained runs
    happen in a read-only transaction or savepoint that is rolled back, and see
    the database as it stands when the context exits. The yielded list holds
    PostgreSQL's JSON documents, in execution order, once the context exits.
    """

    statements = []
    documents: list[Any] = []

    def capture(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if not match(sql):
            return execute(sql, params, many, context)
        if many:
            raise ValueError(f"Cannot explain a matched executemany statement: {sql[:200]}")
        if reason := refuse(sql):
            raise ValueError(f"{reason}: {sql[:200]}")
        result = execute(sql, params, many, context)
        statements.append((sql, params))
        return result

    with connection.execute_wrapper(capture):
        yield documents
    if not statements:
        return
    with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
        cursor.execute("SET LOCAL transaction_read_only = on")
        for sql, params in statements:
            cursor.execute(f"EXPLAIN ({options}, FORMAT JSON) {sql}", params)
            documents.append(cursor.fetchone()[0][0])
        transaction.set_rollback(True, using=connection.alias)


@contextmanager
def capture_planner_memory(match: Callable[[str], bool]) -> Iterator[list[PlannerMemory]]:
    """EXPLAIN matching read statements after the read; populate measurements on context exit.

    EXPLAIN never executes the read again (no ANALYZE). A document may plan multiple
    statements: summing their allocations measures total planning work, not peak
    resident memory. Callers assert the expected statement count and returned rows.
    """

    if not supports_planner_memory():
        raise NotSupportedError("EXPLAIN MEMORY requires PostgreSQL 17 or later")
    plans: list[PlannerMemory] = []
    with _explained_on_exit(match, "MEMORY, SUMMARY") as documents:
        yield plans
    plans.extend(
        PlannerMemory(document["Planning"]["Memory Used"], document["Planning"]["Memory Allocated"])
        for document in documents
    )


@contextmanager
def capture_executed_plans(match: Callable[[str], bool]) -> Iterator[list[dict[str, Any]]]:
    """Run matching reads again under ``EXPLAIN (ANALYZE, FORMAT JSON)``; populate their root plans on exit.

    Use it to assert what PostgreSQL executed for a statement that a verb issues,
    such as the loops of a per-row subplan; a queryset in hand uses Django's own
    ``QuerySet.explain(analyze=True, format="json")``. Each plan is the document's
    ``Plan`` node; walk it with :func:`plan_nodes`. Planner settings the caller
    set for its transaction apply to the replay as well.

    The replay is a second run, after the context: it sees the rows as they
    stand on exit, so capture a verb that only reads, or match the verb's last
    read. A matched statement whose outer verb is not ``SELECT`` raises before it
    runs. The replay runs in a read-only savepoint that is rolled back:
    PostgreSQL refuses a write inside a read (a data-modifying CTE,
    ``FOR UPDATE``, ``nextval``), and the rollback undoes the rest (a
    ``SELECT INTO`` table, a ``set_config``). Session-level advisory lock
    functions act outside that rollback (``pg_advisory_lock``,
    ``pg_try_advisory_lock``, ``pg_advisory_unlock`` and their shared and
    ``unlock_all`` variants, as the lock backend in ``angee.base.locks`` issues):
    the match must exclude them. Callers assert the expected statement count
    and returned rows.
    """

    if connection.vendor != "postgresql":
        raise NotSupportedError("EXPLAIN (ANALYZE, FORMAT JSON) requires PostgreSQL")

    def non_select(sql: str) -> str | None:
        return None if statement_startswith(sql, "SELECT") else "capture_executed_plans matched a non-SELECT statement"

    plans: list[dict[str, Any]] = []
    with _explained_on_exit(match, "ANALYZE", refuse=non_select) as documents:
        yield plans
    plans.extend(document["Plan"] for document in documents)


def plan_nodes(plan: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Every node of a PostgreSQL JSON plan, depth first: init plans, subplans and CTEs are its children."""

    yield plan
    for child in plan.get("Plans", ()):
        yield from plan_nodes(child)
