"""Validate graph deployment options through Django's native check registry."""

from typing import Any

from django.core.checks import Error, register
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from pydantic import ValidationError

from angee.knowledge_graph_pgvector.options import GraphOptions


@register()
def check_graph_options(app_configs: Any, **kwargs: Any) -> list[Error]:
    try:
        GraphOptions.from_settings()
    except ValidationError as error:
        return [Error(str(error), id="knowledge_graph_pgvector.E001")]
    return []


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
