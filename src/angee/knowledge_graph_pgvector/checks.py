"""Validate graph deployment options through Django's native check registry."""

from typing import Any

from django.apps import apps
from django.core.checks import Error, register
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from pydantic import ValidationError
from rebac.field_backing import canonical_model

from angee.base.permissions import declared_rebac_definition
from angee.knowledge_graph_pgvector.options import GraphOptions
from angee.knowledge_graph_pgvector.sources import source_models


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


@register()
def check_graph_source_targets(app_configs: Any, **kwargs: Any) -> list[Error]:
    """Validate composed relation arms even before the new policy is synced."""

    passage = apps.get_model("knowledge_graph_pgvector", "Passage")
    entity = apps.get_model("knowledge_graph_pgvector", "Entity")
    sources = source_models()
    citation_targets = passage.declared_target_models(definition_for=declared_rebac_definition)
    namespace_targets = entity.declared_target_models(definition_for=declared_rebac_definition)
    errors = []
    for source in sources.values():
        namespace = canonical_model(apps.get_model(source.graph_namespace_model))
        if (
            source.graph_source.citation_model not in citation_targets
            or namespace is None
            or namespace._meta.label_lower not in namespace_targets
        ):
            errors.append(
                Error(
                    f"{source._meta.label} needs declared generic source and namespace relation arms.",
                    hint="Extend the Passage and Entity REBAC definitions with field-backed relation arms.",
                    id="knowledge_graph_pgvector.E002",
                )
            )
    return errors
