"""Permission-scoped vector and full-text search over current source passages."""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from django.apps import apps
from django.contrib.postgres.search import SearchQuery, SearchRank
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection
from django.db.models import Avg, Case, F, Q, Sum, Value, When
from pgvector.django import CosineDistance
from rebac import system_context

from angee.agents.models import InferenceModelUse
from angee.base.expressions import SEARCH_CONFIG
from angee.knowledge.retrieval import (
    MAX_SEARCH_PAGE_SIZE,
    RetrievalBackend,
    RetrievalFailure,
    RetrievalHit,
    RetrievalResult,
)
from angee.knowledge_graph_pgvector.checks import require_database
from angee.knowledge_graph_pgvector.constants import (
    CANDIDATE_MULTIPLIER,
    EMBEDDING_ROLE,
    PGVECTOR_BACKEND,
    QUERY_CACHE_SECONDS,
)
from angee.knowledge_graph_pgvector.results import SourceCitation, SourceHit, SourceSearchFailure, SourceSearchResult
from angee.knowledge_graph_pgvector.sources import SourceKey, SourceSnapshot, embedding_deployments, snapshots_for

if TYPE_CHECKING:
    from angee.knowledge_graph_pgvector.managers import PassageReadScope
    from angee.knowledge_graph_pgvector.models import Passage
    from angee.knowledge_graph_pgvector.sources import SearchSourceMixin

RRF_K = 60
RETRIEVAL_ARMS = ("vector", "lexical", "hybrid")
PAGE_SOURCE = "knowledge.markdownpage"
PAGE_CITATION = "knowledge.page"
VECTOR_FAILURE = "Query embedding or vector ranking failed; other retrieval arms remain available."


@dataclass(frozen=True)
class RankedEvidence:
    key: SourceKey
    title: str
    passage: Any = None
    rank: int = 1
    score: float | None = None

    @classmethod
    def from_passage(cls, passage: Passage, declaration: type[SearchSourceMixin]) -> RankedEvidence:
        return cls(passage.source_key_for(declaration), passage.source_title, passage)


def reciprocal_rank_fusion(*arms: Sequence[RankedEvidence], first: int) -> list[RankedEvidence]:
    """Fuse typed source ranks and keep the highest-ranked passage for each source."""

    scores: dict[SourceKey, float] = defaultdict(float)
    evidence: dict[SourceKey, tuple[int, RankedEvidence]] = {}
    for arm in arms:
        seen = set()
        for rank, hit in enumerate(arm, 1):
            if hit.key in seen:
                continue
            seen.add(hit.key)
            scores[hit.key] += 1.0 / (RRF_K + rank)
            previous = evidence.get(hit.key)
            if previous is None or (hit.passage is not None and (previous[1].passage is None or rank < previous[0])):
                evidence[hit.key] = (rank, hit)
    ordered = sorted(
        scores, key=lambda key: (-scores[key], evidence[key][1].title, key.model, key.pk),
    )
    return [replace(evidence[key][1], rank=rank, score=scores[key]) for rank, key in enumerate(ordered[:first], 1)]


def _query_embedding(model: Any, deployment: str, query: str) -> list[float]:
    """Cache a query vector within its deployed space and re-admit every lookup."""

    model.require_approved(EMBEDDING_ROLE)
    model.require_capability({InferenceModelUse.EMBEDDING})
    key = f"knowledge.query_embedding:{deployment}:{hashlib.sha256(query.encode()).hexdigest()}"
    vector = cache.get(key)
    if vector is None:
        if connection.in_atomic_block:
            raise RuntimeError("Query embedding must execute outside a database transaction.")
        vector = model.embed([query], input_type="query", role=EMBEDDING_ROLE)[0]
        cache.set(key, vector, timeout=QUERY_CACHE_SECONDS)
    return vector


def _pages(vault_ids: tuple[int, ...]) -> Any:
    rows = (
        apps.get_model("knowledge", "Page")
        .objects.filter(vault__retrieval_class=PGVECTOR_BACKEND, vault__is_trashed=False)
        .untrashed()
        .scoped()
    )
    return rows.filter(vault_id__in=vault_ids) if vault_ids else rows


def _links(pages: Any, seeds: Sequence[int]) -> Any:
    return (
        apps.get_model("knowledge", "Link")
        .objects.filter(
            Q(source_page_id__in=seeds) | Q(target_page_id__in=seeds),
            is_resolved=True,
            source_page__in=pages,
            target_page__in=pages,
        )
        .scoped()
    )


def _ranked_passages[T: Passage](scope: PassageReadScope[T], ids: Iterable[int]) -> list[RankedEvidence]:
    ids = list(ids)
    rows = scope.passages.in_bulk(ids)
    return [
        RankedEvidence.from_passage(row, scope.sources[row.source_content_type_id])
        for pk in ids
        if (row := rows.get(pk)) is not None
    ]


def _lexical_arm[T: Passage](scope: PassageReadScope[T], query: str, *, first: int) -> list[RankedEvidence]:
    terms = SearchQuery(query, search_type="websearch", config=SEARCH_CONFIG)
    ids = (
        scope.passages.filter(search=terms)
        .annotate(relevance=SearchRank(F("search"), terms, cover_density=True))
        .first_per_group("source_content_type_id", "source_id", order_by=("-relevance", "ordinal", "pk"), limit=1)
        .order_by("-relevance", "source_title", "source_content_type_id", "source_id", "ordinal", "pk")
        .values_list("pk", flat=True)[:first]
    )
    return _ranked_passages(scope, ids)


def _embedded_passages(passages: Any) -> Any:
    """Join only the vector matching a current passage's selected deployment."""

    return passages.filter(
        embeddings__model_id=F("embedding_model_id"),
        embeddings__deployment=F("embedding_deployment"),
    ).exclude(embedding_deployment="")


def _vector_arm[T: Passage](
    scope: PassageReadScope[T], space: Any, vector: list[float], *, first: int,
) -> list[RankedEvidence]:
    """Exact cosine ranking within one current deployed space."""

    ids = (
        space.annotate(distance=CosineDistance("embeddings__embedding", vector))
        .first_per_group(
            "source_content_type_id",
            "source_id",
            order_by=("distance", "ordinal", "embeddings__pk"),
            limit=1,
        )
        .order_by("distance", "source_title", "source_content_type_id", "source_id", "embeddings__pk")
        .values_list("pk", flat=True)[:first]
    )
    return _ranked_passages(scope, ids)


def _vector_arms[T: Passage](
    scope: PassageReadScope[T],
    query: str,
    *,
    first: int,
    report_vaults: bool,
) -> tuple[list[list[RankedEvidence]], list[RetrievalFailure], bool]:
    if not scope.deployments:
        return [], [], False
    embedded = _embedded_passages(scope.passages)
    if len(scope.deployments) == 1:
        # The live probe before embedding also establishes singleton eligibility.
        spaces = list(scope.deployments)
    else:
        # Let the scoped vector query find eligible spaces in one round trip,
        # including when many source selections have no current indexed vectors.
        fields = ("embedding_model_id", "embedding_deployment")
        spaces = list(embedded.order_by(*fields).values_list(*fields).distinct()[: MAX_SEARCH_PAGE_SIZE + 1])
    spaces_in_budget = spaces[:MAX_SEARCH_PAGE_SIZE]
    deployments = embedding_deployments(
        (pk for pk, _ in spaces_in_budget), using=scope.passages.db, admit=False
    )
    arms, failures = [], []
    for model_id, deployment in spaces_in_budget:
        space = embedded.filter(embedding_model_id=model_id, embedding_deployment=deployment)
        try:
            binding = deployments.get(model_id)
            if binding is None or binding[1] != deployment or not space.exists():
                continue
            with system_context(reason="knowledge_graph_pgvector.query_embedding"):
                vector = _query_embedding(binding[0], deployment, query)
            current = embedding_deployments([model_id], using=scope.passages.db, admit=False)
            if model_id in current and current[model_id][1] == deployment:
                arms.append(_vector_arm(scope, space, vector, first=first))
        except Exception:
            logging.getLogger(__name__).exception("Dropping failed query vector arm", extra={"model_id": model_id})
            vaults: tuple[str, ...] = ()
            if report_vaults:
                ids = space.order_by().values_list("namespace_id", flat=True).distinct()
                vaults = tuple(
                    str(vault.sqid)
                    for vault in apps.get_model("knowledge", "Vault").objects.filter(pk__in=ids).order_by("pk")
                )
            failures.append(
                RetrievalFailure(backend=PGVECTOR_BACKEND, arm="vector", vaults=vaults, message=VECTOR_FAILURE)
            )
    return arms, failures, len(spaces) > MAX_SEARCH_PAGE_SIZE


def _page_passages(passages: Any) -> Any:
    page_type = SourceKey(PAGE_CITATION, 0).content_type(passages.db)
    return passages.filter(source_content_type_id=page_type.pk)


def _link_arm[T: Passage](
    scope: PassageReadScope[T],
    pages: Any,
    seeds: Sequence[RankedEvidence],
    *,
    first: int,
) -> list[RankedEvidence]:
    """Rank a bounded one-hop structural arm, weighing outbound evidence twice."""

    contributions = {
        hit.key.pk: hit.score if hit.score is not None else 1 / (RRF_K + hit.rank)
        for hit in seeds
        if hit.key.model == PAGE_SOURCE
    }
    if not contributions:
        return []
    passages = _page_passages(scope.passages)
    outgoing = Q(source_page_id__in=contributions)
    incoming = Q(target_page_id__in=contributions)
    weights = [
        when
        for pk, score in sorted(contributions.items())
        for when in (When(source_page_id=pk, then=Value(score)), When(target_page_id=pk, then=Value(0.5 * score)))
    ]
    neighbours = list(
        _links(pages, tuple(contributions))
        .exclude(outgoing & incoming)
        .annotate(
            neighbour=Case(When(outgoing, then=F("target_page_id")), default=F("source_page_id")),
            title=Case(When(outgoing, then=F("target_page__title")), default=F("source_page__title")),
            weight=Case(*weights, default=Value(0.0)),
        )
        .values("neighbour", "title")
        .annotate(score=Sum("weight"))
        .order_by("-score", "title", "neighbour")[:first]
    )
    ids = (
        passages.filter(source_id__in=[row["neighbour"] for row in neighbours])
        .first_per_group("source_id", order_by=("ordinal", "pk"), limit=1)
        .order_by("source_id")
        .values_list("pk", flat=True)
    )
    evidence = {hit.key.pk: hit for hit in _ranked_passages(scope, ids)}
    ranked = []
    for row in neighbours:
        pk = row["neighbour"]
        hit = evidence.get(pk)
        if hit is None:
            hit = RankedEvidence(SourceKey(PAGE_SOURCE, pk), row["title"])
        ranked.append(replace(hit, score=row["score"]))
    return ranked


def _direct_arms[T: Passage](
    scope: PassageReadScope[T],
    query: str,
    *,
    first: int,
    report_vaults: bool = False,
) -> tuple[list[list[RankedEvidence]], list[RetrievalFailure], bool]:
    """Read bounded lexical and deployed-space vector candidates once."""

    # A sentinel detects a full candidate arm without returning unbounded rows.
    lexical = _lexical_arm(scope, query, first=first + 1)
    vector_arms, failures, truncated = _vector_arms(scope, query, first=first + 1, report_vaults=report_vaults)
    arms = [lexical, *vector_arms]
    truncated |= any(len(arm) > first for arm in arms)
    return [arm[:first] for arm in arms], failures, truncated


def _candidate_limit(limit: int) -> int:
    return min(MAX_SEARCH_PAGE_SIZE, limit * CANDIDATE_MULTIPLIER)


def search(
    query: str,
    *,
    first: int = 20,
    source_models: tuple[str, ...] = (),
    vault_ids: tuple[int, ...] = (),
) -> SourceSearchResult:
    """Rank current readable sources by full-text and embedding similarity."""

    limit = max(0, min(first, MAX_SEARCH_PAGE_SIZE))
    if not limit or not query.strip():
        return SourceSearchResult()
    try:
        require_database()
    except ImproperlyConfigured as error:
        return SourceSearchResult(failures=(SourceSearchFailure(PGVECTOR_BACKEND, "database", str(error)),))
    scope = apps.get_model("knowledge_graph_pgvector", "Passage").objects.readable_scope(
        source_models=source_models, vault_ids=vault_ids,
    ).read_evidence()
    arms, failures, truncated = _direct_arms(
        scope, query, first=_candidate_limit(limit),
    )
    ranked = reciprocal_rank_fusion(*arms, first=limit + 1)
    snapshots = snapshots_for({hit.key for hit in ranked})
    hits: list[SourceHit] = []
    for hit in ranked[:limit]:
        snapshot = snapshots.get(hit.key)
        if snapshot is None or hit.passage is None:
            continue
        row = hit.passage
        declaration = scope.sources[row.source_content_type_id]
        if not row.matches_source(snapshot, declaration=declaration):
            continue
        citation = SourceCitation.from_snapshot(snapshot)
        locator = row.locator(snapshot)
        hits.append(
            SourceHit(
                str(row.sqid),
                len(hits) + 1,
                snapshot.kind,
                citation,
                row.text(snapshot, declaration=declaration),
                locator.field,
                locator.heading_path,
                locator.start,
                locator.end,
            )
        )
    return SourceSearchResult(
        hits=tuple(hits),
        truncated=truncated or len(ranked) > limit,
        failures=tuple(SourceSearchFailure(failure.backend, failure.arm, failure.message) for failure in failures),
    )


def _page_results[T: Passage](
    scope: PassageReadScope[T],
    ranked: Sequence[RankedEvidence],
    pages: dict[int, Any],
    snapshots: dict[SourceKey, SourceSnapshot],
    *,
    first: int,
) -> list[RetrievalHit]:
    """Preserve Knowledge's page and passage result shapes at the boundary."""

    hits: list[RetrievalHit] = []
    for hit in ranked:
        page = pages.get(hit.key.pk)
        if page is None:
            continue
        fields = {}
        if hit.passage is not None:
            snapshot = snapshots.get(hit.key)
            row = hit.passage
            declaration = scope.sources[row.source_content_type_id]
            if snapshot is None or not row.matches_source(snapshot, declaration=declaration):
                continue
            fields = {"text": row.text(snapshot, declaration=declaration)}
            if not row.title_only:
                fields.update(heading_path=tuple(row.heading_path), start=row.start, end=row.end)
        hits.append(RetrievalHit(page=page, rank=len(hits) + 1, score=hit.score, **fields))
        if len(hits) == first:
            break
    return hits


class PgvectorRetrievalBackend(RetrievalBackend):
    """Adapt shared ranking to Knowledge's existing page contracts."""

    key = PGVECTOR_BACKEND
    label = "Pgvector (hybrid)"
    require_database = staticmethod(require_database)

    @classmethod
    def validate_selection(cls, vault: Any) -> None:
        try:
            cls.require_database()
        except ImproperlyConfigured as error:
            raise ValidationError({"retrieval_class": str(error)}) from error

    @staticmethod
    def pages(vaults: Iterable[Any]) -> Any:
        ids = tuple(vault.pk for vault in vaults)
        return _pages(ids) if ids else _pages(()).none()

    @classmethod
    def rankings(cls, vaults: Iterable[Any], query: str, *, first: int = 20) -> dict[str, RetrievalResult]:
        """Evaluate lexical, vector and hybrid retrieval for the selected vaults."""

        limit = max(0, min(first, MAX_SEARCH_PAGE_SIZE))
        ids = tuple(vault.pk for vault in vaults)
        if not limit or not query.strip() or not ids:
            return {arm: RetrievalResult() for arm in RETRIEVAL_ARMS}
        cls.require_database()
        scope = apps.get_model("knowledge_graph_pgvector", "Passage").objects.readable_scope(
            source_models=(PAGE_SOURCE,), vault_ids=ids,
        ).read_evidence()
        arms, failures, _ = _direct_arms(scope, query, first=_candidate_limit(limit), report_vaults=True)
        rankings = {
            "vector": reciprocal_rank_fusion(*arms[1:], first=limit + 1),
            "lexical": arms[0][: limit + 1],
            "hybrid": reciprocal_rank_fusion(*arms, first=limit + 1),
        }
        keys = {hit.key for arm in rankings.values() for hit in arm}
        scoped_pages = _pages(ids).in_bulk({key.pk for key in keys})
        snapshots = snapshots_for(keys)
        return {
            arm: RetrievalResult(
                hits=_page_results(scope, ranked, scoped_pages, snapshots, first=limit),
                failures=[] if arm == "lexical" else failures,
            )
            for arm, ranked in rankings.items()
        }

    @classmethod
    def search_many(cls, vaults: Iterable[Any], query: str, *, first: int = 20) -> RetrievalResult:
        """Rank readable Knowledge pages by full-text and embedding similarity."""

        limit = max(0, min(first, MAX_SEARCH_PAGE_SIZE))
        ids = tuple(vault.pk for vault in vaults)
        if not limit or not query.strip() or not ids:
            return RetrievalResult()
        cls.require_database()
        scope = apps.get_model("knowledge_graph_pgvector", "Passage").objects.readable_scope(
            source_models=(PAGE_SOURCE,), vault_ids=ids,
        ).read_evidence()
        arms, failures, _ = _direct_arms(scope, query, first=_candidate_limit(limit), report_vaults=True)
        ranked = reciprocal_rank_fusion(*arms, first=limit + 1)
        pages = _pages(ids).in_bulk({hit.key.pk for hit in ranked})
        return RetrievalResult(
            hits=_page_results(scope, ranked, pages, snapshots_for({hit.key for hit in ranked}), first=limit),
            failures=failures,
        )

    @classmethod
    def related_to(cls, page: Any, *, first: int = 5) -> list[RetrievalHit]:
        """Fuse deployed-space centroid neighbours and readable structural links."""

        limit = max(0, min(first, MAX_SEARCH_PAGE_SIZE))
        if not limit:
            return []
        source = apps.get_model("knowledge", "Page").objects.untrashed().filter(pk=page.pk).first()
        if source is None:
            return []
        vault = (
            apps.get_model("knowledge", "Vault")
            .objects.untrashed()
            .filter(pk=source.vault_id, retrieval_class=cls.key)
            .first()
        )
        if vault is None:
            return []
        cls.require_database()
        pages = _pages((vault.pk,))
        scope = apps.get_model("knowledge_graph_pgvector", "Passage").objects.readable_scope(
            source_models=(PAGE_SOURCE,), vault_ids=(vault.pk,),
        ).read_evidence()
        candidates = _candidate_limit(limit)
        vectors = []
        embedded = _embedded_passages(scope.passages)
        source_embeddings = embedded.filter(source_id=source.pk)
        space = source_embeddings.order_by("embedding_model_id").values_list(
            "embedding_model_id", "embedding_deployment",
        ).first()
        if space is not None:
            model_id, deployment = space
            current = embedding_deployments([model_id], using=scope.passages.db, admit=False)
            if model_id in current and current[model_id][1] == deployment:
                centroid = source_embeddings.filter(
                    embedding_model_id=model_id, embedding_deployment=deployment,
                ).aggregate(value=Avg("embeddings__embedding"))["value"]
                if centroid is not None and any(centroid):
                    neighbours = embedded.filter(
                        embedding_model_id=model_id, embedding_deployment=deployment,
                    ).exclude(source_id=source.pk)
                    vectors = _vector_arm(
                        scope,
                        neighbours,
                        [float(value) for value in centroid],
                        first=candidates,
                    )
        seed = RankedEvidence(SourceKey(PAGE_SOURCE, source.pk), source.title)
        links = _link_arm(scope, pages, [seed], first=candidates)
        ranked = reciprocal_rank_fusion(vectors, links, first=limit + 1)
        keys = {hit.key for hit in ranked}
        return _page_results(scope, ranked, pages.in_bulk({key.pk for key in keys}), snapshots_for(keys), first=limit)
