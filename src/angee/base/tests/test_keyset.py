"""Keyset paging works on any model, without public IDs or domain-specific fields."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from django.core import signing
from django.core.exceptions import BadRequest
from django.db import models
from rebac import SubjectRef

from angee.base.pagination import (
    MAX_PAGE_SIZE,
    InvalidKeysetCursor,
    KeysetOrder,
    KeysetQuerySet,
    clamp_page_size,
    valid_page_size,
)
from angee.base.querysets import AngeeQuerySet

from .models import PagedThing


class PagedQuerySet(AngeeQuerySet[PagedThing], KeysetQuerySet[PagedThing]):
    """Opt in using an ordinary model without domain-specific paging fields."""


@pytest.mark.django_db
def test_keys_traverse_ties_and_keep_deleted_cuts() -> None:
    """Any model pages through the same bounded window."""

    rows = [PagedThing._base_manager.create(name=str(index)) for index in range(5)]
    PagedThing._base_manager.update(created_at=datetime(2026, 1, 1, tzinfo=UTC))
    queryset = PagedQuerySet(model=PagedThing).with_actor(SubjectRef.of("iam/user", "reader"))
    order = KeysetOrder("created_at")
    options = {"order": order, "cursor_scope": ("things",), "limit": 2}
    first = queryset.keyset_page(**options)
    assert list(first.rows) == list(reversed(rows[-2:]))
    second = queryset.keyset_page(before_cursor=first.older_cursor, **options)
    assert list(second.rows) == list(reversed(rows[1:3]))
    newer = queryset.keyset_page(after_cursor=second.newer_cursor, **options)
    assert list(newer.rows) == list(first.rows)

    # A deleted anchor is still a cut; absence must not discard older history.
    PagedThing._base_manager.filter(pk__in=[row.pk for row in rows[-2:]]).delete()
    empty = queryset.keyset_page(through_cursor=first.older_cursor, **options)
    assert list(empty.rows) == []
    assert empty.count == 3
    assert empty.has_more_in_window is False
    assert empty.has_older_than_through is True
    assert list(queryset.keyset_page(before_cursor=first.older_cursor, **options).rows) == list(
        reversed(rows[1:3])
    )
    with pytest.raises(InvalidKeysetCursor):
        queryset.keyset_page(order=order, cursor_scope=("other",), before_cursor=first.older_cursor)
    with pytest.raises(InvalidKeysetCursor):
        queryset.with_actor(SubjectRef.of("iam/user", "other")).keyset_page(
            before_cursor=first.older_cursor, **options
        )


def test_cursor_decoding_uses_native_primary_key_type() -> None:
    """A UUID key round-trips without a public-ID decoder."""

    signer = signing.Signer(salt="keyset-test")
    at = datetime(2026, 1, 1, tzinfo=UTC)
    pk = UUID("12345678-1234-5678-1234-567812345678")
    cursor = signer.sign_object([at.isoformat(), str(pk)])
    assert KeysetOrder("created_at").unsign(cursor, signer, models.UUIDField()) == (at, pk)


@pytest.mark.parametrize("value", [[], ["2026-01-01", "42"], ["invalid", "42"], ["2026-01-01T00:00:00+00:00", "bad"]])
def test_malformed_signed_cuts_have_one_error_contract(value: object) -> None:
    """Invalid UUIDs and dates fail as cursor errors, without leaking field errors."""

    signer = signing.Signer(salt="keyset-test")
    with pytest.raises(InvalidKeysetCursor):
        KeysetOrder("created_at").unsign(signer.sign_object(value), signer, models.UUIDField())


def test_a_declared_key_field_ends_the_cut_and_the_position() -> None:
    """A composed relation without the model's primary key names its own key column."""

    at = datetime(2026, 1, 1, tzinfo=UTC)
    native, composed = KeysetOrder("created_at"), KeysetOrder("_at", tie_breakers=("_kind",), key_field="_key")
    assert str(native.before((at, 7))) == str(models.Q(pk__in=[]) | models.Q(created_at__lt=at)
                                              | models.Q(created_at=at, pk__lt=7))
    assert str(composed.before((at, "a", 7))) == str(
        models.Q(_key__in=[]) | models.Q(_at__lt=at) | models.Q(_at=at, _kind__gt="a")
        | models.Q(_at=at, _kind="a", _key__lt=7)
    )

    class Row:
        _at, _kind, _key = at, "a", 7

    assert composed.position(Row()) == (at, "a", 7)


def test_one_declaration_orders_newest_or_oldest_first() -> None:
    """Every stage reads its direction from the declared ordering, tie breakers included."""

    composed = KeysetOrder("_at", tie_breakers=("_kind",), key_field="_key")
    assert composed.ordering() == ("-_at", "_kind", "-_key")
    assert composed.ordering(oldest_first=True) == ("_at", "-_kind", "_key")
    assert KeysetOrder("created_at").ordering("u_", oldest_first=True) == ("u_created_at", "u_pk")


def test_one_page_bound_clamps_first_pages_and_refuses_explicit_sizes() -> None:
    """A first page clamps into the bound; an explicit size outside it is the client's error."""

    sizes = (0, MAX_PAGE_SIZE, MAX_PAGE_SIZE + 1)
    assert [clamp_page_size(size) for size in sizes] == [1, MAX_PAGE_SIZE, MAX_PAGE_SIZE]
    assert valid_page_size(1) == 1 and valid_page_size(MAX_PAGE_SIZE) == MAX_PAGE_SIZE
    for size in (0, MAX_PAGE_SIZE + 1):
        with pytest.raises(BadRequest) as refused:
            valid_page_size(size)
        assert str(refused.value) == f"Page size must be between 1 and {MAX_PAGE_SIZE}."
