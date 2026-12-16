"""Transport-independent retrieval results and public evidence citations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from angee.base.models.identity import RecordRef

if TYPE_CHECKING:
    from angee.knowledge_graph_pgvector.sources import SourceSnapshot


@dataclass(frozen=True)
class SourceCitation:
    """The registered resource model and public record ID."""

    model: str
    id: str
    title: str

    @classmethod
    def from_snapshot(cls, snapshot: SourceSnapshot) -> SourceCitation:
        return cls(snapshot.citation_model, snapshot.citation_id, RecordRef.format_label(
            snapshot.citation_model, snapshot.citation_id, readable_label=snapshot.title,
        ))


@dataclass(frozen=True)
class SourceHit:
    id: str
    rank: int
    kind: str
    citation: SourceCitation
    text: str
    field: str
    heading_path: tuple[str, ...]
    start: int
    end: int


@dataclass(frozen=True)
class SourceSearchFailure:
    backend: str
    arm: str
    message: str


@dataclass(frozen=True)
class SourceSearchResult:
    hits: tuple[SourceHit, ...] = ()
    truncated: bool = False
    failures: tuple[SourceSearchFailure, ...] = ()
