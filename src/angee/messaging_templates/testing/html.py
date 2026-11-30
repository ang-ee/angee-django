"""Read a rendered message with browser HTML parsing rules."""

from functools import lru_cache
from typing import Any

import html5lib


@lru_cache(maxsize=4_096)
def read_html(html: str, *, scripting: bool) -> tuple[list[tuple[Any, ...]], list[str]]:
    """What a browser reads of a rendered body, by html5lib's WHATWG tokeniser and tree construction.

    The elements in document order with their attributes, and the comments; then the text of every ``style`` and
    ``script`` element. ``scripting`` reads ``noscript`` as a browser with scripting on or off does. Independent of
    the ``html.parser`` the HTML checks are built on, so a difference between the two is what it finds. The whole
    document is read, what lies before and after its ``html`` element too, and from its bytes in the character set
    it declares, as a browser reads a mail sent without one.
    """

    root = html5lib.HTMLParser(
        tree=html5lib.getTreeBuilder("etree", fullTree=True), namespaceHTMLElements=False,
    ).parse(html.encode(), scripting=scripting, likely_encoding="utf-8", useChardet=False)
    markup: list[tuple[Any, ...]] = []
    raw: list[str] = []
    for element in root.iter():
        if not isinstance(element.tag, str):
            markup.append(("comment", element.text))
        elif element.tag not in ("br", "wbr") or element.attrib:  # a bare <br> or <wbr> a markup filter writes
            markup.append(("start", element.tag, tuple(element.attrib.items())))
            if element.tag in ("style", "script"):
                raw.append(element.text or "")
    return markup, raw

