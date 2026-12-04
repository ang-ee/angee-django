"""Native Knowledge wikilinks and CommonMark link spans for source-preserving edits."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

from markdown_it import MarkdownIt
from markdown_it.common.utils import unescapeAll
from markdown_it.rules_inline import link as markdown_link

if TYPE_CHECKING:
    from collections.abc import Iterator

    from markdown_it.rules_inline import StateInline

WIKILINK_PREFIX = "wikilink:"
_WIKI = re.compile(r"\[\[([^\[\]\n]+?)\]\]")
_NEWLINE = re.compile(r"\r\n?|\n")


def wikilink_url(title: str, fragment: str = "") -> str:
    """Encode a title and, independently, an optional heading fragment."""

    url = WIKILINK_PREFIX + quote(title, safe="")
    return url + "#" + quote(fragment, safe="") if fragment else url


def parse_wikilink_url(url: str) -> tuple[str, str] | None:
    """Split before decoding so an encoded hash in a title stays in the title."""

    if not url.startswith(WIKILINK_PREFIX):
        return None
    title, _, fragment = url[len(WIKILINK_PREFIX):].partition("#")
    return unquote(title), unquote(fragment)


@dataclass(frozen=True)
class MarkdownLinkSpan:
    """A slice of the original source with the parsed link and rewrite metadata."""

    start: int | None
    end: int | None
    target: str
    wiki: bool = False
    display: str = ""
    reference_title: str | None = None


def _wiki_rule(state: StateInline, silent: bool) -> bool:
    # Native link labels balance their brackets during the silent pass. A
    # custom token there would make MarkdownIt reject the enclosing link.
    if silent:
        return False
    match = _WIKI.match(state.src, state.pos, state.posMax)
    if match is None:
        return False
    target, _, display = match[1].partition("|")
    target = unescapeAll(target).strip()
    if state.linkLevel or not target:
        state.pending += unescapeAll(match[0])
    else:
        token = state.push("knowledge_wikilink", "", 0)
        token.content = match[0]
        token.meta["span"] = MarkdownLinkSpan(
            state.pos, match.end(), target, True, unescapeAll(display).strip(),
        )
    state.pos = match.end()
    return True


def _link_rule(state: StateInline, silent: bool) -> bool:
    start, token_start = state.pos, len(state.tokens)
    if not markdown_link(state, silent):
        return False
    if silent or not state.env.get("knowledge_link_spans"):
        return True
    token = next(token for token in state.tokens[token_start:] if token.type == "link_open")
    label_end = state.md.helpers.parseLinkLabel(state, start, True)
    href = token.attrGet("href")
    if not isinstance(href, str):
        return True
    if "label" in token.meta:
        # Rewrite only the suffix of this use, leaving the literal label and
        # the shared reference definition (which may also serve images) intact.
        token.meta["span"] = MarkdownLinkSpan(
            label_end + 1, state.pos, href, reference_title=str(token.attrGet("title") or ""),
        )
    else:
        dest = label_end + 2
        while dest < state.pos and state.src[dest] in " \t\n":
            dest += 1
        parsed = state.md.helpers.parseLinkDestination(state.src, dest, state.posMax)
        if parsed.ok and parsed.pos < state.pos:
            token.meta["span"] = MarkdownLinkSpan(dest, parsed.pos, href)
    return True


# The same native inline/link rules own both the backlink and importer parses.
MARKDOWN = MarkdownIt("commonmark", {"store_labels": True})
MARKDOWN.inline.ruler.before("link", "knowledge_wikilink", _wiki_rule)
MARKDOWN.inline.ruler.at("link", _link_rule)


def parse_wikilinks(body: str) -> dict[str, str]:
    """Return the first display label for each referenced native title."""

    found: dict[str, str] = {}
    for block in MARKDOWN.parse(body):
        children = block.children or []
        for index, token in enumerate(children):
            if token.type == "knowledge_wikilink":
                span = token.meta["span"]
                target = span.target.partition("#")[0].strip()
                if target:
                    found.setdefault(target, span.display)
            elif token.type == "link_open":
                href = str(token.attrGet("href") or "")
                if (destination := parse_wikilink_url(href)) and (target := destination[0]):
                    label = []
                    for child in children[index + 1:]:
                        if child.type == "link_close":
                            break
                        label.append(child.content)
                    found.setdefault(target, "".join(label))
    return found


def source_link_spans(body: str) -> Iterator[MarkdownLinkSpan]:
    """Project MarkdownIt's inline positions through its block source maps.

    Inline tokens omit their container prefixes (heading, quote and list
    markers). Match the unchanged inline content on each mapped physical line,
    then apply edits to those original character positions.
    """

    lines = _NEWLINE.split(body)
    offsets = [0, *(match.end() for match in _NEWLINE.finditer(body))]
    for block in MARKDOWN.parse(body, {"knowledge_link_spans": True}):
        spans = [token.meta["span"] for token in block.children or () if "span" in token.meta]
        if not spans:
            continue
        if block.map is None:
            yield from (replace(span, start=None, end=None) for span in spans)
            continue
        first, last = block.map
        starts = {}
        inline_offset = 0
        line_index = first
        for line in block.content.split("\n"):
            while line_index < last:
                column = lines[line_index].find(line)
                if column >= 0:
                    starts[inline_offset] = line_index, offsets[line_index] + column
                    line_index += 1
                    break
                line_index += 1
            if line_index >= last and inline_offset not in starts:
                break
            inline_offset += len(line) + 1
        for span in spans:
            assert span.start is not None and span.end is not None
            begin = block.content.rfind("\n", 0, span.start) + 1
            end = block.content.rfind("\n", 0, span.end) + 1
            if begin not in starts or end not in starts:
                yield replace(span, start=None, end=None)
                continue
            first_line, first_offset = starts[begin]
            last_line, last_offset = starts[end]
            if last_line - first_line != block.content.count("\n", begin, end):
                yield replace(span, start=None, end=None)
                continue
            # Container markers between consecutive source lines are not part
            # of the inline token. A multiline reference suffix can replace
            # the complete raw range, including those consumed prefixes.
            yield replace(
                span, start=first_offset + span.start - begin, end=last_offset + span.end - end,
            )
