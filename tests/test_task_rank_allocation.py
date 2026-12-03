"""The base rank field allocates strict numeric gaps."""

from __future__ import annotations

import math

import pytest

from angee.base.fields.ordering import FractionalRankExhausted, FractionalRankField


@pytest.mark.parametrize(("previous", "following", "expected"), [
    (None, None, 1024.0), (None, 1024.0, 0.0),
    (1024.0, 2048.0, 1536.0), (2048.0, None, 3072.0),
    (-1e308, 1e308, 0.0),
])
def test_persisted_rank_gap_allocation(previous, following, expected):
    """The numeric owner allocates strict gaps without overflowing endpoints."""

    assert FractionalRankField.get_rank_between(previous, following) == expected


def test_persisted_rank_gap_exhaustion_refuses_instead_of_reusing_a_neighbor():
    """Adjacent binary64 endpoints cannot silently turn a move into a collision."""

    with pytest.raises(FractionalRankExhausted):
        FractionalRankField.get_rank_between(1.0, math.nextafter(1.0, math.inf))


@pytest.mark.parametrize("previous,following", [(2, 1), (1, 1)])
def test_reversed_rank_neighbors_are_invalid_instead_of_exhausted(previous, following):
    with pytest.raises(ValueError) as error:
        FractionalRankField.get_rank_between(previous, following)
    assert not isinstance(error.value, FractionalRankExhausted)
