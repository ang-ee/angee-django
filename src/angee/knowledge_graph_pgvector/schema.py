"""Scoped graph evidence and Knowledge compatibility projections."""

from typing import cast

import strawberry
import strawberry_django
from django.apps import apps
from strawberry import auto
from strawberry_django.optimizer import optimize

from angee.graphql.ids import PublicID, public_id_field, require_instance_for_id
from angee.knowledge.schema import PageType
from angee.knowledge_graph_pgvector.retrieval import PgvectorRetrievalBackend, search

Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")


@strawberry_django.type(Vault, name="VaultType", extend=True)
class VaultEmbeddingExtension:
    embedding_model = public_id_field("embedding_model", nullable=True)


@strawberry_django.type(Vault, name="VaultType", extend=True)
class VaultGraphExtractionExtension:
    extraction_model = public_id_field("extraction_model", nullable=True)
    graph_entity_kinds: auto


@strawberry.type
class GraphPgvectorQuery:
    @strawberry.field
    def related_pages(self, info: strawberry.Info, page: PublicID, first: int = 5) -> list[PageType]:
        target = require_instance_for_id(Page, page)
        hits = PgvectorRetrievalBackend.related_to(target, first=first)
        pages = {row.pk: row for row in optimize(Page.objects.filter(pk__in=[hit.page.pk for hit in hits]), info)}
        return cast("list[PageType]", [pages[hit.page.pk] for hit in hits if hit.page.pk in pages])


_PGVECTOR_BUCKET = {
    "query": [GraphPgvectorQuery],
    "type_extensions": [VaultEmbeddingExtension, VaultGraphExtractionExtension],
}


@strawberry.type
class GraphCitationType:
    model: str
    id: str
    title: str


@strawberry.type
class GraphHitType:
    id: str
    rank: int
    kind: str
    citation: GraphCitationType
    text: str
    field: str
    heading_path: list[str]
    start: int
    end: int


@strawberry.type
class GraphNodeType:
    id: str
    kind: str
    label: str
    citation: GraphCitationType | None


@strawberry.type
class GraphEdgeType:
    id: str
    source: str
    target: str
    predicate: str
    citations: list[GraphCitationType]


@strawberry.type
class GraphSearchFailureType:
    backend: str
    arm: str
    message: str


@strawberry.type
class GraphSearchResultType:
    hits: list[GraphHitType]
    nodes: list[GraphNodeType]
    edges: list[GraphEdgeType]
    truncated: bool
    failures: list[GraphSearchFailureType]


@strawberry.type
class GraphSearchQuery:
    @strawberry.field(description="Search text and vectors, then project stored graph evidence around the hits.")
    def graph_search(self, query: str, first: int = 20) -> GraphSearchResultType:
        return cast(GraphSearchResultType, search(query, first=first, include_graph=True))


schemas = {
    "public": {**_PGVECTOR_BUCKET},
    "console": {**_PGVECTOR_BUCKET, "query": [GraphPgvectorQuery, GraphSearchQuery]},
}
