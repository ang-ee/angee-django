"""Transport-independent retrieval results and public evidence citations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from angee.knowledge_graph_pgvector.sources import SourceSnapshot


@dataclass(frozen=True)
class GraphCitation:
    """The registered resource model and public record ID."""

    model: str
    id: str
    title: str

    @classmethod
    def from_snapshot(cls, snapshot: SourceSnapshot) -> GraphCitation:
        return cls(snapshot.citation_model, snapshot.citation_id, snapshot.title)


@dataclass(frozen=True)
class GraphHit:
    id: str
    rank: int
    kind: str
    citation: GraphCitation
    text: str
    field: str
    heading_path: tuple[str, ...]
    start: int
    end: int


@dataclass(frozen=True)
class GraphNode:
    id: str
    kind: str
    label: str
    citation: GraphCitation | None = None


@dataclass(frozen=True)
class GraphEdge:
    id: str
    source: str
    target: str
    predicate: str
    citations: tuple[GraphCitation, ...]


@dataclass(frozen=True)
class GraphSearchFailure:
    backend: str
    arm: str
    message: str


@dataclass(frozen=True)
class GraphSearchResult:
    hits: tuple[GraphHit, ...] = ()
    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[GraphEdge, ...] = ()
    truncated: bool = False
    failures: tuple[GraphSearchFailure, ...] = ()
