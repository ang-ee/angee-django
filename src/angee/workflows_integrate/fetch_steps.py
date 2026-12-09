"""Fetch public feeds into trimmed items, and merge fetched batches without duplicates."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import urlsplit
from xml.parsers import expat

from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field, field_validator

from angee.integrate.http import HttpClient
from angee.workflows.maps import MapItem
from angee.workflows.schemas import InputName, named_input_schema, unique_input_names
from angee.workflows.steps import Settlement, Step, StepMode
from angee.workflows_integrate.xml_reader import DtdRefused, parse_xml_without_dtd

MAX_FEED_BYTES = 2_000_000
"""Largest feed body one fetch reads; a bigger feed fails instead of being truncated."""

_ATOM = "{http://www.w3.org/2005/Atom}"


class FeedSource(BaseModel):
    """One source: a public URL and how to read its items.

    ``json`` reads the list at ``items_path`` and the named fields of each entry;
    ``rss`` reads RSS 2.0 ``item`` or Atom ``entry`` elements.
    """

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=2048)
    format: Literal["json", "rss"]
    items_path: list[str] = Field(default_factory=list)
    title_field: str = "title"
    url_field: str = "url"
    published_field: str | None = None


class FeedItem(BaseModel):
    """One trimmed item; never the raw entry."""

    model_config = ConfigDict(extra="forbid")
    title: str
    url: str
    source: str
    published_at: str | None = None


class FeedItems(BaseModel):
    """The items one source returned, newest-first as the source orders them."""

    model_config = ConfigDict(extra="forbid")
    items: list[FeedItem]


class FetchConfig(BaseModel):
    """Bound how many items one source contributes."""

    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=10, ge=1, le=100)


class HttpFetch(Step[FeedSource, FeedItems, FetchConfig]):
    """GET one public feed and return at most ``limit`` trimmed items.

    The pinned client refuses private addresses and redirects; the body is capped
    and never stored. One note names the host and the count.
    """

    key = "http_fetch"
    icon = "link"
    label = "Fetch feed"
    summary = "Fetch one JSON or RSS feed over HTTPS and return its items."
    mode = StepMode.IO
    timeout = timedelta(seconds=30)
    effect_idempotent = True
    internal = True
    """Retired from the palette: HTTP request and Transform data replace it. Kept while a version or run uses it."""

    def run(self, ctx: Any) -> Settlement:
        source = ctx.input
        host = urlsplit(source.url).hostname or ""
        if urlsplit(source.url).scheme != "https":
            raise ValidationError("A feed URL must use https.")
        body = HttpClient().download_capped(source.url, cap=MAX_FEED_BYTES + 1, timeout=20)
        if body is None:
            raise ValidationError(f"{host} did not return a feed.")
        if len(body) > MAX_FEED_BYTES:
            raise ValidationError(f"The feed from {host} is larger than {MAX_FEED_BYTES} bytes.")
        parse = parse_json_items if source.format == "json" else parse_rss_items
        items = parse(body, source)[: ctx.config.limit]
        ctx.note(f"Fetched {len(items)} items from {host}.")
        return ctx.done(FeedItems(items=items))


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse_json_items(body: bytes, source: FeedSource) -> list[FeedItem]:
    """Read the entry list at ``items_path``; skip entries without a title or URL."""
    try:
        data: Any = json.loads(body)
    except ValueError as error:
        raise ValidationError(f"The feed {source.name!r} is not valid JSON.") from error
    for key in source.items_path:
        data = data.get(key) if isinstance(data, dict) else None
    if not isinstance(data, list):
        raise ValidationError(f"The feed {source.name!r} has no list at {'.'.join(source.items_path) or 'its root'}.")
    items = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        title, url = _text(entry.get(source.title_field)), _text(entry.get(source.url_field))
        if title and url:
            published = _text(entry.get(source.published_field)) if source.published_field else ""
            items.append(FeedItem(title=title, url=url, source=source.name, published_at=published or None))
    return items


def parse_rss_items(body: bytes, source: FeedSource) -> list[FeedItem]:
    """Read RSS 2.0 items or Atom entries; the parser refuses any DTD before it can declare an entity."""
    try:
        root = parse_xml_without_dtd(body)
    except DtdRefused as error:
        raise ValidationError(f"The feed {source.name!r} declares a DTD, which is not read.") from error
    except expat.ExpatError as error:
        raise ValidationError(f"The feed {source.name!r} is not valid XML.") from error
    items = []
    for entry in root.iter("item"):
        title, url = _text(entry.findtext("title")), _text(entry.findtext("link"))
        if title and url:
            published = _text(entry.findtext("pubDate"))
            items.append(FeedItem(title=title, url=url, source=source.name, published_at=published or None))
    for entry in root.iter(f"{_ATOM}entry"):
        link = entry.find(f"{_ATOM}link[@rel='alternate']")
        if link is None:
            link = entry.find(f"{_ATOM}link")
        title, url = _text(entry.findtext(f"{_ATOM}title")), _text(link.get("href") if link is not None else "")
        if title and url:
            published = _text(entry.findtext(f"{_ATOM}updated") or entry.findtext(f"{_ATOM}published"))
            items.append(FeedItem(title=title, url=url, source=source.name, published_at=published or None))
    return items


class BriefInput(BaseModel):
    """Markdown that holds a sources table; any reader's text output fits."""

    model_config = ConfigDict(extra="ignore")
    body: str


class Brief(BaseModel):
    """The sources a brief lists, and its remaining text as the writer's focus."""

    model_config = ConfigDict(extra="forbid")
    sources: list[FeedSource]
    focus: str


_SOURCE_COLUMNS = {"name", "url", "format", "items_path", "title_field", "url_field", "published_field"}


class FeedSourcesFromMarkdown(Step[BriefInput, Brief, None]):
    """Read the first Markdown table whose header has ``name``, ``url`` and ``format`` columns.

    ``items_path`` is dot-separated; empty cells keep each field's default. All
    text outside the table becomes ``focus``.
    """

    key = "feed_sources_from_markdown"
    # Kept for graphs already published with it; new graphs read the table with the general Read table step.
    internal = True
    icon = "list"
    label = "Read sources table"
    summary = "Read the sources table and focus text from a brief page."

    def run(self, ctx: Any) -> Settlement:
        lines = ctx.input.body.splitlines()
        sources: list[FeedSource] = []
        header: list[str] | None = None
        table: set[int] = set()
        for index, line in enumerate(lines):
            row = line.strip()
            cells = [cell.strip() for cell in row.strip("|").split("|")] if row.startswith("|") else None
            if cells is None:
                if header is not None and sources:
                    break
                header = None
                continue
            if header is None:
                names = [cell.lower() for cell in cells]
                if {"name", "url", "format"} <= set(names):
                    header = names
                    table.add(index)
                continue
            table.add(index)
            if all(set(cell) <= set("-: ") for cell in cells):
                continue
            row = {
                column: value for column, value in zip(header, cells, strict=False)
                if column in _SOURCE_COLUMNS and value
            }
            if "items_path" in row:
                row["items_path"] = [part for part in row["items_path"].split(".") if part]
            try:
                sources.append(FeedSource.model_validate(row))
            except ValueError as error:
                raise ValidationError(f"Sources table row {len(sources) + 1} is invalid: {error}") from error
        if not sources:
            raise ValidationError("The brief has no sources table with name, url and format columns.")
        focus = "\n".join(line for index, line in enumerate(lines) if index not in table).strip()
        ctx.note(f"The brief lists {len(sources)} sources.")
        return ctx.done(Brief(sources=sources, focus=focus))


class DedupeInput(BaseModel):
    """A fetch map's per-source results, and the item lists configured as named inputs; failed sources are skipped."""

    model_config = ConfigDict(extra="allow")
    batches: list[MapItem[FeedItems]] = Field(default=[], title="Fetched item lists")


class DedupeConfig(BaseModel):
    """Bound how many items continue."""

    model_config = ConfigDict(extra="forbid")
    inputs: list[InputName] = Field(default=[], json_schema_extra={"widget": "tagInput"})
    """Item lists beside ``batches``, each bound on its own to one step's ``{"items": [...]}``: one per branch."""
    limit: int = Field(default=30, ge=1, le=200)

    @field_validator("inputs")
    @classmethod
    def unique_inputs(cls, names: list[str]) -> list[str]:
        """Refuse repeated or reserved input names at publication."""
        return unique_input_names(names)


class DedupeItems(Step[DedupeInput, FeedItems, DedupeConfig]):
    """Merge fetched batches in source order, keep the first item per URL, and cap the total.

    ``empty`` settles when no item remains, so a graph can end quietly on a day without news.
    """

    key = "dedupe_items"
    icon = "filter"
    label = "Merge and dedupe items"
    summary = "Merge fetched item lists, remove duplicates and keep the newest."
    outcomes = {"done": "Items ready", "empty": "No items"}

    @classmethod
    def input_schema(cls, *, config: Any = None) -> dict[str, Any]:
        """Take a map's ``batches``, or one optional item list per configured input: parallel branches joining here.

        A branch that failed binds nothing, so its input is absent and skipped like a failed batch.
        """
        base = super().input_schema()
        if config is None or not config.inputs:
            return base
        lists = FeedItems.model_json_schema()
        defs = {**base.get("$defs", {}), **lists.pop("$defs", {}), "FeedItems": lists}
        named = named_input_schema(base, config.inputs, keep_data=True)
        properties = {**named["properties"], **{
            name: {"$ref": "#/$defs/FeedItems", "title": named["properties"][name]["title"]} for name in config.inputs}}
        return {**named, "properties": properties, "required": [], "additionalProperties": False, "$defs": defs}

    def run(self, ctx: Any) -> Settlement:
        seen: set[str] = set()
        items: list[FeedItem] = []
        named = [FeedItems.model_validate(extra) if isinstance(extra := (ctx.input.model_extra or {}).get(name), dict)
                 else None for name in ctx.config.inputs]
        failed = 0
        batches = [batch.output for batch in ctx.input.batches] + named
        for batch in batches:
            if not isinstance(batch, FeedItems):
                failed += 1
                continue
            for item in batch.items:
                key = item.url.rstrip("/")
                if key not in seen:
                    seen.add(key)
                    items.append(item)
        items = items[: ctx.config.limit]
        if failed:
            ctx.note(f"{failed} sources failed and were skipped.", tone="warning")
        ctx.note(f"{len(items)} items after removing duplicates.")
        return ctx.done(FeedItems(items=items), outcome="done" if items else "empty")
