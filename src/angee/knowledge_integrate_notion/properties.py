"""Decode and present Notion property envelopes without opening provider URLs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from django.core.exceptions import ValidationError
from pydantic import BaseModel

from angee.integrate.net import parse_http_url

MAX_PROPERTIES = 64
_MAX_VALUES = 32
_MAX_TEXT = 4096
_MAX_NAME = 200
_MAX_URL = 1024
_MAX_VALUE_CHARS = 65_536
_PAGINATED = frozenset({"title", "rich_text", "people", "relation"})
_COLLECTIONS = frozenset({"multi_select", "people", "relation", "files", "array"})
_TEXT = frozenset({"string", "email", "phone_number", "created_time", "last_edited_time"})
_SUPPORTED = _TEXT | _PAGINATED | _COLLECTIONS | {
    "number", "checkbox", "boolean", "select", "status", "date", "url", "unique_id",
    "formula", "rollup", "created_by", "last_edited_by",
}


class NotionText(BaseModel):
    """The text projection provided by Notion's rich-text owner."""

    plain_text: str


class PropertyStatus(StrEnum):
    SCHEMA = "schema"
    VALUE = "value"
    EMPTY = "empty"
    INCOMPLETE = "incomplete"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class PropertyValue:
    text: str
    url: str | None = None


@dataclass(frozen=True)
class PropertyPresentation:
    id: str
    name: str
    kind: str
    status: PropertyStatus
    values: list[PropertyValue]


def property_needs_items(kind: str, value: Any, prop: Mapping[str, Any]) -> bool:
    """Detect explicit or potential truncation in Notion's inline values."""
    return kind in _PAGINATED and (
        prop.get("has_more") is True or (isinstance(value, list) and len(value) >= 25)
    )


def normalize_property_value(kind: str, value: Any) -> Any:
    """Decode Notion's typed value for the shared model mapping contract."""
    if kind in {"title", "rich_text"} and value is not None:
        return "".join(NotionText.model_validate(item).plain_text for item in value)
    if kind in {"relation", "people"} and value is not None:
        return [str(UUID(item["id"])) for item in value]
    if kind in {"select", "status"} and value is not None:
        return {"id": value["id"], "name": value["name"]}
    if kind == "multi_select" and value is not None:
        return [{"id": item["id"], "name": item["name"]} for item in value]
    return value


def notion_url(identity: UUID) -> str:
    """The durable source URL for a Notion page or data source."""
    return f"https://www.notion.so/{identity.hex}"


def _safe_url(value: Any) -> str | None:
    if (
        not isinstance(value, str) or len(value) > _MAX_URL
        or any(char.isspace() or not char.isprintable() or char == "\\" for char in value)
    ):
        return None
    try:
        parsed = parse_http_url(value)
    except ValidationError:
        return None
    return value if parsed.username is None and parsed.password is None else None


def _option_name(value: Mapping[str, Any]) -> str:
    name = value["name"]
    if not isinstance(name, str):
        raise ValueError("Invalid option name.")
    return name


def _date_text(value: Mapping[str, Any]) -> str:
    start, end, zone = value["start"], value.get("end"), value.get("time_zone")
    if not isinstance(start, str) or not all(item is None or isinstance(item, str) for item in (end, zone)):
        raise ValueError("Invalid date.")
    return start + (f" – {end}" if end else "") + (f" ({zone})" if zone else "")


def _values(kind: str, value: Any, *, nested: bool = False) -> Iterable[PropertyValue]:
    if value is None:
        return
    if kind in {"title", "rich_text"}:
        yield PropertyValue(normalize_property_value(kind, value))
    elif kind in {"checkbox", "boolean"} and isinstance(value, bool):
        yield PropertyValue("true" if value else "false")
    elif kind == "number" and type(value) in (int, float):
        yield PropertyValue(str(value))
    elif kind in {"select", "status"}:
        yield PropertyValue(_option_name(value))
    elif kind == "date":
        yield PropertyValue(_date_text(value))
    elif kind in _TEXT and isinstance(value, str):
        yield PropertyValue(value)
    elif kind == "url" and (url := _safe_url(value)) is not None:
        yield PropertyValue(url, url)
    elif kind == "unique_id" and isinstance(value.get("number"), int):
        prefix = value.get("prefix")
        number = str(value["number"])
        yield PropertyValue(f"{prefix}-{number}" if isinstance(prefix, str) and prefix else number)
    elif not nested and kind in {"formula", "rollup"}:
        child_kind = value["type"]
        yield from _values(child_kind, value[child_kind], nested=True)
    elif kind in _COLLECTIONS and isinstance(value, list):
        # Read no more than one extra entry beyond the public cap.
        for item in value[:_MAX_VALUES + 1]:
            if kind == "multi_select":
                yield PropertyValue(_option_name(item))
            elif kind == "files":
                # Provider-hosted URLs are expiring credentials. Present the name only.
                url = _safe_url(item["external"]["url"]) if item.get("type") == "external" else None
                yield PropertyValue(_option_name(item), url)
            elif kind == "array":
                item_kind = item["type"]
                # Notion returns nested, typed property envelopes in an array rollup.
                if item_kind == "array" or item_kind not in _SUPPORTED:
                    raise ValueError("Unsupported Notion rollup item.")
                yield from _values(item_kind, item[item_kind], nested=True)
            else:
                identity = UUID(item["id"])
                name = item.get("name")
                yield PropertyValue(
                    name if kind == "people" and isinstance(name, str) and name else str(identity),
                    notion_url(identity) if kind == "relation" else None,
                )
    elif kind in {"created_by", "last_edited_by"}:
        yield from _values("people", [value], nested=True)
    else:
        raise ValueError("Unsupported Notion property value.")


def _present_value(kind: str, prop: Mapping[str, Any]) -> tuple[PropertyStatus, list[PropertyValue]]:
    if kind not in _SUPPORTED:
        return PropertyStatus.UNSUPPORTED, []
    if kind not in prop:
        return PropertyStatus.INCOMPLETE, []
    value = prop[kind]
    if kind == "rollup" and isinstance(value, Mapping) and value.get("type") == "incomplete":
        return PropertyStatus.INCOMPLETE, []
    try:
        values = list(_values(kind, value))
    except (AttributeError, KeyError, TypeError, ValueError):
        return PropertyStatus.UNSUPPORTED, []
    truncated = (
        property_needs_items(kind, value, prop)
        or _truncated_rollup(kind, value)
        or len(values) > _MAX_VALUES
        or any(len(item.text) > _MAX_TEXT for item in values)
    )
    bounded = [PropertyValue(item.text[:_MAX_TEXT], item.url) for item in values[:_MAX_VALUES] if item.text.strip()]
    return (
        PropertyStatus.INCOMPLETE if truncated else (PropertyStatus.VALUE if bounded else PropertyStatus.EMPTY),
        bounded,
    )


def _truncated_rollup(kind: str, value: Any) -> bool:
    if kind != "rollup" or not isinstance(value, Mapping) or value.get("type") != "array":
        return False
    items = value.get("array")
    if not isinstance(items, list):
        return False
    return len(items) > _MAX_VALUES or any(
        property_needs_items(item["type"], item[item["type"]], item) for item in items
    )


def present_properties(
    properties: Mapping[str, Mapping[str, Any]], *, schema: bool,
) -> tuple[list[PropertyPresentation], bool]:
    """Identify properties by provider ID and publish only bounded display fields."""
    result: list[PropertyPresentation] = []
    seen: set[str] = set()
    truncated = False
    remaining = _MAX_VALUE_CHARS
    for name, prop in properties.items():
        identity, kind = prop.get("id"), prop.get("type")
        if not isinstance(identity, str) or not 1 <= len(identity) <= 128 or not isinstance(kind, str):
            truncated = True
            continue
        if identity in seen:
            truncated = True
            continue
        seen.add(identity)
        if len(result) == MAX_PROPERTIES:
            return result, True
        status, values = (PropertyStatus.SCHEMA, []) if schema else _present_value(kind, prop)
        retained = []
        for value in values:
            size = len(value.text) + len(value.url or "")
            if size > remaining:
                status = PropertyStatus.INCOMPLETE
                break
            remaining -= size
            retained.append(value)
        result.append(PropertyPresentation(identity, name[:_MAX_NAME], kind[:64], status, retained))
    return result, truncated
