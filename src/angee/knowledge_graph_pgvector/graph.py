"""Bounded graph traversal and projection over current readable passages."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import networkx as nx
from django.apps import apps
from django.contrib.postgres.search import SearchQuery, SearchVector
from django.db.models import Exists, F, OuterRef, Q, Value
from networkx.utils import UnionFind

from angee.base.search import SEARCH_CONFIG
from angee.knowledge_graph_pgvector.options import GraphOptions
from angee.knowledge_graph_pgvector.results import GraphCitation, GraphEdge, GraphNode
from angee.knowledge_graph_pgvector.sources import SourceKey, SourceSnapshot


@dataclass(frozen=True)
class Mention:
    pk: int
    passage: int
    entity: int
    kind: str
    name_key: str
    name: str


@dataclass(frozen=True)
class Relation:
    pk: int
    passage: int
    subject: int
    object: int
    predicate: str
    weight: float


def _mention_rows(mentions: Any) -> Iterable[Mention]:
    fields = ("pk", "passage_id", "entity_id", "entity__kind", "name_key", "name")
    return (Mention(*row) for row in mentions.values_list(*fields))


def _relation_rows(relations: Any) -> Iterable[Relation]:
    return (
        Relation(*row)
        for row in relations.values_list("pk", "passage_id", "subject_id", "object_id", "predicate", "weight")
    )


def _id(kind: str, *fields: str) -> str:
    identity = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    return f"{kind}:{hashlib.sha256(identity.encode()).hexdigest()}"


def _source_id(snapshot: SourceSnapshot) -> str:
    return _id("source", snapshot.citation_model, snapshot.citation_id)


class GraphTraversal:
    """Read internal rows through the caller-bound passage set."""

    def __init__(self, passages: Any, options: GraphOptions) -> None:
        self.passages = passages.graph_current()
        self.options = options
        self.mentions = (
            apps.get_model("knowledge_graph_pgvector", "EntityMention")
            .objects.system_context(
                reason="knowledge_graph_pgvector.retrieve_mentions",
            )
            .filter(passage__in=self.passages)
        )
        self.relations = (
            apps.get_model("knowledge_graph_pgvector", "EntityEdge")
            .objects.system_context(
                reason="knowledge_graph_pgvector.retrieve_relations",
            )
            .filter(
                passage__in=self.passages,
            )
            .filter(
                Exists(self.mentions.filter(entity_id=OuterRef("subject_id"))),
                Exists(self.mentions.filter(entity_id=OuterRef("object_id"))),
            )
        )
        self.entities: set[int] = set()
        self.evidence: dict[int, Mention] = {}
        self.edges: dict[int, Relation] = {}
        self.degrees: dict[int, int] = defaultdict(int)
        self.truncated = False

    def seed(self, passages: Sequence[tuple[int, int]], query: str | None = None) -> dict[int, float]:
        limit = self.options.seed_limit
        self.truncated |= len(passages) > limit
        contributions = dict(passages[:limit])
        scores: dict[int, float] = defaultdict(float)
        by_passage = (
            self.mentions.filter(passage_id__in=contributions)
            .first_per_group(
                "passage_id",
                order_by=("name_key", "entity__kind", "pk"),
                limit=self.options.degree_cap + 1,
            )
            .order_by("passage_id", "name_key", "entity__kind", "pk")
        )
        counts: dict[int, int] = defaultdict(int)
        evidence = []
        for row in _mention_rows(by_passage):
            if counts[row.passage] == self.options.degree_cap:
                self.truncated = True
                continue
            counts[row.passage] += 1
            evidence.append(row)
            scores[row.entity] += 1 / contributions[row.passage]
        # Query-name discovery belongs to explicit graph ranking evaluation.
        # Projection seeds only the accepted passages supplied by the caller.
        if query:
            names = (
                self.mentions.annotate(
                    query_search=SearchVector(Value(query), config=SEARCH_CONFIG),
                    name_search=SearchVector("name", config=SEARCH_CONFIG),
                )
                .filter(
                    Q(query_search=SearchQuery(F("name"), search_type="phrase", config=SEARCH_CONFIG))
                    | Q(name_search=SearchQuery(query, search_type="phrase", config=SEARCH_CONFIG))
                )
                .first_per_group("entity_id", order_by=("name_key", "entity__kind", "pk"), limit=1)
                .order_by("name_key", "entity__kind", "pk")[: limit + 1]
            )
            for row in _mention_rows(names):
                evidence.append(row)
                scores[row.entity] += 1
        ordered = sorted(scores, key=lambda pk: (-scores[pk], pk))
        self.truncated |= len(ordered) > limit
        selected = ordered[:limit]
        self.entities.update(selected)
        self.evidence.update((row.pk, row) for row in evidence if row.entity in self.entities)
        return {pk: scores[pk] for pk in selected}

    def aliases(self, frontier: set[int]) -> set[int]:
        """Load visible spellings and exact same-kind candidates within a bounded frontier."""

        rows = (
            self.mentions.filter(entity_id__in=frontier)
            .first_per_group("entity_id", order_by=("name_key", "name", "pk"), limit=self.options.degree_cap + 1)
            .order_by("entity_id", "name_key", "name", "pk")
        )
        names: dict[str, set[str]] = defaultdict(set)
        counts: dict[int, int] = defaultdict(int)
        for row in _mention_rows(rows):
            if counts[row.entity] >= self.options.degree_cap:
                self.truncated = True
                continue
            counts[row.entity] += 1
            self.evidence[row.pk] = row
            names[row.kind].add(row.name_key)
        if not names:
            return set()
        matches = Q()
        for kind, keys in sorted(names.items()):
            matches |= Q(entity__kind=kind, name_key__in=sorted(keys))
        aliases = (
            self.mentions.filter(matches)
            .exclude(entity_id__in=self.entities)
            .first_per_group("name_key", "entity__kind", order_by=("pk",), limit=self.options.degree_cap + 1)
            .order_by("name_key", "entity__kind", "pk")[: self.options.node_limit + 1]
        )
        discovered: set[int] = set()
        alias_counts: dict[tuple[str, str], int] = defaultdict(int)
        for index, row in enumerate(_mention_rows(aliases)):
            alias = row.kind, row.name_key
            if (
                index == self.options.node_limit
                or alias_counts[alias] >= self.options.degree_cap
                or (row.entity not in self.entities and len(self.entities) >= self.options.node_limit)
            ):
                self.truncated = True
                continue
            alias_counts[alias] += 1
            self.entities.add(row.entity)
            discovered.add(row.entity)
            self.evidence[row.pk] = row
        return discovered

    def hop(self, frontier: set[int]) -> set[int]:
        discovered: set[int] = set()
        # Each directed endpoint gets its own degree window. Incoming edges
        # remain eligible even when a row also touches an outbound seed.
        candidates = {}
        for endpoint in ("subject_id", "object_id"):
            rows = (
                self.relations.filter(**{f"{endpoint}__in": frontier})
                .exclude(pk__in=self.edges)
                .first_per_group(endpoint, order_by=("-weight", "pk"), limit=self.options.degree_cap + 1)
                .order_by("-weight", "pk")
            )
            candidates.update((row.pk, row) for row in _relation_rows(rows))
        for row in sorted(candidates.values(), key=lambda edge: (-edge.weight, edge.pk)):
            endpoints = {row.subject, row.object}
            added = endpoints - self.entities
            if len(self.entities) + len(added) > self.options.node_limit or any(
                self.degrees[pk] >= self.options.degree_cap for pk in endpoints
            ):
                self.truncated = True
                continue
            for pk in endpoints:
                self.degrees[pk] += 1
            self.entities.update(added)
            self.edges[row.pk] = row
            discovered.update(added)
        return discovered


@dataclass(frozen=True)
class EvidenceGraph:
    options: GraphOptions
    traversal: GraphTraversal
    mentions: tuple[Mention, ...]
    relations: tuple[Relation, ...]
    passages: dict[int, Any]
    seeds: dict[int, float]
    truncated: bool

    @classmethod
    def expand(
        cls,
        passages: Any,
        seeds: Sequence[tuple[int, int]],
        query: str | None = None,
        *,
        options: GraphOptions,
    ) -> EvidenceGraph:
        """Project passage evidence; a query additionally enables evaluation seeds."""

        state = GraphTraversal(passages, options)
        personalization = state.seed(seeds, query)
        frontier = set(personalization)
        for _ in range(options.hops):
            if not frontier:
                break
            frontier = state.hop(frontier | state.aliases(frontier))
        frontier |= state.aliases(frontier)
        if (
            frontier
            and state.relations.filter(
                Q(subject_id__in=frontier) | Q(object_id__in=frontier),
            )
            .exclude(pk__in=state.edges)
            .exists()
        ):
            state.truncated = True
        graph = cls(
            options,
            state,
            tuple(state.evidence.values()),
            tuple(state.edges.values()),
            {},
            personalization,
            state.truncated,
        )
        return graph.current()

    def current(self) -> EvidenceGraph:
        """Refresh retained row identities before consuming their source evidence."""

        mentions = tuple(
            _mention_rows(
                self.traversal.mentions.filter(
                    pk__in=[row.pk for row in self.mentions],
                ).order_by("pk")
            )
        )
        relations = tuple(
            _relation_rows(
                self.traversal.relations.filter(
                    pk__in=[row.pk for row in self.relations],
                ).order_by("pk")
            )
        )
        ids = {row.passage for row in mentions} | {row.passage for row in relations}
        passages = self.traversal.passages.select_related("source_content_type").in_bulk(ids)
        return replace(self, mentions=mentions, relations=relations, passages=passages)

    @property
    def source_keys(self) -> set[SourceKey]:
        return {row.source_key for row in self.passages.values()}

    def matching_sources(self, snapshots: dict[SourceKey, SourceSnapshot]) -> dict[SourceKey, SourceSnapshot]:
        return {
            row.source_key: snapshots[row.source_key]
            for row in self.passages.values()
            if row.source_key in snapshots and row.matches_source(snapshots[row.source_key])
        }

    @staticmethod
    def identities(mentions: Sequence[Mention]) -> dict[int, tuple[str, str, str]]:
        """Join only entities whose live mention spellings share an exact normalized name."""

        groups = UnionFind()
        by_name: dict[tuple[str, str], int] = {}
        for row in mentions:
            alias = row.kind, row.name_key
            groups.union(row.entity, by_name.setdefault(alias, row.entity))
        group_names: dict[int, tuple[str, str, str]] = {}
        for row in mentions:
            group = groups[row.entity]
            value = row.kind, row.name_key, row.name
            group_names[group] = min(value, group_names.get(group, value))
        return {entity: group_names[groups[entity]] for entity in groups}

    def rank(self, *, first: int) -> list[tuple[Any, float]]:
        """Personalized PageRank over the same visible relationships used for projection."""

        mentions = [row for row in self.mentions if row.passage in self.passages]
        identities = self.identities(mentions)
        if not identities:
            return []
        graph = nx.MultiGraph()
        graph.add_nodes_from(sorted(set(identities.values())))
        seeds: dict[tuple[str, str, str], float] = defaultdict(float)
        for pk, score in self.seeds.items():
            if pk in identities:
                seeds[identities[pk]] += score
        if not seeds:
            return []
        for row in self.relations:
            subject, obj = identities.get(row.subject), identities.get(row.object)
            if row.passage in self.passages and subject and obj and subject != obj:
                graph.add_edge(subject, obj, key=row.pk, weight=row.weight)
        ranks = nx.pagerank(graph, personalization=seeds, alpha=0.85, max_iter=200, tol=1e-8)
        scores: dict[int, float] = defaultdict(float)
        for passage, identity in sorted({(row.passage, identities[row.entity]) for row in mentions}):
            scores[passage] += ranks[identity]
        for row in self.relations:
            subject, obj = identities.get(row.subject), identities.get(row.object)
            if row.passage in self.passages and subject and obj and subject != obj:
                scores[row.passage] += row.weight * (ranks[subject] + ranks[obj]) / 2
        rows = [self.passages[pk] for pk in scores]
        rows.sort(
            key=lambda row: (
                -scores[row.pk],
                row.source_title,
                row.source_key.model,
                row.source_id,
                row.ordinal,
                row.pk,
            )
        )
        best = {}
        for row in rows:
            best.setdefault(row.source_key, (row, scores[row.pk]))
        return list(best.values())[:first]

    def project(
        self,
        hits: dict[SourceKey, SourceSnapshot],
        snapshots: dict[SourceKey, SourceSnapshot],
        links: Sequence[tuple[SourceKey, SourceKey]],
    ) -> tuple[tuple[GraphNode, ...], tuple[GraphEdge, ...], bool]:
        """Project live graph labels and a bounded set of citation-supporting edges."""

        visible = {
            pk: snapshots[row.source_key]
            for pk, row in self.passages.items()
            if row.source_key in snapshots and row.matches_source(snapshots[row.source_key])
        }
        mentions = [row for row in self.mentions if row.passage in visible]
        identities = self.identities(mentions)
        nodes: dict[str, GraphNode] = {}
        supports: dict[tuple[str, str, str], dict[tuple[str, str], GraphCitation]] = defaultdict(dict)
        degrees: dict[str, int] = defaultdict(int)
        truncated = self.truncated

        def source_node(snapshot: SourceSnapshot) -> GraphNode:
            return GraphNode(_source_id(snapshot), snapshot.kind, snapshot.title, GraphCitation.from_snapshot(snapshot))

        def entity_node(entity: int) -> GraphNode:
            kind, key, name = identities[entity]
            return GraphNode(_id("entity", kind, key), kind, name)

        def add_node(node: GraphNode) -> bool:
            nonlocal truncated
            if node.id not in nodes and len(nodes) == self.options.node_limit:
                truncated = True
                return False
            nodes[node.id] = node
            return True

        def add_edge(source: GraphNode, target: GraphNode, predicate: str, snapshot: SourceSnapshot) -> None:
            nonlocal truncated
            if source.id == target.id:
                return
            key = source.id, target.id, predicate
            if key not in supports:
                if any(degrees[pk] >= self.options.degree_cap for pk in (source.id, target.id)):
                    truncated = True
                    return
                if len(nodes) + sum(pk not in nodes for pk in (source.id, target.id)) > self.options.node_limit:
                    truncated = True
                    return
                add_node(source)
                add_node(target)
                degrees[source.id] += 1
                degrees[target.id] += 1
            citation = GraphCitation.from_snapshot(snapshot)
            existing = supports[key]
            identity = citation.model, citation.id
            if identity not in existing and len(existing) >= self.options.degree_cap:
                truncated = True
            else:
                existing[identity] = citation

        for snapshot in hits.values():
            add_node(source_node(snapshot))
        for row in sorted(mentions, key=lambda row: (visible[row.passage].key not in hits, row.pk)):
            snapshot = visible[row.passage]
            add_edge(source_node(snapshot), entity_node(row.entity), "mentions", snapshot)
        for row in self.relations:
            if row.passage in visible and row.subject in identities and row.object in identities:
                add_edge(entity_node(row.subject), entity_node(row.object), row.predicate, visible[row.passage])
        for source, target in links:
            add_edge(source_node(snapshots[source]), source_node(snapshots[target]), "links_to", snapshots[source])
        return (
            tuple(nodes.values()),
            tuple(GraphEdge(_id("edge", *key), *key, tuple(citations.values())) for key, citations in supports.items()),
            truncated,
        )
