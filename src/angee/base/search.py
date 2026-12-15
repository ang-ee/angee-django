"""Language-neutral indexing for an author's plain text."""

from typing import Any

from django.contrib.postgres.search import SearchVector
from django.db import connections, models

from angee.base.serialization import strip_null_bytes

SEARCH_CONFIG = "simple"
SEARCH_MAX_BYTES = 512 * 1024


def search_vector(text: str) -> SearchVector:
    """Leave room for lexemes and positions below PostgreSQL's vector limit."""
    prefix = strip_null_bytes(text).encode()[:SEARCH_MAX_BYTES]
    return SearchVector(models.Value(prefix.decode(errors="ignore")), config=SEARCH_CONFIG)


def stamp_search_vector(rows: models.QuerySet[Any], text: str) -> None:
    if connections[rows.db].vendor == "postgresql":
        rows.update(search=search_vector(text))
