"""The page bound and signed timestamp/primary-key cuts for Django querysets."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.core import signing
from django.core.exceptions import BadRequest, ValidationError
from django.db import models
from django.utils import timezone
from rebac import current_actor
from rebac.managers import RebacQuerySet

MAX_PAGE_SIZE = 100
"""Largest page one read returns, records or group headers alike; refine's ``MAX_PAGE_SIZE`` mirrors it.

A read that returns its first rows clamps the size it is asked for through
:func:`clamp_page_size`. A read whose client pages by an explicit size (offset
pages, a group's declared page) refuses a size outside ``1..MAX_PAGE_SIZE`` through
:func:`valid_page_size`, since clamping would move every later page.
"""


def clamp_page_size(size: int) -> int:
    """Return ``size`` clamped into ``1..MAX_PAGE_SIZE`` for a read that returns its first page."""

    return max(1, min(int(size), MAX_PAGE_SIZE))


def valid_page_size(size: int) -> int:
    """Return an admissible page size or raise Django's ``BadRequest``."""

    if not 1 <= size <= MAX_PAGE_SIZE:
        raise BadRequest(f"Page size must be between 1 and {MAX_PAGE_SIZE}.")
    return size


class InvalidKeysetCursor(ValueError):
    """A cursor cannot be decoded in the current query's signing scope."""


def keyset_signer(scope: Sequence[Any], *, salt: str) -> signing.Signer:
    """Bind Django's native signature to the caller's effective query identity."""

    fingerprint = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    return signing.Signer(salt=f"{salt}.{fingerprint}")


@dataclass(frozen=True, slots=True)
class KeysetPage[Row]:
    """Authorized rows and stable cuts, independent of a domain or transport."""

    rows: Iterable[Row]
    count: int
    older_cursor: str | None
    newer_cursor: str | None
    has_older: bool
    has_newer: bool
    has_more_in_window: bool
    has_older_than_through: bool
    has_newer_than_before: bool


@dataclass(frozen=True, slots=True)
class KeysetOrder:
    """A non-null timestamp expression followed by a native key, newest first.

    The caller owns the timestamp annotation and readable queryset. These native
    Q expressions also work with Django querysets that do not inherit Angee.
    """

    field: str
    tie_breakers: tuple[str, ...] = ()
    """Native Django ordering terms between timestamp-desc and key-desc."""
    key_field: str = "pk"
    """The final key: the model's primary key, or a composed relation's key column."""

    def _columns(self, prefix: str) -> tuple[tuple[str, bool], ...]:
        """Each ordering column named under ``prefix``, and whether it sorts descending."""

        return (
            (f"{prefix}{self.field}", True),
            *((f"{prefix}{term.removeprefix('-')}", term.startswith("-")) for term in self.tie_breakers),
            (f"{prefix}{self.key_field}", True),
        )

    def _cut(
        self, position: tuple[Any, ...], *, older: bool, inclusive: bool = False, prefix: str = "",
    ) -> models.Q:
        columns = self._columns(prefix)
        if len(position) != len(columns):
            raise ValueError("Cursor does not match its declared keyset ordering.")
        predicate = models.Q(**{f"{prefix}{self.key_field}__in": []})
        equal: dict[str, Any] = {}
        for (name, descending), value in zip(columns, position, strict=True):
            comparison = "lt" if descending == older else "gt"
            predicate |= models.Q(**equal, **{f"{name}__{comparison}": value})
            equal[name] = value
        return predicate | models.Q(**equal) if inclusive else predicate

    def before(self, position: tuple[Any, ...], *, inclusive: bool = False, prefix: str = "") -> models.Q:
        """Select the older side, respecting each native tie-break direction."""

        return self._cut(position, older=True, inclusive=inclusive, prefix=prefix)

    def after(self, position: tuple[Any, ...], *, prefix: str = "") -> models.Q:
        """Select the newer side of this same total ordering."""

        return self._cut(position, older=False, prefix=prefix)

    def ordering(self, prefix: str = "", *, oldest_first: bool = False) -> tuple[str, ...]:
        """The native ``order_by`` terms of this total ordering, newest first unless ``oldest_first``.

        ``prefix`` names the columns as a projection that prefixes them does (a
        union's result columns), so one declaration orders and cuts every stage.
        """

        return tuple(
            f"-{name}" if descending != oldest_first else name for name, descending in self._columns(prefix)
        )

    def position(self, row: models.Model) -> tuple[Any, ...]:
        """Read the exact tuple declared by the caller's SQL ordering."""

        return (
            getattr(row, self.field),
            *(getattr(row, term.removeprefix("-")) for term in self.tie_breakers),
            getattr(row, self.key_field),
        )

    def sign_position(self, position: tuple[Any, ...], signer: signing.Signer) -> str:
        """Sign stored tuple values so a deleted or moved anchor remains usable."""

        if len(position) != len(self.tie_breakers) + 2:
            raise ValueError("Cursor does not match its declared keyset ordering.")
        at, *remaining = position
        return signer.sign_object([at.isoformat(), *(str(value) for value in remaining)])

    def sign(self, row: models.Model, signer: signing.Signer) -> str:
        """Sign this row through the same tuple codec used by heterogeneous readers."""

        return self.sign_position(self.position(row), signer)

    def unsign(self, value: str, signer: signing.Signer, pk_field: models.Field) -> tuple[Any, ...]:
        """Validate the native signature and let the owning field decode its key."""

        try:
            payload = signer.unsign_object(value)
            if (
                not isinstance(payload, list)
                or len(payload) != len(self.tie_breakers) + 2
                or not all(isinstance(part, str) for part in payload)
            ):
                raise ValueError("Cursor does not match its declared keyset ordering.")
            at, *ties, pk = payload
            timestamp = datetime.fromisoformat(at)
            if timezone.is_naive(timestamp):
                raise ValueError("Cursor timestamp must be timezone-aware.")
            return timestamp, *ties, pk_field.to_python(pk)
        except (signing.BadSignature, ValidationError, ValueError, TypeError) as error:
            raise InvalidKeysetCursor("Invalid keyset cursor for this scope.") from error


class KeysetQuerySet[Row: models.Model](RebacQuerySet[Row]):
    """Page an actor-scoped selection using the same order for queries and signed cuts."""

    def keyset_page(
        self,
        *,
        order: KeysetOrder,
        cursor_scope: tuple[Any, ...],
        cursor_salt: str = "angee.keyset.v1",
        before_cursor: str | None = None,
        after_cursor: str | None = None,
        through_cursor: str | None = None,
        around: models.Model | None = None,
        limit: int = 50,
    ) -> KeysetPage[Row]:
        """Page this authorized queryset using signed, stable timestamp/PK cuts.

        The caller supplies a prepared, scoped queryset and canonical effective
        query identity in ``cursor_scope`` (root, filters and any variable order).
        Database, model and actor are always included. The salt versions the
        ordering contract. Cuts authorize nothing: each call reevaluates the
        readable queryset, including rows whose anchor was deleted or moved.

        ``before`` is exclusive; ``through`` is an inclusive fixed lower cut.
        ``after`` discovers the nearest newer page and cannot combine with either.
        Return rows newest-first and distinguish an exhausted fixed window from
        history below that window, even when the window is now empty.
        """

        if after_cursor is not None and (before_cursor is not None or through_cursor is not None):
            raise ValueError("after_cursor cannot combine with before_cursor or through_cursor.")
        limit = max(1, min(int(limit), 200))
        actor = self.actor() or current_actor()
        signer = keyset_signer(
            [self.db, self.model._meta.label_lower, *cursor_scope, str(actor)], salt=cursor_salt,
        )
        cursor = before_cursor if before_cursor is not None else after_cursor
        anchor = order.unsign(cursor, signer, self.model._meta.pk) if cursor is not None else None
        lower = order.unsign(through_cursor, signer, self.model._meta.pk) if through_cursor is not None else None
        count = self.count()
        window = self
        if anchor is not None:
            window = window.filter(order.before(anchor) if before_cursor is not None else order.after(anchor))
        if lower is not None:
            window = window.exclude(order.before(lower))
        if around is not None and before_cursor is None and after_cursor is None:
            # Bound the first window around an already authorized record. The
            # domain resolves a message/date; this owner only handles tuple order.
            oldest_first = order.ordering(oldest_first=True)
            newer = list(self.filter(order.after(order.position(around))).order_by(*oldest_first)[: limit // 2])
            upper = order.position(newer[-1] if newer else around)
            window = window.exclude(order.after(upper))
        ascending = after_cursor is not None
        selected = list(window.order_by(*order.ordering(oldest_first=ascending))[: limit + 1])
        has_more = len(selected) > limit
        rows = selected[:limit]
        if ascending:
            rows.reverse()
        below = self.filter(order.before(lower)).exists() if lower is not None else False
        if not rows:
            return KeysetPage(
                rows=[],
                count=count,
                older_cursor=None,
                newer_cursor=None,
                has_older=False,
                has_newer=False,
                has_more_in_window=False,
                has_older_than_through=below,
                has_newer_than_before=self.filter(order.after(anchor)).exists() if anchor is not None else False,
            )
        # Re-fetch the bounded identities through the original queryset so callers
        # retain a composable queryset instead of inheriting this method's probe list.
        return KeysetPage(
            rows=self.filter(pk__in=[row.pk for row in rows]).order_by(*order.ordering()),
            count=count,
            older_cursor=order.sign(rows[-1], signer),
            newer_cursor=order.sign(rows[0], signer),
            has_older=self.filter(order.before(order.position(rows[-1]))).exists(),
            has_newer=self.filter(order.after(order.position(rows[0]))).exists(),
            has_more_in_window=has_more,
            has_older_than_through=below,
            has_newer_than_before=self.filter(order.after(anchor)).exists() if anchor is not None else False,
        )
