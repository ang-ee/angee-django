"""Provider output must address each graph edge without relying on array order."""

import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from angee.agents.models import TEXT_INFERENCE_MODEL_USES
from angee.knowledge_graph_pgvector.extraction import (
    EXTRACTION_ROLE,
    PassageExtraction,
    PassageGraph,
    entity_key,
    request_graph_output,
)
from angee.knowledge_graph_pgvector.options import GraphOptions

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


def test_graph_output_admits_the_native_text_generation_uses():
    model = Mock()
    model.infer.return_value.output = {"entities": [], "edges": []}

    assert request_graph_output(model, "Extract claims.", {"passage": ""}, PassageGraph.model_json_schema()) == {
        "entities": [],
        "edges": [],
    }
    model.require_approved.assert_called_once_with(EXTRACTION_ROLE)
    model.require_capability.assert_called_once_with(TEXT_INFERENCE_MODEL_USES)
    assert model.infer.call_args.kwargs["settings"] == {"temperature": 0, "thinking": False}


@pytest.mark.parametrize("kinds", [["concept"], ["person"], ["custom"]])
def test_worked_format_respects_selected_kinds_and_retains_claim_modality(kinds):
    model = Mock()
    model.infer.return_value.output = {"entities": [], "edges": []}

    PassageGraph.extract(model, "Index ownership.", kinds=kinds, options=GraphOptions())

    messages = model.infer.call_args.args[0]
    instruction, payload = [part.content for part in messages[0].parts]
    evidence = json.loads(payload)
    assert evidence["passage"] == "Index ownership."
    assert "modality in the predicate itself" in instruction
    if "concept" not in kinds:
        assert "worked_example" not in evidence
        return
    example = PassageExtraction.model_validate(evidence["worked_example"]["graph"]).to_graph(PassageGraph)
    assert {entity.kind for entity in example.entities} <= set(kinds)
    assert [edge.predicate for edge in example.edges] == ["is proposed to use", "does not own"]


def test_inline_endpoints_form_the_canonical_graph_without_standalone_reference_rows():
    relationship = {**EDGE, "subject": ALPHA, "object": BETA}
    other = {**relationship, "subject": {**ALPHA, "name": "Ａlpha", "description": "Later description."}}
    result = PassageExtraction.model_validate({"entities": [], "edges": [relationship, other]})
    graph = result.to_graph(PassageGraph)
    assert [entity.name for entity in graph.entities] == ["Alpha", "Beta"]
    assert graph.entities[0].description == ALPHA["description"]
    assert [(left, right) for _, left, right in graph.named_edges()] == [(0, 1), (0, 1)]


@pytest.mark.parametrize("change", ["invalid kind", "self edge", "extra endpoint property"])
def test_inline_endpoint_invariants_fail_without_discarding_edges(change):
    model = Mock()
    entities = []
    relationship = {**EDGE, "subject": ALPHA, "object": BETA}
    if change == "invalid kind":
        relationship["object"] = {**BETA, "kind": "person"}
    elif change == "self edge":
        relationship["object"] = {**ALPHA, "name": "Ａlpha"}
    else:
        relationship["subject"] = {**ALPHA, "extra": "unbound"}
    model.infer.return_value.output = {"entities": entities, "edges": [relationship]}
    with pytest.raises(ValidationError):
        PassageGraph.extract(model, "Alpha describes Beta.", kinds=["concept", "place"], options=GraphOptions())


def test_typed_endpoints_disambiguate_same_name_by_kind_and_keep_evidence():
    model = Mock()
    other = {**ALPHA, "name": "Ａlpha", "kind": "place", "description": "A place with the same name."}
    relationship = {**EDGE, "subject": ALPHA, "object": other}
    model.infer.return_value.output = {"entities": [other], "edges": [relationship]}

    graph = PassageGraph.extract(
        model, "Alpha describes the place Alpha.", kinds=["concept", "place"], options=GraphOptions()
    )

    ((edge, subject, target),) = graph.named_edges()
    assert (subject, target) == (1, 0)
    assert (graph.entities[subject].kind, graph.entities[target].kind) == ("concept", "place")
    assert edge.model_dump() == relationship
