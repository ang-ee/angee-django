"""Deterministic workflow declarations, planning, and data binding."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from graphlib import TopologicalSorter
from typing import Any, ClassVar, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from angee.workflows.bindings import ABSENT, InputBinding, resolve_bindings
from angee.workflows.values import (
    ERROR_OUTCOME,
    ITEM_SOURCE,
    MAP_FAILED_OUTCOME,
    MAP_WAIT_KIND,
    NodeKey,
    Outcome,
    StepStatus,
)

MAP_BODY_SUFFIX = ".body"


def map_body_key(key: str) -> str:
    """Name the execution row for a map node's declared body."""
    return key + MAP_BODY_SUFFIX


def declared_node_key(key: str) -> str:
    """Name the declared node a step row executes: a map item's map, else the row's own key."""
    return key.partition(".")[0]


class BodyDeclaration(BaseModel):
    """A nested step's input and configuration, without graph edges."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    step: str
    label: str = ""
    outcome_labels: dict[str, str] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    input: InputBinding | None = None


class NodeDeclaration(BodyDeclaration):
    """One step and its data and control declarations."""

    body: BodyDeclaration | None = None
    join: Literal["any", "all"] = "any"
    next: dict[Outcome, str | list[str]] = Field(default_factory=dict)

    def targets(self, outcome: str) -> list[str]:
        """Return targets of one outcome, preserving authored fan-out order."""
        targets = self.next.get(outcome, [])
        return targets if isinstance(targets, list) else [targets]


ReadsAs = Literal["success", "neutral", "attention"]


class ResultBinding(BaseModel):
    """A producer eligible to supply the terminal run result."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)
    source: str = Field(alias="from")
    when: list[Outcome] | None = None
    outcome: Outcome | None = Field(default=None, alias="as")
    output: InputBinding | None = None
    reads_as: ReadsAs = Field(default="success", exclude_if=lambda value: value == "success")

    def eligible(self, outcome: str) -> bool:
        """Require an explicit selection to report a producer's failure."""
        return outcome != ERROR_OUTCOME if self.when is None else outcome in self.when


class StepRow(Protocol):
    """The minimal persisted facts consulted by graph planning."""

    @property
    def node_key(self) -> str: ...

    @property
    def map_index(self) -> int: ...

    @property
    def status(self) -> str: ...

    @property
    def outcome(self) -> str: ...

    @property
    def map_items(self) -> Sequence[Any]: ...

    @property
    def output(self) -> Any: ...

    @property
    def waiting_kind(self) -> str | None: ...


@dataclass(frozen=True)
class PlannedNode:
    """A node whose row should be inserted by the run owner."""

    node_key: str
    status: Literal["ready", "skipped"]
    rank: int
    map_index: int = 0
    existing: bool = False


class WorkflowGraph[N: NodeDeclaration = NodeDeclaration](BaseModel):
    """A workflow declaration and deterministic policy over snapshots of its rows."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    nodes: dict[NodeKey, N] = Field(default_factory=dict)
    results: list[ResultBinding] = Field(default_factory=list)
    _graph_error: ClassVar[type[Exception]] = ValueError

    def node(self, key: str) -> BodyDeclaration:
        """Return the declaration for one stable node key."""
        parent, separator, _ = key.partition(".")
        node = self.nodes[parent]
        if not separator:
            return node
        if key != map_body_key(parent) or node.body is None:
            raise KeyError(key)
        return node.body

    @cached_property
    def predecessors(self) -> dict[str, dict[str, set[str]]]:
        """Map each target to source nodes and the outcomes that connect them."""
        incoming: dict[str, dict[str, set[str]]] = {key: {} for key in self.nodes}
        for source, node in self.nodes.items():
            for outcome in node.next:
                for target in node.targets(outcome):
                    if target in incoming:
                        incoming[target].setdefault(source, set()).add(outcome)
        return incoming

    @cached_property
    def graph(self) -> dict[str, set[str]]:
        """Return the dependency graph shared by validation and execution."""
        return {key: set(self.predecessors[key]) for key in sorted(self.nodes)}

    @cached_property
    def successors(self) -> dict[str, set[str]]:
        """Return the reverse adjacency: each node and the targets its outcomes route to."""
        following: dict[str, set[str]] = {key: set() for key in self.graph}
        for target, sources in self.graph.items():
            for source in sources:
                following[source].add(target)
        return following

    @cached_property
    def ranks(self) -> dict[str, int]:
        """Stable execution ranks, with dependency order owned by graphlib."""
        graph = {key: sorted(sources) for key, sources in self.graph.items()}
        return {key: rank for rank, key in enumerate(TopologicalSorter(graph).static_order())}

    @cached_property
    def entries(self) -> list[str]:
        """Return nodes with no predecessor, including incomplete drafts."""
        return [key for key, sources in self.graph.items() if not sources]

    @property
    def entry(self) -> str:
        """Derive the unique entry; incomplete drafts have no usable entry."""
        if len(self.entries) != 1:
            raise self._graph_error("A workflow requires exactly one entry node.")
        return self.entries[0]

    @staticmethod
    def _walk(graph: Mapping[str, set[str]], starts: Iterable[str]) -> set[str]:
        pending = list(starts)
        reached: set[str] = set()
        while pending:
            key = pending.pop()
            if key not in reached:
                reached.add(key)
                pending.extend(graph[key])
        return reached

    def ancestors(self, key: str) -> set[str]:
        """Return control ancestors through the shared cycle-tolerant graph walk."""
        return self._walk(self.graph, self.graph[key])

    def descendants(self, key: str) -> set[str]:
        """Return ``key`` and every node its routes reach, through the shared graph walk."""
        return self._walk(self.successors, [key])

    def reprocess_plan[R: StepRow](self, rows: Iterable[R], from_node: str) -> tuple[list[R], list[R]]:
        """Split a retained run's rows for a reprocess from ``from_node``: what it reuses, and what else reruns.

        The node and every node it reaches run again. Outside that reach a declared
        node's row is reused when it settled with a routed result (succeeded,
        skipped, or failed through a declared error route), and a map item only with
        its reused map. Every other row outside the reach (unsettled, an unrouted
        failure, an item of a map planned afresh) is returned second: it runs again
        too, in the new run.
        """
        if from_node not in self.nodes:
            raise self._graph_error("A reprocess starts at a declared node.")
        rows = list(rows)
        rerun = self.descendants(from_node)
        settled = {StepStatus.SUCCEEDED, StepStatus.SKIPPED, StepStatus.FAILED}
        reused_nodes = {
            row.node_key for row in rows
            if row.node_key in self.nodes and row.node_key not in rerun
            and row.status in settled and not self.unrouted_failure([row])
        }
        reused: list[R] = []
        again: list[R] = []
        for row in rows:
            node = declared_node_key(row.node_key)
            if node not in rerun:
                (reused if node in reused_nodes else again).append(row)
        return reused, again

    def unrouted_failure(self, rows: Iterable[StepRow]) -> bool:
        """Whether a failed node has no declared route for its built-in failure."""
        return any(
            row.status == StepStatus.FAILED and self.retry_allowed(row.node_key)
            for row in rows
        )

    def retry_allowed(self, key: str) -> bool:
        """In-place recovery must not replay a failure already routed through error."""
        return self.failure_port(key) not in self.nodes[declared_node_key(key)].next

    @staticmethod
    def failure_port(key: str) -> str:
        """A map body reports failure through its parent's failed port."""
        return MAP_FAILED_OUTCOME if "." in key else ERROR_OUTCOME

    def ready_nodes(self, rows: Iterable[StepRow], *, map_concurrency: int = 10) -> list[PlannedNode]:
        """Plan missing rows once all sources settle, propagating skips in one pass.

        Incoming edges are grouped by source: two alternative outcomes leading
        to the same target count as one predecessor for an ``all`` join.
        Failed ``error`` edges are live, matching the failure-routing contract.
        """
        if type(map_concurrency) is not int or map_concurrency < 1:
            raise ValueError("Map concurrency must be a positive integer.")
        rows = list(rows)
        existing = {row.node_key: row for row in rows if row.node_key in self.nodes}
        incoming = self.predecessors
        terminal = StepStatus.terminal_values()
        planned: list[PlannedNode] = []
        skipped: set[str] = set()
        for key, rank in self.ranks.items():
            if key in existing:
                parent = existing[key]
                if (self.nodes[key].body is not None and parent.status == StepStatus.WAITING
                        and parent.waiting_kind == MAP_WAIT_KIND):
                    bodies = {row.map_index: row for row in rows if row.node_key == map_body_key(key)}
                    total = len(parent.map_items)
                    open_count = sum(row.status not in terminal for row in bodies.values())
                    if len(bodies) == total and not open_count:
                        planned.append(PlannedNode(key, "ready", rank, existing=True))
                    else:
                        slots = max(0, map_concurrency - open_count)
                        for index in range(total):
                            if not slots:
                                break
                            if index not in bodies:
                                planned.append(PlannedNode(map_body_key(key), "ready", rank, map_index=index))
                                slots -= 1
                continue
            sources = incoming[key]
            if not sources:
                planned.append(PlannedNode(key, "ready", rank))
                continue
            if any(
                source not in skipped
                and (source not in existing or existing[source].status not in terminal)
                for source in sources
            ):
                continue
            live = [
                source not in skipped and self.edge_live(existing[source], outcomes)
                for source, outcomes in sources.items()
            ]
            active = all(live) if self.nodes[key].join == "all" else any(live)
            status: Literal["ready", "skipped"] = "ready" if active else "skipped"
            planned.append(PlannedNode(key, status, rank))
            if not active:
                skipped.add(key)
        return planned

    @staticmethod
    def edge_live(row: StepRow, outcomes: set[str]) -> bool:
        """Whether a retained settlement took one of the routed outcomes."""
        return StepStatus(row.status).has_outcome and row.outcome in outcomes

    def input_for(self, key: str, run_input: Any, rows: Iterable[StepRow], *, map_index: int = 0) -> Any:
        """Bind raw node input; the attempt persists it before typed validation."""
        rows = list(rows)
        node = self.node(key)
        outputs = self._outputs(rows)
        parent, separator, _ = key.partition(".")
        if separator:
            map_row = next(row for row in rows if row.node_key == parent)
            outputs[ITEM_SOURCE] = map_row.map_items[map_index]
        if node.input is not None:
            value = resolve_bindings(
                node.input,
                run_input,
                outputs,
                projected_fields=lambda: self._projected_input_fields(key),
            )
        elif separator:
            value = outputs[ITEM_SOURCE]
        elif key == self.entry:
            value = self._entry_input(run_input, key)
        else:
            source = next(iter(self.predecessors[key]))
            source_row = next(row for row in rows if row.node_key == source)
            value = source_row.output
        if value is ABSENT:
            raise self._graph_error("The bound input source is absent.")
        if value is None:
            raise self._graph_error("A whole step input cannot be null.")
        return value

    def _projected_input_fields(self, key: str) -> Collection[str] | None:
        """Return the names requested by a whole-input projection, if supplied."""
        return None

    def _entry_input(self, value: Any, key: str) -> Any:
        """Give the unbound entry its admitted input."""
        return value

    def result_for(self, rows: Iterable[StepRow], run_input: Any) -> tuple[str, Any] | None:
        """Select the first eligible result in authored document order."""
        existing = {row.node_key: row for row in rows}
        outputs = self._outputs(existing.values())
        for result in self.results:
            producer = existing.get(result.source)
            if producer is None or not StepStatus(producer.status).has_outcome:
                continue
            outcome = producer.outcome
            if not result.eligible(outcome):
                continue
            output = producer.output
            if result.output is not None:
                output = resolve_bindings(result.output, run_input, outputs)
                if output is ABSENT:
                    raise self._graph_error("The bound result source is absent.")
            return result.outcome or outcome, output
        return None

    @staticmethod
    def _outputs(rows: Iterable[StepRow]) -> dict[str, Any]:
        return {row.node_key: row.output for row in rows if row.status == StepStatus.SUCCEEDED}
