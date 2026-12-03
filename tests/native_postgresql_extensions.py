"""Exercise the composed host's native PostgreSQL test database: pgvector and autovacuum."""

from django.db import connection
from django.test import TestCase


def tables_autovacuum_visits() -> list[str]:
    """The tables of the connection's schema whose own or TOAST storage still has autovacuum on."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " LEFT JOIN pg_class t ON t.oid = c.reltoastrelid"
            " WHERE c.relkind = 'r' AND n.nspname = ANY(current_schemas(false))"
            " AND NOT (coalesce('autovacuum_enabled=false' = ANY(c.reloptions), false)"
            " AND (t.oid IS NULL OR coalesce('autovacuum_enabled=false' = ANY(t.reloptions), false)))"
            " ORDER BY 1"
        )
        return [name for (name,) in cursor.fetchall()]


class PgvectorDatabaseTests(TestCase):
    def test_untyped_vectors_and_cosine_distance_are_available(self) -> None:
        """The inherited extension supplies variable dimensions and distance SQL."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT vector_dims('[1,0]'::vector), vector_dims('[1,0,0]'::vector), "
                "'[1,0]'::vector <=> '[0,1]'::vector"
            )
            self.assertEqual(cursor.fetchone(), (2, 3, 1.0))


class AutovacuumTests(TestCase):
    def test_every_table_runs_without_autovacuum(self) -> None:
        """The runner's database setup switched autovacuum off on every table it created."""
        self.assertTrue(connection.introspection.django_table_names(only_existing=True))
        self.assertEqual(tables_autovacuum_visits(), [])
