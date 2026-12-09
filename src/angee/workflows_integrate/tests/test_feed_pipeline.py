"""The morning feed graph on the general steps: HTTP request per source, Transform data per answer, dedupe."""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from django.apps import apps

from angee.integrate.testing.http import mock_transport
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows_integrate.tests.test_fetch_steps import ATOM_BODY, EVIL_BODY, HN_BODY, RSS_BODY

StepRun = apps.get_model("workflows", "StepRun")

pytestmark = pytest.mark.django_db(transaction=True)

HN = {"name": "Hacker News", "url": "https://hn.algolia.com/api/v1/search", "format": "json",
      "items_path": ["hits"], "title_field": "title", "url_field": "url", "published_field": "created_at"}
BLOG = {"name": "Example blog", "url": "https://blog.example.com/feed.xml", "format": "rss",
        "items_path": ["channel", "item"], "title_field": "title", "url_field": "link", "published_field": "pubDate"}
ATOM = {"name": "Example atom", "url": "https://atom.example.com/feed", "format": "rss",
        "items_path": ["entry"], "title_field": "title", "url_field": "link.@href", "published_field": "updated"}
FIELDS = {
    "type": "object",
    "properties": {name: {"type": "string"} for name in ("title", "url", "source", "published_at")},
    "required": ["title", "url", "source"],
    "additionalProperties": False,
}
TYPES = {"hn.algolia.com": "application/json", "blog.example.com": "application/rss+xml",
         "atom.example.com": "application/atom+xml"}


def graph() -> dict[str, Any]:
    return {
        "nodes": {
            "fetch": {
                "step": "map",
                "input": {"items": {"from": "input", "path": ["sources"]}},
                "body": {
                    "step": "http_request",
                    "config": {"url": "{input[url]}", "inputs": ["url"]},
                    "input": {"url": {"from": "item", "path": ["url"]}, "context": {"from": "item"}},
                },
                "next": {"done": "shape", "failed": "shape"},
            },
            "shape": {
                "step": "map",
                "input": {"items": {"from": "fetch"}},
                "body": {
                    "step": "transform_data",
                    "config": {
                        "inputs": ["source"],
                        "list_path": "{input[source][items_path]}",
                        "fields": FIELDS,
                        "map": {
                            "title": "{input[source][title_field]}", "url": "{input[source][url_field]}",
                            "source": "={input[source][name]}", "published_at": "{input[source][published_field]}",
                        },
                        "limit": 5,
                    },
                    "input": {"data": {"from": "item", "path": ["output", "body"]},
                              "source": {"from": "item", "path": ["output", "context"]}},
                },
                "next": {"done": "dedupe", "failed": "dedupe"},
            },
            "dedupe": {"step": "dedupe_items", "input": {"batches": {"from": "shape"}}, "config": {"limit": 30}},
        },
        "results": [{"from": "dedupe"}],
    }


def run_feeds(actor: Any, sources: list[dict[str, Any]], bodies: dict[str, tuple[int, bytes]]) -> Any:
    def handler(request: httpx2.Request) -> httpx2.Response:
        status, body = bodies[request.url.host]
        return httpx2.Response(status, content=body, headers={"content-type": TYPES[request.url.host]})

    workflow = load_workflow(graph(), key="test-feed-pipeline", actor=actor, subject_model="")
    with mock_transport(handler):
        run = run_until(start_run(workflow, actor=actor, input={"sources": sources}))
    return StepRun.system_queryset().get(run=run, node_key="dedupe")


def test_same_items_as_the_feed_fetch(execution: Any) -> None:
    actor, _sent = execution
    bodies = {"hn.algolia.com": (200, HN_BODY.encode()), "blog.example.com": (200, RSS_BODY),
              "atom.example.com": (200, ATOM_BODY)}
    row = run_feeds(actor, [HN, BLOG, ATOM], bodies)
    assert row.outcome == "done"
    assert row.output == {"items": [
        {"title": "Invented launch", "url": "https://example.com/launch", "source": "Hacker News",
         "published_at": "2026-12-08T06:00:00Z"},
        {"title": "Shared story", "url": "https://example.com/shared/", "source": "Hacker News",
         "published_at": None},
        {"title": "Blog only", "url": "https://example.com/blog", "source": "Example blog", "published_at": None},
        {"title": "Atom entry", "url": "https://example.com/atom", "source": "Example atom",
         "published_at": "2026-12-08T04:00:00Z"},
    ]}


@pytest.mark.parametrize("failure", [(404, b""), (200, EVIL_BODY)])
def test_one_failed_feed_is_skipped(execution: Any, failure: tuple[int, bytes]) -> None:
    actor, _sent = execution
    row = run_feeds(actor, [HN, BLOG], {"hn.algolia.com": (200, HN_BODY.encode()), "blog.example.com": failure})
    assert row.outcome == "done"
    assert [item["source"] for item in row.output["items"]] == ["Hacker News", "Hacker News"]
    assert "1 sources failed and were skipped." in str(row.attempts.system_context(reason="test").get().notes)


def branch(source: dict[str, Any], name: str) -> dict[str, Any]:
    """One source as its own steps: a fixed-URL request, then its own shape, both into the join."""
    return {
        f"get_{name}": {"step": "http_request", "config": {"url": source["url"]}, "input": {},
                        # A source that fails goes straight to the join, which skips its absent list.
                        "next": {"done": f"shape_{name}", "error": "dedupe"}},
        f"shape_{name}": {
            "step": "transform_data",
            "config": {
                "list_path": ".".join(source["items_path"]), "fields": FIELDS,
                "map": {"title": source["title_field"], "url": source["url_field"], "source": "=" + source["name"],
                        "published_at": source["published_field"]},
                "limit": 5,
            },
            "input": {"data": {"from": f"get_{name}", "path": ["body"]}},
            "next": {"done": "dedupe"},
        },
    }


def branch_graph() -> dict[str, Any]:
    names = {"hn": HN, "blog": BLOG, "atom": ATOM}
    # A graph has one entry; here a no-op shape, in the real graph the brief read. The branches start together.
    nodes: dict[str, Any] = {"start": {
        "step": "transform_data", "config": {"fields": {"type": "object", "properties": {}}},
        "input": {"data": {"value": []}}, "next": {"done": [f"get_{name}" for name in names]},
    }}
    for name, source in names.items():
        nodes.update(branch(source, name))
    nodes["dedupe"] = {"step": "dedupe_items", "config": {"inputs": list(names), "limit": 30},
                       "input": {name: {"from": f"shape_{name}"} for name in names}}
    return {"nodes": nodes, "results": [{"from": "dedupe"}]}


def run_branches(actor: Any, bodies: dict[str, tuple[int, bytes]]) -> Any:
    def handler(request: httpx2.Request) -> httpx2.Response:
        status, body = bodies[request.url.host]
        return httpx2.Response(status, content=body, headers={"content-type": TYPES[request.url.host]})

    workflow = load_workflow(branch_graph(), key="test-feed-branches", actor=actor, subject_model="")
    with mock_transport(handler):
        run = run_until(start_run(workflow, actor=actor, input={}))
    return StepRun.system_queryset().get(run=run, node_key="dedupe")


def test_parallel_branches_join_at_dedupe_with_the_same_items(execution: Any) -> None:
    """Sources fixed in their own steps give what the sources-table map gives."""
    actor, _sent = execution
    bodies = {"hn.algolia.com": (200, HN_BODY.encode()), "blog.example.com": (200, RSS_BODY),
              "atom.example.com": (200, ATOM_BODY)}
    assert run_branches(actor, bodies).output == run_feeds(actor, [HN, BLOG, ATOM], bodies).output


def test_a_failed_branch_is_skipped_at_the_join(execution: Any) -> None:
    actor, _sent = execution
    bodies = {"hn.algolia.com": (200, HN_BODY.encode()), "blog.example.com": (404, b""),
              "atom.example.com": (200, ATOM_BODY)}
    row = run_branches(actor, bodies)
    assert row.outcome == "done"
    assert {item["source"] for item in row.output["items"]} == {"Hacker News", "Example atom"}
