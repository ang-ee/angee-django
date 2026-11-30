"""How an email address is trimmed, and the case its local part compares by, for the owners that key an address.

Two owners store keys computed from these names. A handle's spelling key (``Handle.spelling_key_of`` in parties)
reads both and is versioned (``Handle.NORMALIZATION_VERSION``): a provision repair writes stored keys again when the
version moves. An account's email key (``UserManager.normalize_email`` in iam) reads both and is stored unversioned,
so a change of what either returns needs an iam data step for the stored addresses; the fixed-point test of
:func:`normalize_local_part` over every ``str.lower`` output is there to catch one. The domain is each owner's own:
parties reads it through IDNA 2003, iam lower-cases it. Both names read the interpreter's Unicode data
(``str.isspace``, ``str.lower``): an interpreter upgrade that changes it is a change of the rule, for which parties
bumps its version and iam needs a data step.
"""

from __future__ import annotations

from functools import cache

from django.core.exceptions import ValidationError

ADDRESS_WHITESPACE = "".join(character for character in map(chr, range(128)) if character.isspace())
"""What an email address and its domain are trimmed of at either end: the ASCII characters ``str.isspace`` holds, and
no other.

A non-ASCII space (a no-break space, an ideographic space) is part of the address it pads, on either side of the
``@``, so a value it pads is never the plain address: such a value keys apart from it and is never trimmed onto it.
Whether an owner refuses such a value (:func:`require_unpadded_address`) or keeps it as an address of its own is that
owner's rule.
"""


def require_unpadded_address(value: str, *, key: str) -> None:
    """Refuse ``value`` under ``key`` (code ``invalid``) when, trimmed of :data:`ADDRESS_WHITESPACE`, any whitespace
    still pads it at either end: an owner that will not keep a padded address as one of its own refuses it this way,
    rather than trimming it onto the plain address."""

    trimmed = (value or "").strip(ADDRESS_WHITESPACE)
    if trimmed != trimmed.strip():
        raise ValidationError({key: ValidationError("An email address has no space at either end.", code="invalid")})


@cache
def _kept(character: str) -> bool:
    """Whether a local part keeps ``character`` as typed: non-ASCII, with a lower case that is ASCII or of another
    length."""

    lowered = character.lower()
    return not character.isascii() and (lowered.isascii() or len(lowered) != 1)


def normalize_local_part(local: str) -> str:
    """Return an email address's local part in the one case it compares by: no non-ASCII character may turn into a
    different mailbox's ASCII letter.

    The local part is lower-cased (``JOSÉ@`` and ``josé@``, ``MÜLLER@`` and ``müller@`` are one mailbox each) but for
    a non-ASCII character whose lower case would be ASCII or of another length, which is kept as typed: the Kelvin
    sign (U+212A) would become ``k``, so the Kelvin sign followed by ``ate@`` would be ``kate@``'s, and ``İ``
    (U+0130) would become ``i`` and a combining dot. Each run of characters between kept ones is lower-cased as one
    string, so a letter whose lower case depends on its neighbours reads them within its run: ``ΟΔΟΣ@`` is ``οδος@``,
    with the final sigma ``str.lower`` gives. The kept characters are computed from ``str.lower``, never listed, so a
    later Unicode version moves them with it; a test pins today's two. A sign that lower-cases onto another letter
    outside ASCII still folds (the Angstrom sign onto ``å``, the Ohm sign onto ``ω``). ``lower()``, not
    ``casefold()``: ``Straße@`` and ``STRASSE@`` stay two addresses.

    No kept character is in anything ``str.lower`` returns, so on such a value this is ``str.lower`` itself: a key
    stored as ``str.lower`` gave it is its own key here.
    """

    runs: list[str] = []
    start = 0
    for index, character in enumerate(local):
        if _kept(character):
            runs += (local[start:index].lower(), character)
            start = index + 1
    runs.append(local[start:].lower())
    return "".join(runs)
