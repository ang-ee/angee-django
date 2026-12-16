"""The shared full-text expression keeps PostgreSQL's vector input bounded."""

from angee.base.expressions import SEARCH_CONFIG, SEARCH_MAX_BYTES, search_vector


def test_search_vector_bounds_utf8_and_uses_simple() -> None:
    vector = search_vector("\x00a" + "é" * SEARCH_MAX_BYTES)
    assert vector.config.config.value == SEARCH_CONFIG
    bounded = vector.get_source_expressions()[0].value
    assert len(bounded.encode("utf-8")) <= SEARCH_MAX_BYTES
    assert bounded == "a" + "é" * ((SEARCH_MAX_BYTES - 1) // 2)
