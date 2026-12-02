"""Whole-packet omission accounting is shared across scalar facts and tables."""

from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

from angee.decisions.contracts import DecisionFact
from angee.decisions_messaging import models as decision_mail
from angee.decisions_messaging.models import FactPacket, fact_packet
from angee.messaging_templates.engine import (
    RENDER_BUDGET_EXCEEDED,
    VALUE_ITEMS_LIMIT,
    RefusalSource,
    fit_template_values,
    refusal_item,
)
from angee.provenance.evidence import FactAuthority


def _fact(name: str, value: Any, *, columns: tuple[str, ...] | None = None) -> DecisionFact:
    return DecisionFact(pointer=f"/{name}", label=name, value=value, columns=columns, authority=FactAuthority.SOURCE)


def _values(packet: FactPacket[str]) -> dict[str, Any]:
    return {"packet": packet}


def test_packet_reports_omitted_facts_table_rows_cells_shortened_text_and_extra_evidence() -> None:
    facts = (
        _fact("first", "aaa"),
        _fact("table", [["a", "bbbb"], ["c", "d"], ["e", "f"]], columns=("Name", "Value")),
        _fact("last", "unshown"),
        _fact("tail table", [["g", "h"]], columns=("Name", "Value")),
    )

    def render(values: Mapping[str, Any]) -> None:
        packet = values["packet"]
        if sum(len(table["rows"]) for table in packet.tables) > 3:
            raise refusal_item("Over the native render budget.", RENDER_BUDGET_EXCEEDED, RefusalSource.VALUES)

    packet = fact_packet(facts, ("evidence one", "evidence two"), values=_values, render=render, text_limit=3)["packet"]
    assert [table["caption"] for table in packet.tables] == ["", "ta…"]
    assert packet.tables[-1]["rows"] == [["a", "bb…"], ["c", "d"]]
    assert (packet.omitted_facts, packet.omitted_rows, packet.omitted_cells) == (2, 2, 4)
    assert packet.shortened_cells == 4
    assert packet.supplements == ()
    assert packet.omitted_supplements == 2


def test_thousands_of_facts_cannot_create_thousands_of_render_attempts() -> None:
    facts = tuple(_fact(f"field {index}", "one value") for index in range(10_000))
    attempts = []

    def render(values: Mapping[str, Any]) -> None:
        shown = len(values["packet"].tables[0]["rows"]) if values["packet"].tables else 0
        attempts.append(shown)
        if shown > 20:
            raise refusal_item("Over the native render budget.", RENDER_BUDGET_EXCEEDED, RefusalSource.VALUES)

    packet = fact_packet(facts, (), values=_values, render=render)["packet"]
    assert attempts[0] == VALUE_ITEMS_LIMIT
    assert len(attempts) <= VALUE_ITEMS_LIMIT.bit_length() + 2
    assert len(packet.tables[0]["rows"]) + packet.omitted_facts == len(facts)
    assert len(packet.tables[0]["rows"]) == 20


def test_packet_normalizes_only_rows_within_the_native_item_capacity() -> None:
    facts = (_fact("long", [[str(index)] for index in range(10_000)], columns=("Line",)),)
    normalized = []
    original = DecisionFact.text_rows

    def rows(fact: DecisionFact) -> list[list[str]]:
        normalized.append(len(fact.value))
        return original(fact)

    with patch.object(DecisionFact, "text_rows", rows):
        packet = fact_packet(facts, (), values=_values, render=lambda _values: None)["packet"]
    assert normalized == [VALUE_ITEMS_LIMIT]
    assert packet.omitted_rows == packet.omitted_cells == 10_000 - VALUE_ITEMS_LIMIT


def test_nonmonotonic_template_still_has_a_verified_mandatory_packet() -> None:
    attempts = []

    def render(values: Mapping[str, Any]) -> None:
        size = values["units"]
        attempts.append(size)
        if size not in {0, 6}:
            raise refusal_item("Over the native render budget.", RENDER_BUDGET_EXCEEDED, RefusalSource.VALUES)

    fitted = fit_template_values(render, lambda size: {"units": size}, units=8)
    assert attempts[:2] == [8, 0]
    assert fitted["units"] in {0, 6}


def test_omitted_named_tail_counts_rows_without_normalizing_captions_or_cells() -> None:
    first = _fact("first", [["value"]] * VALUE_ITEMS_LIMIT, columns=("Line",))
    caption = "a very long caption " * 1000
    tail = DecisionFact(
        pointer="/omitted", label=caption, value=[["a", "b"], ["c", "d"]],
        columns=("A", "B"), authority=FactAuthority.SOURCE,
    )
    with (
        patch.object(DecisionFact, "text_rows", autospec=True, side_effect=DecisionFact.text_rows) as text_rows,
        patch.object(decision_mail, "cut", wraps=decision_mail.cut) as cut_text,
    ):
        packet = fact_packet((first, *([tail] * 10_000)), (), values=_values, render=lambda _values: None)["packet"]

    text_rows.assert_called_once_with(first)
    assert all(call.args[0] != caption for call in cut_text.call_args_list)
    assert (packet.omitted_facts, packet.omitted_rows, packet.omitted_cells) == (10_000, 20_000, 40_000)
