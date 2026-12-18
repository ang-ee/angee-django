"""Serving system checks, registered by ServerConfig.ready()."""

from __future__ import annotations

from django.conf import settings
from django.core.checks import Error

from angee.server.origins import public_origin


def check_public_origin(**kwargs: object) -> list[Error]:
    """Report an invalid ``ANGEE_PUBLIC_ORIGIN`` before it is used for CSRF or links."""

    del kwargs
    value = settings.ANGEE_PUBLIC_ORIGIN
    if not value or public_origin(value, debug=settings.DEBUG) is not None:
        return []
    return [
        Error(
            f"ANGEE_PUBLIC_ORIGIN {value!r} is not a valid public origin.",
            hint="Use https://host[:port] (http only with DEBUG), without user info, a wildcard or a path.",
            id="angee.E051",
        )
    ]
