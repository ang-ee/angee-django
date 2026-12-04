"""Check database prerequisites and composed search source declarations."""

from typing import Any

from django.apps import apps
from django.core.checks import Error, register
from django.core.exceptions import ImproperlyConfigured
from django.db import connections

from angee.base.permissions import declared_rebac_definition
from angee.knowledge_graph_pgvector.sources import source_models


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


@register()
def check_search_source_targets(app_configs: Any, **kwargs: Any) -> list[Error]:
    """Validate composed relation arms even before the new policy is synced."""

    passage = apps.get_model("knowledge_graph_pgvector", "Passage")
    sources = source_models()
    citation_targets = passage.declared_target_models(definition_for=declared_rebac_definition)
    errors = []
    for source in sources.values():
        if source.search_source.citation_model not in citation_targets:
            errors.append(
                Error(
                    f"{source._meta.label} needs a declared generic source relation arm.",
                    hint="Extend the Passage REBAC definition with a field-backed source relation arm.",
                    id="knowledge_graph_pgvector.E002",
                )
            )
    return errors
