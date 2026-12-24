"""Revision budgets exclude witnesses while retaining permission SQL."""

from types import SimpleNamespace

import pytest
from django.db import InternalError, NotSupportedError, connection, transaction
from django.db.models import Exists
from django.test.utils import CaptureQueriesContext
from rebac.models.generation import SchemaGeneration

from angee.base.testing.queries import (
    assert_flat_list_queries,
    capture_executed_plans,
    is_rebac_revision_read,
    plan_nodes,
    statement_body,
    statement_startswith,
)


def test_list_query_failure_names_the_per_row_delta_and_extra_sql():
    def read(document, variables, *, actor):
        size = variables["limit"]
        return SimpleNamespace(data={"rows": [{}] * size}, statements=size + 1, sql=("SELECT row",) * size)

    with pytest.raises(AssertionError) as failure:
        assert_flat_list_queries(read, root="rows", selection="id", make_rows=lambda size: None, actor=object())
    assert "2 rows=3 queries; 12 rows=13 queries; delta=10; queries/row=1" in str(failure.value)
    assert "10x SELECT row" in str(failure.value)


def test_list_query_comparison_rejects_an_empty_fixture():
    def read(document, variables, *, actor):
        return SimpleNamespace(data={"rows": []}, statements=0, sql=())

    with pytest.raises(AssertionError, match="expected 2 rows, received 0"):
        assert_flat_list_queries(read, root="rows", selection="id", make_rows=lambda size: None, actor=object())


@pytest.mark.parametrize("prefix", [
    "",
    'WITH RECURSIVE ids AS (SELECT "other"."id" FROM "other") ',
    'WITH ids AS (SELECT \'literal ) SELECT\'), nested AS (SELECT * FROM ids) ',
    r"WITH ids AS (SELECT 1 WHERE 'path' LIKE 'p%' ESCAPE '\') ",
    r"WITH ids AS (SELECT E'it\'s ( SELECT') ",
    '/* SELECT ) */ WITH "ids)SELECT" AS (SELECT \'it\'\'s (\' /* ) */) -- SELECT (\n',
])
@pytest.mark.parametrize("body", [
    'SELECT "rows"."id", (SELECT 1) AS probe FROM "rows"',
    'SELECT DISTINCT "rows"."id" FROM "rows"',
    'UPDATE "rows" SET "name" = \'SELECT\'',
    'DELETE FROM "rows"',
    'INSERT INTO "rows" ("name") VALUES (\'SELECT\')',
])
def test_statement_body_keeps_outer_projection_and_verb(prefix, body):
    assert statement_body(prefix + body) == body


def test_statement_body_keeps_transaction_control():
    assert statement_body("BEGIN") == "BEGIN"


COMPOUND = '(SELECT "rows"."id" FROM "rows" GROUP BY 1) UNION ALL (SELECT "other"."id" FROM "other")'


@pytest.mark.parametrize("prefix", [
    "",
    'WITH RECURSIVE ids AS (SELECT "other"."id" FROM "other") ',
    # A CTE whose own body is a parenthesised compound, then one with a column list.
    'WITH RECURSIVE "sets" AS ((SELECT 1) UNION (SELECT 2)), "sample" ("x") AS MATERIALIZED (SELECT 3 LIMIT 5) ',
    'WITH "sample" AS NOT MATERIALIZED (SELECT 3) /* ) (SELECT */ ',
    'DECLARE "_django_curs_1" NO SCROLL CURSOR WITH HOLD FOR ',
    'DECLARE "_django_curs_1" NO SCROLL CURSOR WITH HOLD FOR WITH ids AS (SELECT 1) ',
])
def test_a_parenthesised_compound_statement_is_classified_by_its_first_member(prefix):
    """PostgreSQL receives a Django ``union()`` with each member in parentheses. No data verb
    stands outside them, and the statement was returned whole and counted as no read."""

    sql = prefix + COMPOUND
    assert statement_body(sql) == COMPOUND[1:]
    assert statement_startswith(sql, "SELECT ")
    assert statement_startswith(sql, 'SELECT "rows".')
    assert not statement_startswith(sql, 'SELECT "other".')
    assert not statement_startswith(sql, ("INSERT", "UPDATE", "DELETE"))


def test_a_compound_statement_nested_in_parentheses_is_classified_by_its_first_member():
    sql = 'WITH ids AS (SELECT 1) ((SELECT "rows"."id" FROM "rows") UNION (SELECT 2)) UNION ALL (SELECT 3)'
    assert statement_startswith(sql, 'SELECT "rows".')


@pytest.mark.parametrize("sql", [
    'EXPLAIN (ANALYZE, FORMAT JSON) SELECT "rows"."id" FROM "rows"',
    'WITH "sample" ("x") AS (SELECT 3) SELECT "rows"."id" FROM "rows" WHERE "rows"."id" IN (SELECT 1)',
    'SELECT "rows"."id" FROM "rows" UNION ALL SELECT "other"."id" FROM "other"',
])
def test_parentheses_that_open_no_statement_leave_the_outer_verb(sql):
    assert statement_body(sql).startswith('SELECT "rows"."id" FROM "rows"')


@pytest.mark.parametrize("sql", ["VALUES (1), (2)", "(VALUES (1)) UNION ALL (VALUES (2))", 'SET search_path TO "x"'])
def test_statements_without_a_data_verb_stay_whole(sql):
    assert statement_body(sql) == sql


@pytest.mark.django_db
def test_a_django_combined_query_is_one_read_on_every_vendor():
    """SQLite sends the members bare and PostgreSQL in parentheses: both are one SELECT."""

    generation = SchemaGeneration.objects.all()
    with CaptureQueriesContext(connection) as queries:
        list(generation.values_list("pk").union(generation.values_list("pk"), all=True))
    [query] = queries
    assert statement_startswith(query["sql"], "SELECT ")
    assert connection.vendor != "postgresql" or query["sql"].startswith("(SELECT ")


def test_statement_body_handles_large_permission_plans():
    body = 'SELECT "rows"."id" FROM "rows"'
    cte = " UNION ALL ".join("SELECT 1" for _ in range(2500))
    assert statement_body(f"WITH ids AS ({cte}) {body}") == body


@pytest.mark.parametrize("cursor", ["{sql}", 'DECLARE "_django_curs_1" NO SCROLL CURSOR WITH HOLD FOR {sql}'])
@pytest.mark.parametrize("cte", ["", 'WITH RECURSIVE ids AS (SELECT "other"."id" FROM "other") '])
def test_statement_classification_keeps_application_and_revision_counts(cursor, cte):
    """Inner reads never become application reads or hide the outer witness."""

    revision = 'SELECT "rebac_schemageneration"."revision" FROM "rebac_schemageneration"'
    queries = [cursor.format(sql=cte + body) for body in [
        'SELECT "rows"."id" FROM "rows"',
        'SELECT DISTINCT "rows"."id" FROM "rows"',
        revision,
        'SELECT 1 FROM "rebac_schemageneration"',
    ]]
    queries.append(f'WITH ids AS ({revision}) UPDATE "rows" SET "name" = \'SELECT\'')
    assert sum(statement_startswith(sql, "SELECT ") for sql in queries) == 4
    assert sum(statement_startswith(sql, 'SELECT "rows".') for sql in queries) == 1
    assert sum(statement_startswith(sql, "SELECT DISTINCT ") for sql in queries) == 1
    assert sum(is_rebac_revision_read(sql) for sql in queries) == 1
    assert sum(statement_startswith(sql, ("INSERT", "UPDATE", "DELETE")) for sql in queries) == 1
    assert not any(statement_startswith(sql, 'SELECT "other".') for sql in queries)


@pytest.mark.django_db
def test_revision_classifier_keeps_permission_probes_and_fenced_row_reads_in_the_budget():
    """The schema-generation FROM clause alone does not identify a witness."""

    generation = SchemaGeneration.objects.all()
    with CaptureQueriesContext(connection) as queries:
        list(generation.values_list("revision", flat=True))
        generation.exists()
        list(generation.annotate(_fence=Exists(generation)).values_list("pk", "_fence"))

    assert len(queries) == 3
    assert [is_rebac_revision_read(query["sql"]) for query in queries] == [True, False, False]


def test_plan_nodes_walk_every_node_depth_first():
    plan = {"Node Type": "Nested Loop", "Plans": [
        {"Node Type": "Index Scan", "Plans": [{"Node Type": "Result", "Subplan Name": "SubPlan 1"}]},
        {"Node Type": "CTE Scan"},
    ]}
    assert [node["Node Type"] for node in plan_nodes(plan)] == ["Nested Loop", "Index Scan", "Result", "CTE Scan"]


@pytest.mark.django_db
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN ANALYZE")
def test_executed_plans_run_each_matched_read_again_with_its_parameters():
    """Only matched reads are explained, after the context, each with the values it ran with.

    The session baseline publishes the one generation row, so its key finds a row and another key none.
    """

    generation = SchemaGeneration.objects.all()
    with capture_executed_plans(lambda sql: '"rebac_schemageneration"' in sql and " WHERE " in sql) as plans:
        found = [list(generation.filter(pk=pk).values_list("pk", flat=True)) for pk in (1, 2)]
        list(generation.values_list("pk", flat=True))
        assert plans == []
    assert found == [[1], []]
    assert [(plan["Actual Loops"], plan["Actual Rows"]) for plan in plans] == [(1, 1), (1, 0)]


@pytest.mark.django_db
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN ANALYZE")
def test_executed_plans_replay_after_earlier_writes_and_leave_the_transaction_writable():
    """The read-only replay starts after this transaction wrote, and the transaction writes again after it."""

    generation = SchemaGeneration.objects.filter(pk=1)
    generation.update(revision="before")
    with capture_executed_plans(lambda sql: '"rebac_schemageneration"' in sql) as plans:
        assert list(generation.values_list("revision", flat=True)) == ["before"]
    generation.update(revision="after")
    assert [plan["Actual Rows"] for plan in plans] == [1]
    assert list(generation.values_list("revision", flat=True)) == ["after"]


@pytest.mark.django_db
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN ANALYZE")
def test_executed_plans_refuse_a_matched_write_before_it_runs():
    stored = SchemaGeneration.objects.get(pk=1).revision
    with (
        pytest.raises(ValueError, match="matched a non-SELECT statement"),
        capture_executed_plans(lambda sql: True),
        connection.cursor() as cursor,
    ):
        cursor.execute('UPDATE "rebac_schemageneration" SET "revision" = %s WHERE "id" = %s', ["never", 1])
    assert SchemaGeneration.objects.get(pk=1).revision == stored


@pytest.mark.django_db
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN ANALYZE")
@pytest.mark.parametrize("sql", [
    pytest.param(
        'WITH moved AS (UPDATE "rebac_schemageneration" SET "revision" = %s WHERE "id" = 1 RETURNING "id") '
        'SELECT "id" FROM moved', id="data-modifying-cte",
    ),
    pytest.param('SELECT "id" FROM "rebac_schemageneration" WHERE "revision" <> %s FOR UPDATE', id="for-update"),
    pytest.param("SELECT nextval(pg_get_serial_sequence('django_content_type', 'id')), %s", id="nextval"),
])
def test_executed_plans_let_postgresql_refuse_a_write_inside_a_read(sql):
    """A write inside a SELECT passes the verb check; the read-only replay refuses it, and the transaction goes on."""

    with pytest.raises(InternalError, match="read-only transaction"):
        with capture_executed_plans(lambda captured: captured == sql), connection.cursor() as cursor:
            cursor.execute(sql, ["moved"])
            assert len(cursor.fetchall()) == 1
    assert SchemaGeneration.objects.filter(pk=1).exists()


@pytest.mark.django_db
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN ANALYZE")
def test_executed_plans_refuse_a_matched_executemany():
    with (
        pytest.raises(ValueError, match="executemany"),
        capture_executed_plans(lambda sql: True),
        connection.cursor() as cursor,
    ):
        cursor.executemany('UPDATE "rebac_schemageneration" SET "revision" = %s WHERE "id" = %s', [["many", 2]])


@pytest.mark.django_db
@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL EXPLAIN ANALYZE")
def test_executed_plans_with_nothing_matched_issue_no_statement():
    """An empty capture opens no savepoint, so it also passes inside a transaction marked for rollback."""

    with CaptureQueriesContext(connection) as queries, capture_executed_plans(lambda sql: False) as plans:
        list(SchemaGeneration.objects.values_list("pk", flat=True))
    assert (plans, len(queries)) == ([], 1)
    with transaction.atomic():
        transaction.set_rollback(True)
        with capture_executed_plans(lambda sql: False) as plans:
            pass
    assert plans == []


@pytest.mark.skipif(connection.vendor == "postgresql", reason="The refusal off PostgreSQL")
def test_executed_plans_need_postgresql():
    with pytest.raises(NotSupportedError), capture_executed_plans(lambda sql: True):
        pass
