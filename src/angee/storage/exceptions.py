"""Upload-flow refusals that callers catch by name; other refusals use Django's own types.

Raised by the file creation factory and byte-flow methods
(``File.objects.draft``, ``File.receive_bytes`` / ``File.finalize``). The proxy
view picks each one's HTTP status; GraphQL maps them like any other refusal.
"""

from __future__ import annotations

from django.core.exceptions import ValidationError

from angee.base.exceptions import DomainError

# One answer for missing, unreadable, or untyped attachment records, so a refusal never reveals which.
RECORD_DENIED = "Record is unavailable or access is denied."


class UploadConflict(DomainError):
    """The upload contradicts state that can change (read-only or archived drive, dedup race, bad bytes, replay).

    Not a ``ValidationError``: the same upload can pass once the state changes, so a sync retries it.
    Bytes that already sit in someone's personal files never pass, so that refusal is a ``ValidationError``.
    """

    code = "UPLOAD_CONFLICT"


class ExternalDuplicate(UploadConflict):
    """An external path repeats content already indexed in the same drive."""


class UploadTooLarge(ValidationError):
    """The proxied body exceeds the configured byte cap."""


class UploadTypeRefused(ValidationError):
    """The content is not a type the verb accepts (an image verb refusing a non-image)."""
