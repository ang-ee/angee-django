"""Tolerant reading of JSON-lines transcripts, whose formats are undocumented and change between releases."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

from angee.agents.recorders import Opener, iter_lines


def iter_records(
    open_stream: Opener, *, skip: Callable[[bytes], object] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield each decodable record. The last line of a session still being written is often partial.

    ``skip`` drops a line before it is decoded.
    """

    with open_stream() as stream:
        for line in iter_lines(stream):
            if skip is not None and skip(line):
                continue
            try:
                record = json.loads(line)
            except ValueError, RecursionError:
                continue
            if isinstance(record, dict):
                yield record


def as_text(value: Any) -> str:
    """The value when it is a string, else an empty one."""

    return value if isinstance(value, str) else ""


def as_dict(value: Any) -> dict[str, Any]:
    """The value when it is an object, else an empty one."""

    return value if isinstance(value, dict) else {}


def content_blocks(content: Any) -> list[dict[str, Any]]:
    """A message's content blocks. A plain string is one text block."""

    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def flatten_content(content: Any) -> str:
    """Join a content value's text, naming what is not text instead of inlining it."""

    parts = []
    for block in content_blocks(content):
        kind = as_text(block.get("type"))
        parts.append(
            as_text(block.get("text")) if kind in {"text", "input_text", "output_text"} else f"[{kind or 'attachment'}]"
        )
    return "\n".join(part for part in parts if part)


def as_time(value: Any) -> datetime | None:
    """An ISO timestamp as an aware instant, read as UTC when it names no zone."""

    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment is not None and moment.tzinfo is None else moment
