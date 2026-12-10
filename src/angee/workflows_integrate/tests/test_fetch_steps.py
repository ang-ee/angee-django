"""Fetch public feeds through a map, then merge the batches without duplicates."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from django.apps import apps

from angee.integrate.testing.http import mock_transport
from angee.workflows.testing.drivers import load_workflow, run_until, start_run

StepRun = apps.get_model("workflows", "StepRun")

pytestmark = pytest.mark.django_db(transaction=True)

HN = {
    "name": "Hacker News",
    "url": "https://hn.algolia.com/api/v1/search?tags=front_page",
    "format": "json",
    "items_path": ["hits"],
    "published_field": "created_at",
}
BLOG = {"name": "Example blog", "url": "https://blog.example.com/feed.xml", "format": "rss"}
ATOM = {"name": "Example atom", "url": "https://atom.example.com/feed", "format": "rss"}

HN_BODY = json.dumps({"hits": [
    {"title": "Invented launch", "url": "https://example.com/launch", "created_at": "2026-12-08T06:00:00Z"},
    {"title": "", "url": "https://example.com/untitled"},
    {"title": "Shared story", "url": "https://example.com/shared/"},
]})
RSS_BODY = b"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Shared story</title><link>https://example.com/shared</link>\
<pubDate>Tue, 08 Dec 2026 05:00:00 GMT</pubDate></item>
<item><title>Blog only</title><link>https://example.com/blog</link></item>
</channel></rss>"""
ATOM_BODY = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Atom entry</title><link rel="alternate" href="https://example.com/atom"/><updated>2026-12-08T04:00:00Z</updated></entry>
</feed>"""
EVIL_BODY = b"""<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title>
<link>https://example.com/x</link></item></channel></rss>"""


def graph(*, limit: int = 30) -> dict[str, Any]:
    return {
        "nodes": {
            "fetch": {
                "step": "map",
                "input": {"items": {"from": "input", "path": ["sources"]}},
                "body": {"step": "http_fetch", "input": {"from": "item"}, "config": {"limit": 5}},
                "next": {"done": "dedupe", "failed": "dedupe"},
            },
            "dedupe": {
                "step": "dedupe_items",
                "input": {"batches": {"from": "fetch"}},
                "config": {"limit": limit},
            },
        },
        "results": [{"from": "dedupe"}],
    }


def answer(bodies: dict[str, tuple[int, bytes]]) -> Any:
    def handler(request: httpx2.Request) -> httpx2.Response:
        status, body = bodies[request.url.host]
        return httpx2.Response(status, content=body)
    return handler


def run_fetch(actor: Any, sources: list[dict[str, Any]], bodies: dict[str, tuple[int, bytes]], **kwargs: Any) -> Any:
    workflow = load_workflow(graph(**kwargs), key="test-fetch-feeds", actor=actor, subject_model="")
    with mock_transport(answer(bodies)) as requests:
        run = run_until(start_run(workflow, actor=actor, input={"sources": sources}))
    return run, requests


def dedupe_row(run: Any) -> Any:
    return StepRun.system_queryset().get(run=run, node_key="dedupe")


def test_feeds_merge_in_source_order_without_duplicate_urls(execution: Any) -> None:
    actor, _sent = execution
    bodies = {
        "hn.algolia.com": (200, HN_BODY.encode()),
        "blog.example.com": (200, RSS_BODY),
        "atom.example.com": (200, ATOM_BODY),
    }

    run, requests = run_fetch(actor, [HN, BLOG, ATOM], bodies)

    assert len(requests) == 3
    row = dedupe_row(run)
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


def test_a_failed_source_is_skipped_and_the_rest_continue(execution: Any) -> None:
    actor, _sent = execution
    bodies = {"hn.algolia.com": (200, HN_BODY.encode()), "blog.example.com": (200, EVIL_BODY)}

    run, _requests = run_fetch(actor, [HN, BLOG], bodies, limit=1)

    row = dedupe_row(run)
    assert row.outcome == "done"
    assert [item["title"] for item in row.output["items"]] == ["Invented launch"]


def test_no_items_settles_empty(execution: Any) -> None:
    actor, _sent = execution
    bodies = {"blog.example.com": (200, b"<rss><channel></channel></rss>")}

    run, _requests = run_fetch(actor, [BLOG], bodies)

    assert dedupe_row(run).outcome == "empty"


def test_a_dtd_is_refused_in_any_encoding(execution: Any) -> None:
    """The parser, not a byte scan, refuses a DTD; UTF-16 cannot hide one."""
    actor, _sent = execution
    utf16 = EVIL_BODY.decode().replace('version="1.0"?>', 'version="1.0" encoding="UTF-16"?>', 1).encode("utf-16")
    bodies = {"blog.example.com": (200, utf16)}

    run, _requests = run_fetch(actor, [BLOG], bodies)

    row = dedupe_row(run)
    assert row.outcome == "empty"
    body_row = StepRun.system_queryset().get(run=run, node_key="fetch.body", map_index=0)
    assert body_row.status == "failed"


BRIEF = """# Morning one-pager

Focus on developer tools and AI infrastructure. Skip celebrity news.

| name | url | format | items_path | published_field |
|---|---|---|---|---|
| Hacker News | https://hn.algolia.com/api/v1/search?tags=front_page | json | hits | created_at |
| Example blog | https://blog.example.com/feed.xml | rss | | |

Keep it to one page.
"""


def test_a_brief_table_becomes_typed_sources_and_the_rest_is_focus(execution: Any) -> None:
    actor, _sent = execution
    workflow = load_workflow(
        {"nodes": {"brief": {"step": "feed_sources_from_markdown",
                             "input": {"body": {"from": "input", "path": ["body"]}}}},
         "results": [{"from": "brief"}]},
        key="test-brief-sources", actor=actor, subject_model="",
    )

    run = run_until(start_run(workflow, actor=actor, input={"body": BRIEF}))

    output = StepRun.system_queryset().get(run=run, node_key="brief").output
    assert [source["name"] for source in output["sources"]] == ["Hacker News", "Example blog"]
    assert output["sources"][0]["items_path"] == ["hits"]
    assert output["sources"][1]["format"] == "rss"
    assert "developer tools" in output["focus"] and "Keep it to one page." in output["focus"]
    assert "|" not in output["focus"]
