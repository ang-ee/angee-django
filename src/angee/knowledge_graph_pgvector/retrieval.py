"""Permission-scoped vector/full-text search and optional stored graph evidence."""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from django.apps import apps
from django.contrib.postgres.search import SearchQuery, SearchRank
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection
from django.db.models import Avg, Case, F, FloatField, Func, Q, Sum, Value, When
from pgvector.django import VectorField
from rebac import system_context

from angee.agents.models import InferenceModelUse
from angee.base.search import SEARCH_CONFIG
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
from angee.knowledge_graph_pgvector.graph import EvidenceGraph
from angee.knowledge_graph_pgvector.options import GraphOptions
from angee.knowledge_graph_pgvector.results import GraphCitation, GraphHit, GraphSearchFailure, GraphSearchResult
from angee.knowledge_graph_pgvector.sources import SourceKey, SourceSnapshot, admitted_deployments, snapshots_for

RRF_K = 60
RETRIEVAL_ARMS = ("vector", "lexical", "hybrid", "hybrid+G0", "hybrid+G1")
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
    def from_passage(cls, passage: Any) -> RankedEvidence:
        return cls(passage.source_key, passage.source_title, passage)


def reciprocal_rank_fusion(
    *direct_arms: Sequence[RankedEvidence],
    first: int,
    discovery_arms: Sequence[Sequence[RankedEvidence]] = (),
) -> list[RankedEvidence]:
    """Fuse typed source ranks and prefer direct support on equal fused scores."""

    scores: dict[SourceKey, float] = defaultdict(float)
    direct_scores: dict[SourceKey, float] = defaultdict(float)
    evidence: dict[SourceKey, tuple[int, RankedEvidence]] = {}
    for index, arm in enumerate((*direct_arms, *discovery_arms)):
        seen = set()
        for rank, hit in enumerate(arm, 1):
            if hit.key in seen:
                continue
            seen.add(hit.key)
            contribution = 1.0 / (RRF_K + rank)
            scores[hit.key] += contribution
            if index < len(direct_arms):
                direct_scores[hit.key] += contribution
            previous = evidence.get(hit.key)
            if previous is None or (hit.passage is not None and (previous[1].passage is None or rank < previous[0])):
                evidence[hit.key] = (rank, hit)
    ordered = sorted(
        scores, key=lambda key: (-scores[key], -direct_scores[key], evidence[key][1].title, key.model, key.pk),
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


def _readable_passages(*, source_models: tuple[str, ...], vault_ids: tuple[int, ...]) -> Any:
    """Bind caller scope first, then allow internal reads of the derived rows."""

    passages = apps.get_model("knowledge_graph_pgvector", "Passage").objects.current_readable(
        source_models=source_models,
        vault_ids=vault_ids,
    )
    return passages.system_context(reason="knowledge_graph_pgvector.retrieve_passages")


def _passage_rows(passages: Any, ids: Iterable[int]) -> list[Any]:
    ids = list(ids)
    rows = passages.select_related("source_content_type").in_bulk(ids)
    return [rows[pk] for pk in ids if pk in rows]


def _lexical_arm(passages: Any, query: str, *, first: int) -> list[RankedEvidence]:
    terms = SearchQuery(query, search_type="websearch", config=SEARCH_CONFIG)
    ids = (
        passages.filter(search=terms)
        .annotate(relevance=SearchRank(F("search"), terms, cover_density=True))
        .first_per_group("source_content_type_id", "source_id", order_by=("-relevance", "ordinal", "pk"), limit=1)
        .order_by("-relevance", "source_title", "source_content_type_id", "source_id", "ordinal", "pk")
        .values_list("pk", flat=True)[:first]
    )
    return [RankedEvidence.from_passage(row) for row in _passage_rows(passages, ids)]


def _embeddings(passages: Any) -> Any:
    return (
        apps.get_model("knowledge_graph_pgvector", "PassageEmbedding")
        .objects.system_context(
            reason="knowledge_graph_pgvector.retrieve_embeddings",
        )
        .filter(
            passage__in=passages,
            model_id=F("passage__embedding_model_id"),
            deployment=F("passage__embedding_deployment"),
        )
        .exclude(deployment="")
    )


def _vector_arm(passages: Any, space: Any, vector: list[float], *, first: int) -> list[RankedEvidence]:
    """Exact cosine ranking within one current deployed space."""

    ids = (
        space.annotate(
            distance=Func(
                F("embedding"),
                Value(vector, output_field=VectorField()),
                function="cosine_distance",
                output_field=FloatField(),
            )
        )
        .first_per_group(
            "passage__source_content_type_id",
            "passage__source_id",
            order_by=("distance", "passage__ordinal", "pk"),
            limit=1,
        )
        .order_by("distance", "passage__source_title", "passage__source_content_type_id", "passage__source_id", "pk")
        .values_list("passage_id", flat=True)[:first]
    )
    return [RankedEvidence.from_passage(row) for row in _passage_rows(passages, ids)]


def _vector_arms(
    passages: Any,
    query: str,
    *,
    first: int,
    report_vaults: bool,
) -> tuple[list[list[RankedEvidence]], list[RetrievalFailure], bool]:
    embeddings = _embeddings(passages)
    spaces = list(
        embeddings.order_by("model_id", "deployment")
        .values_list("model_id", "deployment")
        .distinct()[: MAX_SEARCH_PAGE_SIZE + 1]
    )
    spaces_in_budget = spaces[:MAX_SEARCH_PAGE_SIZE]
    deployments = admitted_deployments(
        (pk for pk, _ in spaces_in_budget), using=passages.db, role=EMBEDDING_ROLE, admit=False
    )
    arms, failures = [], []
    for model_id, deployment in spaces_in_budget:
        space = embeddings.filter(model_id=model_id, deployment=deployment)
        try:
            binding = deployments.get(model_id)
            if binding is None or binding[1] != deployment or not space.exists():
                continue
            with system_context(reason="knowledge_graph_pgvector.query_embedding"):
                vector = _query_embedding(binding[0], deployment, query)
            current = admitted_deployments([model_id], using=passages.db, role=EMBEDDING_ROLE, admit=False)
            if model_id in current and current[model_id][1] == deployment:
                arms.append(_vector_arm(passages, space, vector, first=first))
        except Exception:
            logging.getLogger(__name__).exception("Dropping failed query vector arm", extra={"model_id": model_id})
            vaults = ()
            if report_vaults:
                ids = space.order_by().values_list("passage__namespace_id", flat=True).distinct()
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


def _link_arm(
    passages: Any,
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
    passages = _page_passages(passages)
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
    evidence = {row.source_id: RankedEvidence.from_passage(row) for row in _passage_rows(passages, ids)}
    ranked = []
    for row in neighbours:
        pk = row["neighbour"]
        hit = evidence.get(pk)
        if hit is None:
            hit = RankedEvidence(SourceKey(PAGE_SOURCE, pk), row["title"])
        ranked.append(replace(hit, score=row["score"]))
    return ranked


def _direct_arms(
    passages: Any,
    query: str,
    *,
    first: int,
    report_vaults: bool = False,
) -> tuple[list[list[RankedEvidence]], list[RetrievalFailure], bool]:
    """Read bounded lexical and deployed-space vector candidates once."""

    # A sentinel detects a full candidate arm without returning unbounded rows.
    lexical = _lexical_arm(passages, query, first=first + 1)
    vector_arms, failures, truncated = _vector_arms(passages, query, first=first + 1, report_vaults=report_vaults)
    arms = [lexical, *vector_arms]
    truncated |= any(len(arm) > first for arm in arms)
    return [arm[:first] for arm in arms], failures, truncated


def _candidate_limit(limit: int) -> int:
    return min(MAX_SEARCH_PAGE_SIZE, limit * CANDIDATE_MULTIPLIER)


def _rankings(
    query: str,
    *,
    limit: int,
    vault_ids: tuple[int, ...],
) -> tuple[dict[str, list[RankedEvidence]], Any, list[RetrievalFailure]]:
    """Evaluate direct retrieval alongside experimental link and graph discovery."""

    passages = _readable_passages(source_models=(PAGE_SOURCE,), vault_ids=vault_ids)
    pages = _pages(vault_ids)
    candidates = _candidate_limit(limit)
    arms, failures, _ = _direct_arms(passages, query, first=candidates, report_vaults=True)
    seeds = reciprocal_rank_fusion(*arms, first=candidates)
    links = _link_arm(passages, pages, seeds, first=candidates)
    graph = EvidenceGraph.expand(
        passages,
        [(hit.passage.pk, hit.rank) for hit in seeds if hit.passage is not None],
        query,
        options=GraphOptions.from_settings(),
    )
    graph_ranks = [
        replace(RankedEvidence.from_passage(row), score=score) for row, score in graph.rank(first=candidates)
    ]
    rankings = {
        "vector": reciprocal_rank_fusion(*arms[1:], first=limit + 1),
        "lexical": arms[0][: limit + 1],
        "hybrid": seeds[: limit + 1],
        "hybrid+G0": reciprocal_rank_fusion(*arms, first=limit + 1, discovery_arms=(links,)),
        "hybrid+G1": reciprocal_rank_fusion(
            *arms, first=limit + 1, discovery_arms=(links, graph_ranks),
        ),
    }
    return rankings, pages, failures


def _link_evidence(
    pages: Any,
    passages: Any,
    keys: Iterable[SourceKey],
    *,
    options: GraphOptions,
) -> tuple[list[tuple[SourceKey, SourceKey]], list[Any], bool]:
    """Bound backlink branches under the native resolved and readable link scope."""

    seeds = tuple(sorted(key.pk for key in keys if key.model == PAGE_SOURCE))
    if not seeds:
        return [], [], False
    page_passages = _page_passages(passages)
    pages = pages.filter(pk__in=page_passages.values("source_id"))
    links = _links(pages, seeds)
    pairs = set()
    truncated = False
    for endpoint in ("source_page_id", "target_page_id"):
        rows = (
            links.filter(**{f"{endpoint}__in": seeds})
            .first_per_group(
                endpoint, order_by=("source_page_id", "target_page_id", "pk"), limit=options.degree_cap + 1
            )
            .order_by("source_page_id", "target_page_id", "pk")
            .values_list("source_page_id", "target_page_id")
        )
        counts: dict[int, int] = defaultdict(int)
        index = 0 if endpoint == "source_page_id" else 1
        for row in rows:
            if counts[row[index]] == options.degree_cap:
                truncated = True
                continue
            counts[row[index]] += 1
            pairs.add(row)
    truncated |= len(pairs) > options.node_limit
    pairs = sorted(pairs)[: options.node_limit]
    ids = (
        page_passages.filter(source_id__in={pk for pair in pairs for pk in pair})
        .first_per_group("source_id", order_by=("ordinal", "pk"), limit=1)
        .order_by("source_id")
        .values_list("pk", flat=True)
    )
    rows = _passage_rows(page_passages, ids)
    keys = {row.source_id: row.source_key for row in rows}
    link_keys = [(keys[source], keys[target]) for source, target in pairs if source in keys and target in keys]
    return link_keys, rows, truncated


def search(
    query: str,
    *,
    first: int = 20,
    source_models: tuple[str, ...] = (),
    vault_ids: tuple[int, ...] = (),
    include_graph: bool = False,
) -> GraphSearchResult:
    """Rank readable sources by text and vectors; optionally project their graph.

    Stored graph evidence never discovers or reranks search hits. Python callers
    consuming nodes and edges must explicitly request ``include_graph=True``.
    """

    limit = max(0, min(first, MAX_SEARCH_PAGE_SIZE))
    if not limit or not query.strip():
        return GraphSearchResult()
    require_database()
    passages = _readable_passages(source_models=source_models, vault_ids=vault_ids)
    arms, failures, truncated = _direct_arms(
        passages, query, first=_candidate_limit(limit),
    )
    ranked = reciprocal_rank_fusion(*arms, first=limit + 1)
    snapshots = snapshots_for({hit.key for hit in ranked})
    hits = []
    hit_sources = {}
    graph_seeds = []
    for hit in ranked[:limit]:
        snapshot = snapshots.get(hit.key)
        if snapshot is None or hit.passage is None or not hit.passage.matches_source(snapshot):
            continue
        row = hit.passage
        citation = GraphCitation.from_snapshot(snapshot)
        hits.append(
            GraphHit(
                str(row.sqid),
                len(hits) + 1,
                snapshot.kind,
                citation,
                row.text(snapshot),
                row.field,
                tuple(row.heading_path),
                row.start,
                row.end,
            )
        )
        hit_sources[hit.key] = snapshot
        graph_seeds.append((row.pk, len(hits)))
    result = GraphSearchResult(
        hits=tuple(hits),
        truncated=truncated or len(ranked) > limit,
        failures=tuple(GraphSearchFailure(failure.backend, failure.arm, failure.message) for failure in failures),
    )
    if not include_graph or not hits:
        return result
    graph = EvidenceGraph.expand(passages, graph_seeds, options=GraphOptions.from_settings())
    pages = _pages(vault_ids)
    links, link_evidence, link_truncated = _link_evidence(pages, passages, hit_sources, options=graph.options)
    evidence_sources = snapshots_for(graph.source_keys | {row.source_key for row in link_evidence})
    graph_sources = graph.matching_sources(evidence_sources) | hit_sources
    graph_sources.update(
        (row.source_key, evidence_sources[row.source_key])
        for row in link_evidence
        if row.source_key in evidence_sources and row.matches_source(evidence_sources[row.source_key])
    )
    links = [(source, target) for source, target in links if source in graph_sources and target in graph_sources]
    nodes, edges, graph_truncated = graph.project(hit_sources, graph_sources, links)
    return replace(
        result,
        nodes=nodes,
        edges=edges,
        truncated=result.truncated or graph_truncated or link_truncated,
    )


def _page_results(
    ranked: Sequence[RankedEvidence], pages: dict[int, Any], snapshots: dict[SourceKey, SourceSnapshot], *, first: int
) -> list[RetrievalHit]:
    """Preserve Knowledge's page and passage result shapes at the boundary."""

    hits = []
    for hit in ranked:
        page = pages.get(hit.key.pk)
        if page is None:
            continue
        fields = {}
        if hit.passage is not None:
            snapshot = snapshots.get(hit.key)
            if snapshot is None or not hit.passage.matches_source(snapshot):
                continue
            row = hit.passage
            fields = {
                "heading_path": tuple(row.heading_path),
                "start": row.start,
                "end": row.end,
                "text": row.text(snapshot),
            }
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
        """Evaluate direct retrieval and experimental graph discovery explicitly."""

        limit = max(0, min(first, MAX_SEARCH_PAGE_SIZE))
        ids = tuple(vault.pk for vault in vaults)
        if not limit or not query.strip() or not ids:
            return {arm: RetrievalResult() for arm in RETRIEVAL_ARMS}
        cls.require_database()
        rankings, pages, failures = _rankings(
            query,
            limit=limit,
            vault_ids=ids,
        )
        keys = {hit.key for arm in rankings.values() for hit in arm}
        scoped_pages = pages.in_bulk({key.pk for key in keys})
        snapshots = snapshots_for(keys)
        return {
            arm: RetrievalResult(
                hits=_page_results(ranked, scoped_pages, snapshots, first=limit),
                failures=[] if arm == "lexical" else failures,
            )
            for arm, ranked in rankings.items()
        }

    @classmethod
    def search_many(cls, vaults: Iterable[Any], query: str, *, first: int = 20) -> RetrievalResult:
        """Rank Knowledge pages directly, without graph or backlink discovery."""

        limit = max(0, min(first, MAX_SEARCH_PAGE_SIZE))
        ids = tuple(vault.pk for vault in vaults)
        if not limit or not query.strip() or not ids:
            return RetrievalResult()
        cls.require_database()
        passages = _readable_passages(source_models=(PAGE_SOURCE,), vault_ids=ids)
        arms, failures, _ = _direct_arms(passages, query, first=_candidate_limit(limit), report_vaults=True)
        ranked = reciprocal_rank_fusion(*arms, first=limit + 1)
        pages = _pages(ids).in_bulk({hit.key.pk for hit in ranked})
        return RetrievalResult(
            hits=_page_results(ranked, pages, snapshots_for({hit.key for hit in ranked}), first=limit),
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
        passages = _readable_passages(source_models=(PAGE_SOURCE,), vault_ids=(vault.pk,))
        candidates = _candidate_limit(limit)
        vectors = []
        embeddings = _embeddings(passages.filter(source_id=source.pk))
        space = embeddings.order_by("model_id").values_list("model_id", "deployment").first()
        if space is not None:
            model_id, deployment = space
            current = admitted_deployments([model_id], using=passages.db, role=EMBEDDING_ROLE, admit=False)
            if model_id in current and current[model_id][1] == deployment:
                centroid = embeddings.filter(model_id=model_id, deployment=deployment).aggregate(
                    value=Avg("embedding"),
                )["value"]
                if centroid is not None and any(centroid):
                    neighbours = passages.exclude(source_id=source.pk)
                    vectors = _vector_arm(
                        neighbours,
                        _embeddings(neighbours).filter(model_id=model_id, deployment=deployment),
                        [float(value) for value in centroid],
                        first=candidates,
                    )
        seed = RankedEvidence(SourceKey(PAGE_SOURCE, source.pk), source.title)
        links = _link_arm(passages, pages, [seed], first=candidates)
        ranked = reciprocal_rank_fusion(vectors, links, first=limit + 1)
        keys = {hit.key for hit in ranked}
        return _page_results(ranked, pages.in_bulk({key.pk for key in keys}), snapshots_for(keys), first=limit)
