"""Provider output must address each graph edge without relying on array order."""

import pytest
from pydantic import ValidationError

from angee.knowledge_graph_pgvector.extraction import PassageGraph, entity_key

ALPHA = {"name": "Alpha", "kind": "concept", "description": "Alpha describes Beta."}
BETA = {"name": "Beta", "kind": "concept", "description": "Described by Alpha."}
EDGE = {
    "subject": "Alpha",
    "predicate": "describes",
    "object": "Beta",
    "description": "Alpha describes Beta.",
    "strength": 0.8,
}


def test_named_edge_is_independent_of_entity_order():
    graph = PassageGraph.model_validate({"entities": [BETA, ALPHA], "edges": [EDGE]})
    ((edge, subject, target),) = graph.named_edges()
    assert (graph.entities[subject].name, edge.predicate, graph.entities[target].name) == ("Alpha", "describes", "Beta")


@pytest.mark.parametrize("entities", [[BETA], [ALPHA, BETA, {**ALPHA, "name": "Ａlpha", "kind": "person"}]])
def test_named_edge_rejects_missing_or_ambiguous_endpoints(entities):
    with pytest.raises(ValidationError, match="uniquely named entities"):
        PassageGraph.model_validate({"entities": entities, "edges": [EDGE]})


def test_passage_graph_rejects_duplicate_entities_and_invalid_weights():
    assert entity_key("  ＡLPHA\tBeta  ") == "alpha beta"
    with pytest.raises(ValidationError, match="distinct normalized"):
        PassageGraph.model_validate({"entities": [ALPHA, ALPHA], "edges": []})
    with pytest.raises(ValidationError):
        PassageGraph.model_validate({"entities": [ALPHA, BETA], "edges": [{**EDGE, "strength": float("nan")}]})
