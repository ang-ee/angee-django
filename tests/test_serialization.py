"""Tests for shared JSON-safe serialization helpers."""

from __future__ import annotations

import datetime
import hashlib
import inspect
import json
import math
import sys
import threading
from decimal import Decimal
from typing import Any

import pytest

from angee.base import serialization
from angee.base.serialization import (
    MAX_JSON_DEPTH,
    MAX_JSON_DOCUMENT_DEPTH,
    MAX_JSON_MEMBERS,
    canonical_json,
    canonical_json_sha256,
    decode_json,
    json_bound_violation,
    json_equal,
    json_safe,
)


def test_canonical_json_digest_has_one_stable_unicode_spelling() -> None:
    """Key order, compact separators and UTF-8 hashing are shared facts."""

    canonical = '{"a":"é","b":2}'
    assert canonical_json({"b": 2, "a": "é"}) == canonical
    assert canonical_json_sha256({"b": 2, "a": "é"}) == hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()


def test_canonical_json_rejects_nonfinite_values() -> None:
    """A digest never assigns a durable identity to non-standard JSON."""

    with pytest.raises(ValueError):
        canonical_json_sha256({"value": math.nan})


@pytest.mark.parametrize(
    ("left", "right", "equal"),
    [
        ([False], [0], False),
        (True, 1, False),
        ({"a": False}, {"a": 0}, False),
        ({"a": [True]}, {"a": [1.0]}, False),
        (None, False, False),
        ("1", 1, False),
        (1, 1.0, True),
        ({"a": [1]}, {"a": (1.0,)}, True),
        (1e16, 10**16, True),
        (-0.0, 0.0, True),
        (float(2**53 + 1), 2**53 + 1, False),
        ({"b": [1, 2], "a": "é"}, {"a": "é", "b": (1, 2)}, True),
        ([1, 2], [2, 1], False),
    ],
)
def test_json_equal_compares_json_values_never_python_ones(left: object, right: object, equal: bool) -> None:
    """A bool is never a number, and a number is the value its spelling denotes.

    ``1e+16`` and ``-0.0`` are what PostgreSQL's ``jsonb`` reads back as
    ``10000000000000000`` and ``0.0``; numbers compare exactly, so the float
    nearest ``2**53 + 1`` is another number.
    """

    assert json_equal(left, right) is equal
    assert json_equal(right, left) is equal


def test_json_equal_refuses_what_canonical_json_refuses() -> None:
    """A value without a JSON spelling has no JSON value to compare."""

    with pytest.raises(ValueError):
        json_equal(math.nan, math.nan)


def test_jsonb_text_size_counts_plain_decimal_numbers() -> None:
    values = [1e16, 1.5e-10, 1e300, 0.0, -0.0, 1.0, [-0.0, -0.0], True, 1, False, None, -12]
    assert [serialization.jsonb_text_size(value) for value in values] == [17, 13, 301, 3, 3, 3, 10, 4, 1, 5, 4, 3]


def test_jsonb_text_size_counts_separators_and_escapes() -> None:
    values = [[1, 2], {"a": 1}, "é", "\u0001", [], {}]
    assert [serialization.jsonb_text_size(value) for value in values] == [6, 8, 4, 8, 2, 2]
    nested = {"é\n": [True, None, {"a": '"\\\t', "b": []}], "🦔": {}}
    assert serialization.jsonb_text_size(nested) == len(json.dumps(nested, ensure_ascii=False).encode())


@pytest.mark.parametrize("depth", [475, 550])
def test_jsonb_text_size_handles_deep_storable_values(depth: int) -> None:
    value: Any = "é"
    for _ in range(depth):
        value = [value]
    assert serialization.jsonb_text_size(serialization.storable_json(value)) == 4 + 2 * depth


def test_canonical_digest_distinguishes_lone_surrogates() -> None:
    assert canonical_json_sha256("\ud800") != canonical_json_sha256("?")
    assert canonical_json_sha256("\ud800") != canonical_json_sha256("\ud801")


def test_jsonb_text_size_is_at_least_the_canonical_spelling() -> None:
    for value in [None, True, False, 0, -1, 0.0, 1.0, 1e16, 1e300, -5e-324, "é", [], {}, {"\n": [1, 2]}]:
        assert serialization.jsonb_text_size(value) >= len(canonical_json(value).encode())
    assert serialization.jsonb_text_size(-0.0) == len(canonical_json(-0.0).encode()) - 1


def test_json_safe_normalizes_nested_values() -> None:
    """Nested scalar values are converted to deterministic JSON primitives."""

    value = {
        "date": datetime.date(2026, 5, 31),
        "time": datetime.time(12, 30, 15),
        "datetime": datetime.datetime(2026, 5, 31, 12, 0, 0),
        "decimal": Decimal("3.50"),
        "bytes": b"abc",
        "nonfinite": [math.nan, math.inf, -math.inf],
        "set": {"b", "a"},
        "frozen": frozenset((2, 1)),
        "items": (Decimal("1.25"), object()),
    }

    result = json_safe(value)

    assert result["date"] == "2026-05-31"
    assert result["time"] == "12:30:15"
    assert result["datetime"] == "2026-05-31T12:00:00"
    assert result["decimal"] == "3.50"
    assert result["bytes"] == "YWJj"
    assert result["nonfinite"] == [None, None, None]
    assert result["set"] == ["a", "b"]
    assert result["frozen"] == [1, 2]
    assert result["items"][0] == "1.25"
    assert isinstance(result["items"][1], str)


def test_json_safe_preserves_escaped_unicode_set_order() -> None:
    """Set order remains compatible with the established JSON-safe projection."""

    assert json_safe({"z", "é"}) == ["é", "z"]
    assert sorted({"z", "é"}, key=canonical_json) == ["z", "é"]


def nested(levels: int, container: Any = list) -> Any:
    """A member inside ``levels`` arrays (or tuples)."""

    value: Any = "member"
    for _ in range(levels):
        value = container([value])
    return value


def doubling(levels: int) -> Any:
    """``levels`` arrays, each holding the next twice: 2 ** (levels + 1) - 2 members once expanded."""

    value: Any = "member"
    for _ in range(levels):
        value = [value, value]
    return value


def test_json_depth_counts_the_containers_around_a_member() -> None:
    assert json_bound_violation(nested(MAX_JSON_DEPTH)) is None
    assert json_bound_violation(nested(MAX_JSON_DEPTH + 1)) == f"nests deeper than {MAX_JSON_DEPTH} levels"
    assert json_bound_violation({"a": [{"b": 1}]}, depth=3) is None
    assert json_bound_violation({"a": [{"b": 1}]}, depth=2) == "nests deeper than 2 levels"
    assert json_bound_violation(nested(MAX_JSON_DEPTH + 1, tuple)) == f"nests deeper than {MAX_JSON_DEPTH} levels"


def test_json_members_count_every_reference_and_each_container_is_measured_once() -> None:
    """A shared container counts once per reference, though the walk measures it once.

    The doubling value holds 2 ** 61 members expanded: walking each reference
    would never finish, so this returning proves each container is measured once.
    """

    assert json_bound_violation(doubling(60), members=None) is None
    assert json_bound_violation(doubling(60)) == f"holds more than {MAX_JSON_MEMBERS} members"
    shared = [0] * 10
    assert json_bound_violation([shared] * 9, members=99) is None
    assert json_bound_violation([shared] * 9, members=98) == "holds more than 98 members"
    assert json_bound_violation([0] * MAX_JSON_MEMBERS) is None
    assert json_bound_violation([0] * (MAX_JSON_MEMBERS + 1)) == f"holds more than {MAX_JSON_MEMBERS} members"


def test_a_json_value_that_contains_itself_is_refused_as_too_deep() -> None:
    cycle: list[Any] = []
    cycle.append(cycle)

    assert json_bound_violation(cycle) == f"nests deeper than {MAX_JSON_DEPTH} levels"


def test_json_bounds_are_measured_without_recursion() -> None:
    """With almost no frames left, a value at the bound and one far past it are both measured."""

    values = (nested(MAX_JSON_DEPTH), nested(100_000), doubling(MAX_JSON_DEPTH))
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(len(inspect.stack(0)) + 20)
    try:
        measured = [json_bound_violation(value, members=None) for value in values]
    finally:
        sys.setrecursionlimit(limit)

    assert measured == [None, f"nests deeper than {MAX_JSON_DEPTH} levels", None]


def test_decode_json_refuses_a_document_past_the_document_bound_as_malformed() -> None:
    at_bound = json.dumps(nested(MAX_JSON_DOCUMENT_DEPTH))

    assert decode_json('{"a": [1]}') == {"a": [1]}
    assert decode_json(at_bound) == nested(MAX_JSON_DOCUMENT_DEPTH)
    assert decode_json(at_bound.encode()) == nested(MAX_JSON_DOCUMENT_DEPTH)
    with pytest.raises(json.JSONDecodeError) as refused:
        decode_json(json.dumps({"a": nested(MAX_JSON_DOCUMENT_DEPTH)}))
    assert refused.value.msg == f"JSON nests deeper than {MAX_JSON_DOCUMENT_DEPTH} levels"


def test_the_document_bound_admits_a_value_at_the_value_bound_in_the_deepest_envelope() -> None:
    """A graphql-transport-ws message carrying a nested insert's line field at ``MAX_JSON_DEPTH`` decodes."""

    line = {"object": {"lines": {"data": [{"config": nested(MAX_JSON_DEPTH)}]}}}
    message = {"id": "1", "type": "subscribe", "payload": {"query": "mutation", "variables": line}}

    assert decode_json(json.dumps(message)) == message


def test_decode_json_refuses_a_document_too_deep_for_the_decoders_stack_as_malformed() -> None:
    """On a thread whose stack cannot hold the nesting, the decoder's ``RecursionError`` is malformed JSON.

    CPython 3.14 bounds its decoder by the running thread's own stack, so
    100,000 levels fail inside a 256 KiB thread on every machine, while a
    larger stack may decode them and leave the refusal to the document bound.
    """

    raised: list[BaseException] = []

    def decode() -> None:
        try:
            decode_json("[" * 100_000 + "]" * 100_000)
        except BaseException as error:
            raised.append(error)

    previous = threading.stack_size(256 * 1024)
    try:
        thread = threading.Thread(target=decode)
        thread.start()
    finally:
        threading.stack_size(previous)
    thread.join()

    assert [type(error) for error in raised] == [json.JSONDecodeError]
    assert isinstance(raised[0], json.JSONDecodeError)
    assert raised[0].msg == "JSON nests too deeply to decode"
