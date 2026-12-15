"""Ordering, cursor serialization and the page value shared by Django readers."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from json import dumps
from typing import Any

from django.core import signing
from django.core.exceptions import BadRequest, ValidationError
from django.db import models
from django.utils import timezone

MAX_PAGE_SIZE = 100


def clamp_page_size(size: int) -> int:
    return min(MAX_PAGE_SIZE, max(1, int(size)))


def valid_page_size(size: int) -> int:
    if type(size) is not int or not 1 <= size <= MAX_PAGE_SIZE:
        raise BadRequest(f"Page size must be between 1 and {MAX_PAGE_SIZE}.")
    return size


class InvalidKeysetCursor(ValueError):
    """A cursor did not authenticate or its ordering columns do not match."""


def keyset_signer(scope: Sequence[Any], *, salt: str) -> signing.Signer:
    fingerprint = sha256(dumps(scope, sort_keys=True).encode()).hexdigest()
    return signing.Signer(salt=f"{salt}.{fingerprint}")


@dataclass(frozen=True, slots=True)
class KeysetPage[Row]:
    rows: Sequence[Row] | models.QuerySet[Any]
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
    """Descending timestamp and key, with optional Django ordering terms between them."""

    field: str
    tie_breakers: tuple[str, ...] = ()
    key_field: str = "pk"

    def ordering(self, prefix: str = "", *, oldest_first: bool = False) -> tuple[str, ...]:
        terms = (f"-{self.field}", *self.tie_breakers, f"-{self.key_field}")
        return tuple(
            ("-" if term.startswith("-") != oldest_first else "") + prefix + term.removeprefix("-")
            for term in terms
        )

    def position(self, row: models.Model) -> tuple[Any, ...]:
        return tuple(getattr(row, term.removeprefix("-")) for term in self.ordering())

    def _cut(self, position: tuple[Any, ...], prefix: str, *, reverse: bool, inclusive: bool) -> models.Q:
        # In lexicographic order, the first differing column decides the side of a cut.
        equal: dict[str, Any] = {}
        match = models.Q()
        for term, value in zip(self.ordering(prefix, oldest_first=reverse), position, strict=True):
            field = term.removeprefix("-")
            comparison = "lt" if term.startswith("-") else "gt"
            match |= models.Q(**equal, **{f"{field}__{comparison}": value})
            equal[field] = value
        return match | models.Q(**equal) if inclusive else match

    def before(self, position: tuple[Any, ...], *, inclusive: bool = False, prefix: str = "") -> models.Q:
        return self._cut(position, prefix, reverse=False, inclusive=inclusive)

    def after(self, position: tuple[Any, ...], *, prefix: str = "") -> models.Q:
        return self._cut(position, prefix, reverse=True, inclusive=False)

    def sign(self, row: models.Model, signer: signing.Signer) -> str:
        return self.sign_position(self.position(row), signer)

    def sign_position(self, position: tuple[Any, ...], signer: signing.Signer) -> str:
        if len(position) != len(self.ordering()):
            raise InvalidKeysetCursor("Wrong cursor length.")
        timestamp, *rest = position
        return signer.sign_object([timestamp.isoformat(), *map(str, rest)])

    def unsign(self, value: str, signer: signing.Signer, pk_field: models.Field) -> tuple[Any, ...]:
        try:
            parts = signer.unsign_object(value)
            if not isinstance(parts, list) or len(parts) != len(self.ordering()):
                raise ValueError
            timestamp = datetime.fromisoformat(parts[0])
            if timezone.is_naive(timestamp) or not all(isinstance(item, str) for item in parts):
                raise ValueError
            return timestamp, *parts[1:-1], pk_field.to_python(parts[-1])
        except (signing.BadSignature, ValueError, ValidationError, TypeError, OverflowError) as exc:
            raise InvalidKeysetCursor("Invalid cursor for this selection.") from exc
