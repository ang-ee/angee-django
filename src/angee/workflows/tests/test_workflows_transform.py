"""Transform data: pick a list, map fields, keep the JSON type of a lone placeholder, skip and limit."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError

from angee.workflows.definition import DefinitionInvalid
from angee.workflows.formatting import render_format_text, render_format_value
from angee.workflows.states import RunStatus
from angee.workflows.testing.drivers import load_workflow, run_until, start_run

StepRun = apps.get_model("workflows", "StepRun")

pytestmark = pytest.mark.django_db(transaction=True)

FIELDS = {
    "type": "object",
    "properties": {
        "title": {"type": "string"}, "url": {"type": "string"},
        "source": {"type": "string"}, "published_at": {"type": "string"},
    },
    "required": ["title", "url", "source"],
}


def transform(actor: Any, run_input: dict[str, Any], **config: Any) -> Any:
    config = {"fields": FIELDS, "inputs": [name for name in run_input if name != "data"], **config}
    document = {
        "nodes": {"shape": {"step": "transform_data", "input": {
            name: {"from": "input", "path": [name]} for name in run_input
        }, "config": config}},
        "results": [{"from": "shape"}],
    }
    workflow = load_workflow(document, key="test-transform", actor=actor, subject_model="")
    run = run_until(start_run(workflow, actor=actor, input=run_input))
    return StepRun.system_queryset().get(run=run, node_key="shape"), run


def test_a_lone_placeholder_keeps_its_json_type() -> None:
    values = {"input": {"source": {"items_path": ["data", "children"], "n": 3}}}
    assert render_format_value("{input[source][items_path]}", values=values) == ["data", "children"]
    assert render_format_value("{input[source][n]}", values=values) == 3
    assert render_format_value("n={input[source][n]}", values=values) == "n=3"


@pytest.mark.parametrize("template", [
    "{input[n]:>2000000000}", "{input[n]!r}", "{input.__class__}", "{input[source].__class__.__mro__}",
])
def test_a_template_reads_items_only_with_no_spec_conversion_or_attribute(template: str) -> None:
    """A format spec could ask for gigabytes of padding and ``.`` would read Python attributes."""
    with pytest.raises(ValidationError, match="Invalid text"):
        render_format_text(template, values={"input": {"n": 3, "source": {}}}, label="text")


def test_an_escape_encodes_each_inserted_value_only() -> None:
    rendered = render_format_text("/a b/{input[x]}", values={"input": {"x": "c/d"}}, escape=lambda text: text.upper())
    assert rendered == "/a b/C/D"


def test_split_out_a_list_with_paths_and_a_constant(execution: Any) -> None:
    actor, _sent = execution
    data = {"hits": [{"title": " A ", "link": "u"}]}
    row, run = transform(
        actor, {"data": data}, list_path="hits", map={"title": "title", "url": "link", "source": "=Catalogue"},
    )
    assert run.status == RunStatus.SUCCEEDED
    assert row.output == {"items": [{"title": "A", "url": "u", "source": "Catalogue"}]}


def test_one_object_counts_as_one_item_and_paths_come_from_input(execution: Any) -> None:
    actor, _sent = execution
    data = {"channel": {"item": {"title": "T", "link": [{"@href": "https://a"}, {"@href": "https://b"}]}}}
    source = {"name": "Feed", "items_path": ["channel", "item"], "url_field": "link.@href", "published_field": None}
    row, _run = transform(
        actor, {"data": data, "source": source}, list_path="{input[source][items_path]}",
        map={"title": "title", "url": "{input[source][url_field]}", "source": "={input[source][name]}",
             "published_at": "{input[source][published_field]}"},
    )
    assert row.output == {"items": [{"title": "T", "url": "https://a", "source": "Feed"}]}


def test_with_no_list_path_one_object_response_maps_once(execution: Any) -> None:
    """An API that answers with one record (a weather reading) gives ``items`` with one element."""
    actor, _sent = execution
    data = {"name": "Dhaka", "main": {"temp": 29.5}}
    row, run = transform(
        actor, {"data": data}, map={"title": "name", "url": "=https://w.test", "source": "=Weather"}, limit=1,
    )
    assert run.status == RunStatus.SUCCEEDED
    assert row.output == {"items": [{"title": "Dhaka", "url": "https://w.test", "source": "Weather"}]}


def test_items_without_a_required_field_are_skipped_and_the_limit_holds(execution: Any) -> None:
    actor, _sent = execution
    hits = [{"title": f"t{n}", "url": "" if n < 2 else f"u{n}"} for n in range(10)]
    row, _run = transform(
        actor, {"data": hits}, map={"title": "title", "url": "url", "source": "=S"}, limit=5,
    )
    assert [item["url"] for item in row.output["items"]] == ["u2", "u3", "u4", "u5", "u6"]
    assert "2 items skipped" in str(row.attempts.system_context(reason="test").get().notes)


def test_no_list_at_the_path_fails(execution: Any) -> None:
    actor, _sent = execution
    row, run = transform(actor, {"data": {"hits": "x"}}, list_path="hits", map={"title": "title"})
    assert run.status == RunStatus.FAILED
    assert "no list at hits" in str(row.output)


TABLE_PAGE = """The APIs to read.

| name | url | format | items path |
| --- | --- | --- | --- |
| Example API | https://api.example.test/items | json | hits |
| Example XML | https://xml.example.test/items | xml | |

Keep it short.

| other | table |
| --- | --- |
| not | read |
"""


def read_table(actor: Any, text: str, columns: list[str]) -> Any:
    document = {
        "nodes": {
            "table": {"step": "read_table", "config": {"columns": columns},
                      "input": {"text": {"from": "input", "path": ["text"]}}, "next": {"done": "use"}},
            # A later binding reads a declared column, so publication checks it against the rows' schema.
            "use": {"step": "map", "input": {"items": {"from": "table", "path": ["rows"]}},
                    "body": {"step": "read_table", "input": {"text": {"from": "item", "path": ["url"]}}}},
        },
        "results": [{"from": "table"}],
    }
    workflow = load_workflow(document, key="test-read-table", actor=actor, subject_model="")
    run = run_until(start_run(workflow, actor=actor, input={"text": text}))
    return StepRun.system_queryset().get(run=run, node_key="table"), run


def test_read_table_returns_the_first_tables_rows_with_any_columns(execution: Any) -> None:
    actor, _sent = execution
    row, run = read_table(actor, TABLE_PAGE, ["name", "url"])
    assert run.status == RunStatus.SUCCEEDED
    assert row.outcome == "done"
    assert row.output == {"rows": [
        {"name": "Example API", "url": "https://api.example.test/items", "format": "json", "items path": "hits"},
        {"name": "Example XML", "url": "https://xml.example.test/items", "format": "xml"},
    ]}


def test_text_without_a_table_reads_as_empty(execution: Any) -> None:
    actor, _sent = execution
    row, _run = read_table(actor, "Just focus text.", ["url"])
    assert (row.outcome, row.output) == ("empty", {"rows": []})


def test_a_binding_to_an_undeclared_column_is_refused_at_publication(execution: Any) -> None:
    actor, _sent = execution
    with pytest.raises(DefinitionInvalid, match="path"):
        read_table(actor, TABLE_PAGE, ["name"])
