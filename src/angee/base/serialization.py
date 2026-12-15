"""JSON representation, bounds and storage-safe values shared by addons."""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

_SEPARATORS = (",", ":")
ASCII_JSON = json.JSONEncoder(sort_keys=True, separators=_SEPARATORS)
STRINGIFIED_JSON = json.JSONEncoder(sort_keys=True, separators=_SEPARATORS, ensure_ascii=False, default=str)
_CANONICAL_JSON = json.JSONEncoder(
    sort_keys=True, separators=_SEPARATORS, ensure_ascii=False, allow_nan=False,
)


def canonical_json(value: Any) -> str:
    """Serialize compact, finite JSON with deterministic object ordering."""
    return _CANONICAL_JSON.encode(value)


MAX_JSON_DEPTH = 64
"""Maximum nesting inside an accepted application value."""

MAX_JSON_DOCUMENT_DEPTH = 128
"""Maximum nesting of a decoded document, including its request or record envelope."""

MAX_JSON_MEMBERS = 1_000_000
"""Maximum member count after expanding any shared containers."""

_CONTAINERS = (dict, list, tuple)


@dataclass
class _ContainerWalk:
    identity: int
    children: Iterator[Any]
    height: int
    size: int

    @classmethod
    def begin(cls, container: Any) -> _ContainerWalk:
        values = container.values() if isinstance(container, dict) else container
        children = (value for value in values if isinstance(value, _CONTAINERS))
        return cls(id(container), children, int(bool(values)), len(values))

    def include(self, child_height: int, child_size: int) -> None:
        self.height = max(self.height, child_height + 1)
        self.size += child_size


def json_bound_violation(
    value: Any, *, depth: int = MAX_JSON_DEPTH, members: int | None = MAX_JSON_MEMBERS,
) -> str | None:
    """Return the first violated JSON bound. Shared containers count per occurrence."""
    if not isinstance(value, _CONTAINERS):
        return None
    deeper = f"nests deeper than {depth} levels"
    larger = f"holds more than {members} members"
    stack: list[_ContainerWalk] = []
    active: set[int] = set()
    measured: dict[int, tuple[int, int]] = {}
    total = 0
    queued = value

    while queued is not None or stack:
        if queued is not None:
            current = _ContainerWalk.begin(queued)
            queued = None
            if current.identity in active or (current.height and len(stack) >= depth):
                return deeper
            stack.append(current)
            active.add(current.identity)
            total += current.size
        else:
            current = stack[-1]
            child = next(current.children, None)
            if child is None:
                stack.pop()
                active.remove(current.identity)
                measured[current.identity] = (current.height, current.size)
                if stack:
                    stack[-1].include(current.height, current.size)
            elif (known := measured.get(id(child))) is not None:
                height, size = known
                if len(stack) + height > depth:
                    return deeper
                current.include(height, size)
                total += size
            else:
                queued = child
        if members is not None and total > members:
            return larger
    return None


def decode_json(data: str | bytes, **options: Any) -> Any:
    """Decode with json.loads and report excess nesting as a malformed document."""
    try:
        decoded = json.loads(data, **options)
    except RecursionError:
        raise json.JSONDecodeError("JSON nests too deeply to decode", "", 0) from None
    violation = json_bound_violation(decoded, depth=MAX_JSON_DOCUMENT_DEPTH, members=None)
    if violation is not None:
        raise json.JSONDecodeError(f"JSON {violation}", "", 0)
    return decoded


def _json_number(spelling: str) -> tuple[str, Decimal]:
    # The tag distinguishes true/false from numerically equal zero and one.
    return ("number", Decimal(spelling))


def json_equal(left: Any, right: Any) -> bool:
    """Compare according to JSON value identity, including decimal number equality."""
    parsed_left = json.loads(canonical_json(left), parse_int=_json_number, parse_float=_json_number)
    parsed_right = json.loads(canonical_json(right), parse_int=_json_number, parse_float=_json_number)
    return bool(parsed_left == parsed_right)


def canonical_json_sha256(value: Any = None, *, chunks: Iterable[str] | None = None) -> str:
    """Hash canonical JSON or a deterministic stream supplied by its owner."""
    digest = hashlib.sha256()
    for part in (canonical_json(value),) if chunks is None else chunks:
        digest.update(part.encode("utf-8"))
    return digest.hexdigest()


def strip_null_bytes(value: Any) -> Any:
    """Remove NUL from strings, including JSON object keys, before database storage."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {strip_null_bytes(key): strip_null_bytes(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(map(strip_null_bytes, value))
    if isinstance(value, list):
        return list(map(strip_null_bytes, value))
    return value


def json_safe(value: Any) -> Any:
    """Coerce common Python data to a serializable value with stable unordered output."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, Mapping):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(map(json_safe, value), key=ASCII_JSON.encode)
    return str(value)
