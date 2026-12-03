"""Workflow planning and bindings without a Django settings or app registry."""

import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from angee.workflows.bindings import ABSENT, SourceBinding
from angee.workflows.graph import WorkflowGraph
from angee.workflows.values import ERROR_OUTCOME, MAP_WAIT_KIND, StepStatus


@dataclass
class Row:
    """A graph row's facts independent of how a runtime stores them."""

    node_key: str
    status: str = "succeeded"
    outcome: str = "done"
    map_index: int = 0
    map_items: Sequence[Any] = ()
    waiting_kind: str | None = None
    payload: Any = None

    @property
    def output(self) -> Any:
        return self.payload


class DeferredOutputRow(Row):
    """Fail the check if readiness attempts to load a deferred value."""

    @property
    def output(self) -> Any:
        raise AssertionError("readiness read a deferred output")


def graph(nodes, results=None):
    """Use unknown step keys to exercise policy independently of registration."""
    return WorkflowGraph.model_validate({
        "nodes": {key: {"step": "external", **node} for key, node in nodes.items()},
        "results": results or [],
    })


ROUTED_OUTCOMES = ("done", "alternate", ERROR_OUTCOME)


@st.composite
def routed_graphs(draw):
    """A single-entry graph authored in a drawn order, its routes by target and each node's outcome."""
    keys = [f"n{index}" for index in range(draw(st.integers(2, 7)))]
    incoming = {key: {} for key in keys}
    routes = {key: {} for key in keys}
    for index, target in enumerate(keys[1:], start=1):
        edges = st.tuples(st.sampled_from(keys[:index]), st.sampled_from(ROUTED_OUTCOMES))
        for source, outcome in draw(st.lists(edges, min_size=1, max_size=3, unique=True)):
            incoming[target].setdefault(source, set()).add(outcome)
            routes[source].setdefault(outcome, []).append(target)
    nodes = {
        key: {
            "join": draw(st.sampled_from(("any", "all"))),
            "next": {outcome: draw(st.permutations(routes[key][outcome]))
                     for outcome in draw(st.permutations(sorted(routes[key])))},
        }
        for key in draw(st.permutations(keys))
    }
    return graph(nodes), incoming, {key: draw(st.sampled_from(ROUTED_OUTCOMES)) for key in keys}


@settings(deadline=None)
@given(case=routed_graphs(), data=st.data())
def test_planner_settles_every_node_once_in_any_authored_or_settlement_order(case, data):
    """Each node is planned once, after every source settled, as a one-pass reading of its routes says.

    A node runs when any (or, joined ``all``, every) source took a route to it;
    otherwise it is skipped, and the skip reaches its successors. A failure routes
    only through ``error``. The result is independent of the authored order of
    nodes, ports and fan-out, and of the order ready nodes settle in. Planning ends
    only when nothing is ready, so a run never ends with a node unplanned.
    """
    definition, incoming, outcomes = case
    rows = {}
    while True:
        for item in definition.ready_nodes(rows.values()):
            assert item.node_key not in rows
            assert all(rows[source].status in StepStatus.terminal_values() for source in incoming[item.node_key])
            rows[item.node_key] = Row(item.node_key, item.status, "")
        ready = sorted(key for key, value in rows.items() if value.status == StepStatus.READY)
        if not ready:
            break
        key = data.draw(st.sampled_from(ready))
        rows[key] = Row(key, "failed" if outcomes[key] == ERROR_OUTCOME else "succeeded", outcomes[key])
    expected = {}
    for key, sources in incoming.items():
        live = [expected[source] != "skipped" and outcomes[source] in routed for source, routed in sources.items()]
        join = all if definition.nodes[key].join == "all" else any
        ran = not live or join(live)
        expected[key] = ("failed" if outcomes[key] == ERROR_OUTCOME else "succeeded") if ran else "skipped"
    assert {key: value.status for key, value in rows.items()} == expected


def test_graph_evaluates_with_all_django_imports_rejected():
    script = """
import importlib.abc
import sys
from types import SimpleNamespace

class DjangoBoundary(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "django" or fullname.startswith("django."):
            raise AssertionError(f"graph imported {fullname}")

assert "django" not in sys.modules
sys.meta_path.insert(0, DjangoBoundary())
from angee.workflows.graph import WorkflowGraph

graph = WorkflowGraph.model_validate({
    "nodes": {
        "begin": {"step": "unregistered", "next": {"done": "finish"}},
        "finish": {"step": "unregistered", "input": {"from": "begin"}},
    },
    "results": [{"from": "finish", "as": "reported"}],
})
assert graph.entry == "begin"
assert [item.node_key for item in graph.ready_nodes([])] == ["begin"]
begin = SimpleNamespace(node_key="begin", status="succeeded", outcome="done", output={"n": 1})
assert [item.node_key for item in graph.ready_nodes([begin])] == ["finish"]
assert graph.input_for("finish", {}, [begin]) == {"n": 1}
finish = SimpleNamespace(node_key="finish", status="succeeded", outcome="done", output={"n": 2})
assert graph.result_for([begin, finish], {}) == ("reported", {"n": 2})
assert "django" not in sys.modules
"""
    environment = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}
    result = subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_planner_bounds_open_items_and_reuses_map_rank_without_reading_outputs():
    """Settled items free slots, while a waiting item occupies its admitted slot."""
    workflow = graph({
        "prepare": {"next": {"done": "each"}},
        "each": {"body": {"step": "external", "input": {"from": "item"}}},
    })
    items = [{"n": index} for index in range(4)]
    parent = DeferredOutputRow("each", status="waiting", map_items=items, waiting_kind=MAP_WAIT_KIND)
    rows = [DeferredOutputRow("prepare"), parent]
    planned = workflow.ready_nodes(rows, map_concurrency=2)
    assert [(item.node_key, item.map_index, item.rank) for item in planned] == [
        ("each.body", 0, 1), ("each.body", 1, 1),
    ]
    rows.extend([DeferredOutputRow("each.body", status="waiting"), DeferredOutputRow("each.body", map_index=1)])
    planned = workflow.ready_nodes(rows, map_concurrency=2)
    assert [(item.node_key, item.map_index) for item in planned] == [("each.body", 2)]
    rows.extend([DeferredOutputRow("each.body", map_index=2), DeferredOutputRow("each.body", map_index=3)])
    rows[2].status = "succeeded"
    planned = workflow.ready_nodes(rows, map_concurrency=2)
    assert [(item.node_key, item.existing, item.rank) for item in planned] == [("each", True, 1)]
    assert workflow.input_for("each.body", {}, [parent], map_index=1) == {"n": 1}


def test_input_fallback_chooses_a_successful_source_before_resolving_its_path():
    workflow = graph({
        "start": {"next": {"done": ["first", "second"]}},
        "first": {"next": {"done": "finish"}},
        "second": {"next": {"done": "finish"}},
        "finish": {"input": {"value": {"from": ["first", "second"], "path": ["value"]}}},
    })
    second = Row("second", payload={"value": 2})
    assert workflow.input_for("finish", {}, [Row("first", payload={}), second]) == {}
    assert workflow.input_for("finish", {}, [Row("first", payload={"value": None}), second]) == {"value": None}
    assert workflow.input_for("finish", {}, [Row("first", status="failed", outcome=ERROR_OUTCOME), second]) == {
        "value": 2,
    }


def test_projection_reads_only_field_names_for_a_resolved_object():
    binding = SourceBinding.model_validate({"from": "input", "path": ["selected"], "project": True})
    calls = []

    def fields():
        calls.append("projection")
        return {"value"}

    assert binding.resolve({}, {}, projected_fields=fields) is ABSENT
    assert binding.resolve({"selected": None}, {}, projected_fields=fields) is None
    assert calls == []
    assert binding.resolve({"selected": {"value": 1, "extra": 2}}, {}, projected_fields=fields) == {"value": 1}
    assert calls == ["projection"]


def test_result_order_retries_and_reprocess_share_settlement_policy():
    workflow = graph({
        "start": {"next": {"done": ["each", "recover"]}},
        "each": {"body": {"step": "external"}, "next": {"failed": "join"}},
        "recover": {"next": {"error": "join"}},
        "join": {},
    }, [
        {"from": "recover"},
        {"from": "each", "when": ["failed"], "as": "partial"},
        {"from": "join"},
    ])
    start = Row("start")
    parent = Row("each", outcome="failed", payload=[{"error": "item failed"}])
    item = Row("each.body", status="failed", outcome=ERROR_OUTCOME)
    recovered = Row("recover", status="failed", outcome=ERROR_OUTCOME)
    join = Row("join")
    rows = [start, parent, item, recovered, join]
    assert workflow.result_for(rows, {}) == ("partial", parent.output)
    assert not workflow.retry_allowed("each.body")
    assert not workflow.retry_allowed("recover")
    assert not workflow.unrouted_failure(rows)
    assert workflow.reprocess_plan(rows, "join") == ([start, parent, item, recovered], [])
    parent.status = "waiting"
    assert workflow.reprocess_plan(rows, "recover") == ([start], [parent, item])
    with pytest.raises(ValueError, match="declared node"):
        workflow.reprocess_plan(rows, "each.body")
