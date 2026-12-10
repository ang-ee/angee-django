"""Read untrusted XML with every DTD refused, and turn it into plain JSON."""

from __future__ import annotations

from typing import Any, NoReturn
from xml.etree import ElementTree
from xml.parsers import expat


class DtdRefused(Exception):
    """A document declared a DTD; nothing it declares is expanded or fetched."""


def parse_xml_without_dtd(body: bytes) -> ElementTree.Element:
    """Build an ElementTree from expat with every DTD refused at its first declaration.

    The C-accelerated ``XMLParser`` hides its expat handlers, so the tree is built
    here from the same expat parser; namespaced names keep ElementTree's ``{uri}local``.
    """
    builder = ElementTree.TreeBuilder()
    parser = expat.ParserCreate(namespace_separator=" ")

    def name(raw: str) -> str:
        uri, _, local = raw.rpartition(" ")
        return f"{{{uri}}}{local}" if uri else local

    def refuse(*_args: Any) -> NoReturn:
        raise DtdRefused()

    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.ExternalEntityRefHandler = refuse
    parser.StartElementHandler = lambda tag, attrs: builder.start(name(tag), {name(k): v for k, v in attrs.items()})
    parser.EndElementHandler = lambda tag: builder.end(name(tag))
    parser.CharacterDataHandler = builder.data
    parser.Parse(body, True)
    return builder.close()


def _local(name: str) -> str:
    return name.rpartition("}")[2]


def xml_to_json(element: ElementTree.Element) -> Any:
    """Return an element's content as JSON: the element itself is not a key.

    Children become keys by local name (namespace URIs dropped); a repeated
    child becomes a list. Attributes become ``@name``. Text alone is a string;
    text beside attributes or children is ``#text``. An empty element is ``None``.
    """

    value: dict[str, Any] = {f"@{_local(key)}": item for key, item in element.attrib.items()}
    for child in element:
        key, item = _local(child.tag), xml_to_json(child)
        if key not in value:
            value[key] = item
        elif isinstance(value[key], list):
            value[key].append(item)
        else:
            value[key] = [value[key], item]
    text = (element.text or "").strip()
    if not value:
        return text or None
    if text:
        value["#text"] = text
    return value

