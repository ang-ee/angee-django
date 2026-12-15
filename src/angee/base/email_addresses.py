"""Shared whitespace and mailbox spelling rules for parties and IAM.

Changing either rule requires migrating IAM address keys and advancing the
parties normalization version. Interpreter Unicode data is part of these rules.
"""

from functools import cache

from django.core.exceptions import ValidationError

ADDRESS_WHITESPACE = "".join(chr(code) for code in range(128) if chr(code).isspace())
"""The ASCII whitespace that may be trimmed around an email address or domain."""


def require_unpadded_address(value: str, *, key: str) -> None:
    """Refuse non-ASCII whitespace padding after normal ASCII trimming."""
    address = (value or "").strip(ADDRESS_WHITESPACE)
    if address.strip() != address:
        issue = ValidationError("An email address has no space at either end.", code="invalid")
        raise ValidationError({key: issue})


@cache
def _preserve(character: str) -> bool:
    if character.isascii():
        return False
    lower = character.lower()
    return lower.isascii() or len(lower) != 1


def normalize_local_part(local: str) -> str:
    """Lowercase a mailbox name without folding any non-ASCII letter into ASCII.

    Preserve characters whose lowercase form changes length as well. Lowercase
    complete runs between preserved characters so contextual Unicode casing
    behaves as on a plain string. Domains are the individual owners' concern.
    """
    boundaries = (index for index, character in enumerate(local) if _preserve(character))
    pieces: list[str] = []
    start = 0
    for index in boundaries:
        pieces.extend((local[start:index].lower(), local[index]))
        start = index + 1
    pieces.append(local[start:].lower())
    return "".join(pieces)
