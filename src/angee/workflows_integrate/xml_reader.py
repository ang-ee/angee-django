"""Turn an untrusted XML answer, parsed by ``angee.integrate.xml``, into plain JSON."""

from __future__ import annotations

from typing import Any
from xml.etree import ElementTree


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

