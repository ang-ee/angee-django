"""PostgreSQL test databases inherit the extensions their source models require and run without autovacuum."""

from pathlib import Path

import pytest
from django.db import connection

from tests.composed_host import run_composed_tests
from tests.native_postgresql_extensions import tables_autovacuum_visits

pytestmark = pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL extensions required")


def test_pytest_database_has_vector_extension(db: None) -> None:
    """Native pytest database setup needs vector even with migrations disabled."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT extname FROM pg_extension WHERE extname = %s", ["vector"])
        assert cursor.fetchone() == ("vector",)


def test_pytest_database_tables_run_without_autovacuum(db: None) -> None:
    """The plugin switched autovacuum off on every table, and its TOAST table, once the database was set up."""
    assert connection.introspection.django_table_names(only_existing=True)
    assert tables_autovacuum_visits() == []


def test_composed_pgvector_database_inherits_vector(tmp_path: Path, subtests: pytest.Subtests) -> None:
    """The composed host creates its own database and the pgvector addon tables, with autovacuum off."""
    run_composed_tests(
        tmp_path, subtests, app="angee.knowledge_graph_pgvector", postgresql=("tests.native_postgresql_extensions",),
    )
