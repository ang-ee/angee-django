"""Untrusted XML: one parser that refuses any document type, and the Expat floor it relies on.

Every integration that reads XML from outside (CardDAV's WebDAV answers, a
workflow's HTTP request) parses it here. ``ElementTree.XMLParser`` reads the
document in bounded feeds into a target that refuses a document type at its
declaration, so no entity it declares is expanded or fetched and no later chunk
is read; Expat's own amplification protections bound the rest, from the release
``angee.E035`` requires.
"""

from __future__ import annotations

import pyexpat
from collections.abc import Sequence
from typing import Any
from xml.etree import ElementTree

from django.core import checks

FEED_BYTES = 64 * 1024
"""How much one feed reads, so a refused document type stops before the chunks after it."""


class DtdRefused(ElementTree.ParseError):
    """A document declared a document type; nothing it declares is expanded or fetched."""


class _RefuseDoctype(ElementTree.TreeBuilder):
    """Refuse document types; Expat surfaces the refusal at the current feed boundary."""

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise DtdRefused("XML documents may not declare a document type.")


def parse_untrusted_xml(body: bytes) -> ElementTree.Element:
    """Parse untrusted XML in bounded feeds, refusing any document type.

    Raises :class:`DtdRefused` for a document type and ``ElementTree.ParseError``
    for any other malformed document. Namespaced names read ``{uri}local``.
    """

    parser = ElementTree.XMLParser(target=_RefuseDoctype())
    for start in range(0, len(body), FEED_BYTES):
        parser.feed(body[start : start + FEED_BYTES])
    return parser.close()


def check_expat_version(app_configs: Sequence[Any] | None = None, **kwargs: object) -> list[checks.CheckMessage]:
    """Require Expat's amplification protections wherever untrusted XML is parsed."""

    del app_configs, kwargs
    if pyexpat.version_info >= (2, 7, 2):
        return []
    version = ".".join(str(part) for part in pyexpat.version_info)
    return [
        checks.Error(
            f"Expat 2.7.2 or later is required to parse untrusted XML; Python is linked against {version}.",
            hint="Upgrade Python or its linked Expat library.",
            id="angee.E035",
        )
    ]
