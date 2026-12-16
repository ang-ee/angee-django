"""The Hasura list path delivers native reader batches to the selected page."""

from functools import partial

import pytest
from rebac import to_subject_ref

from angee.base.querysets import ReaderBatch
from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.testing.documents import measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.workflows import schema as workflow_schema
from angee.workflows.testing.drivers import load_workflow, run_until, start_run


@pytest.mark.usefixtures("workflow_step_classes")
def test_hasura_list_delivers_reader_batch_once_per_page(execution, monkeypatch, record_property):
    actor, _ = execution
    workflow = load_workflow({"nodes": {"entry": {"step": "echo"}}}, actor=actor)
    batches = []
    related = ReaderBatch.related

    def observe(self, instances, queryset):
        batches.append((self.batch, len(instances), self.reader(queryset)))
        return related(self, instances, queryset)

    monkeypatch.setattr(ReaderBatch, "related", observe)
    schema = addon_schema(workflow_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="workflowrun", selection="id can_cancel",
        make_rows=lambda size: [start_run(workflow, actor=actor) for _ in range(size)], actor=actor,
    )
    assert [(batch, size) for batch, size, _ in batches] == [("prepare_cancel", n) for n in (2, 2, 12, 12)]
    assert all(to_subject_ref(reader) == to_subject_ref(actor) for _, _, reader in batches)
    assert all(row["can_cancel"] for row in reads[1].data["workflowrun"])
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.usefixtures("workflow_step_classes")
def test_step_map_items_are_flat(execution, record_property):
    actor, _ = execution
    workflow = load_workflow({"nodes": {
        "items": {"step": "map", "body": {"step": "echo"},
                  "input": {"items": {"from": "input", "path": ["items"]}}},
    }}, actor=actor)

    def make_rows(size):
        for _ in range(size):
            run_until(start_run(workflow, actor=actor, input={"items": [{"value": 1}]}))

    schema = addon_schema(workflow_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="steprun", selection="id map_steps { id }",
        make_rows=make_rows, actor=actor, arguments='where: {node_key: {_eq: "items"}}',
    )
    assert all(len(row["map_steps"]) == 1 for row in reads[1].data["steprun"])
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.usefixtures("workflow_step_classes")
@pytest.mark.parametrize("field", [
    "can_reprocess_from", "reprocess_reruns", "reprocess_requires_duplicate_acknowledgement",
])
def test_reprocess_detail_projections_declare_their_per_record_cost(execution, field, record_property):
    actor, _ = execution
    workflow = load_workflow({"nodes": {"entry": {"step": "echo"}}}, actor=actor)
    for _ in range(12):
        run_until(start_run(workflow, actor=actor))
    schema = addon_schema(workflow_schema.schemas, "console")
    document = f"query($limit: Int!) {{ steprun(limit: $limit) {{ id {field} }} }}"
    reads = []
    for size in (2, 12):
        measure_graphql_document(schema, document, {"limit": size}, actor=actor)
        reads.append(measure_graphql_document(schema, document, {"limit": size}, actor=actor))
    assert [len(read.data["steprun"]) for read in reads] == [2, 12]
    assert "Per-record" in schema._schema.get_type("StepRunType").fields[field].description
    record_property("queries_2_and_12", [read.statements for read in reads])
