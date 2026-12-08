"""Scoped source search and related Knowledge pages."""

from typing import cast

import strawberry
import strawberry_django
from django.apps import apps
from strawberry_django.optimizer import optimize

from angee.graphql.ids import PublicID, public_id_field, require_instance_for_id
from angee.knowledge.schema import PageType
from angee.knowledge_graph_pgvector.retrieval import PgvectorRetrievalBackend, search

Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")


@strawberry_django.type(Vault, name="VaultType", extend=True)
class VaultEmbeddingExtension:
    embedding_model = public_id_field("embedding_model", nullable=True)


@strawberry.type
class PgvectorQuery:
    @strawberry.field
    def related_pages(self, info: strawberry.Info, page: PublicID, first: int = 5) -> list[PageType]:
        target = require_instance_for_id(Page, page)
        hits = PgvectorRetrievalBackend.related_to(target, first=first)
        pages = {row.pk: row for row in optimize(Page.objects.filter(pk__in=[hit.page.pk for hit in hits]), info)}
        return cast("list[PageType]", [pages[hit.page.pk] for hit in hits if hit.page.pk in pages])


_PGVECTOR_BUCKET = {
    "query": [PgvectorQuery],
    "type_extensions": [VaultEmbeddingExtension],
}


@strawberry.type
class SourceCitationType:
    model: str
    id: str
    title: str


@strawberry.type
class SourceHitType:
    id: str
    rank: int
    kind: str
    citation: SourceCitationType
    text: str
    field: str
    heading_path: list[str]
    start: int
    end: int


@strawberry.type
class SourceSearchFailureType:
    backend: str
    arm: str
    message: str


@strawberry.type
class SourceSearchResultType:
    hits: list[SourceHitType]
    truncated: bool
    failures: list[SourceSearchFailureType]


@strawberry.type
class SourceSearchQuery:
    @strawberry.field(description="Search current readable source passages by full-text and embedding similarity.")
    def search_sources(self, query: str, first: int = 20) -> SourceSearchResultType:
        return cast(SourceSearchResultType, search(query, first=first))


schemas = {
    "public": {**_PGVECTOR_BUCKET},
    "console": {**_PGVECTOR_BUCKET, "query": [PgvectorQuery, SourceSearchQuery]},
}
