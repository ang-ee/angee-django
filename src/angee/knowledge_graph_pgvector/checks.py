"""Check database prerequisites and composed search source declarations."""

from django.core.exceptions import ImproperlyConfigured
from django.db import connections


def require_database(using: str = "default") -> None:
    """Require the vector extension on the evidence database."""

    connection = connections[using]
    if connection.vendor != "postgresql":
        raise ImproperlyConfigured("The pgvector retrieval backend requires PostgreSQL with the vector extension.")
    with connection.cursor() as cursor:
        cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
        if not cursor.fetchone()[0]:
            raise ImproperlyConfigured(
                "The vector extension is missing; ask an administrator to CREATE EXTENSION vector before migrate."
            )

