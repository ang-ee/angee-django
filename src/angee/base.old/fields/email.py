"""Django email fields and the spelling rules shared by address consumers."""

from __future__ import annotations

from collections.abc import Sequence
from functools import cache
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models


class EmailField(models.EmailField):
    """Email storage with Angee's explicit address normalization methods.

    IAM stores the normalized address as its account key. Parties shares the
    trim and local-part rules for its versioned handle keys and owns its domain
    normalization. A change to either shared rule can require re-keying stored
    values, including when the interpreter's Unicode data changes.
    """

    _ASCII_WHITESPACE = "".join(character for character in map(chr, range(128)) if character.isspace())

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        """Keep Django's historical field definition for identical storage and ORM behavior."""

        name, _, args, kwargs = super().deconstruct()
        return name, "django.db.models.EmailField", args, kwargs

    @classmethod
    def trim(cls, value: str | None) -> str:
        """Trim ASCII whitespace so a non-ASCII space stays part of the address."""

        return (value or "").strip(cls._ASCII_WHITESPACE)

    @classmethod
    def require_unpadded_address(cls, value: str, *, key: str) -> None:
        """Refuse whitespace that still pads an address after ASCII trimming."""

        trimmed = cls.trim(value)
        if trimmed != trimmed.strip():
            raise ValidationError({key: ValidationError("An email address has no space at either end.", code="invalid")})

    @staticmethod
    @cache
    def _kept(character: str) -> bool:
        """Keep a non-ASCII character whose lowercase is ASCII or changes length."""

        lowered = character.lower()
        return not character.isascii() and (lowered.isascii() or len(lowered) != 1)

    @classmethod
    def normalize_local_part(cls, local: str) -> str:
        """Lowercase a mailbox name while keeping characters such as ``K`` and ``İ``.

        Keep lowercase expansions and Unicode-to-ASCII changes from collapsing
        distinct mailboxes. Lowercase each run between preserved characters as
        a string so context-sensitive casing, such as Greek final sigma, applies.
        All values previously stored using ``str.lower()`` keep their keys.
        """

        runs: list[str] = []
        start = 0
        for index, character in enumerate(local):
            if cls._kept(character):
                runs += (local[start:index].lower(), character)
                start = index + 1
        runs.append(local[start:].lower())
        return "".join(runs)

    @classmethod
    def normalize(cls, value: str | None) -> str:
        """Return the comparison key with a lowercased domain and no IDNA conversion."""

        address = cls.trim(value)
        local, at, domain = address.rpartition("@")
        return f"{cls.normalize_local_part(local)}@{domain.lower()}" if at else cls.normalize_local_part(address)
