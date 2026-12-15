"""Canonical public origin for links and CSRF trust."""

from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import URLValidator

from angee.base.exceptions import DomainError


class PublicOriginUnavailable(DomainError, ImproperlyConfigured):
    code = "PUBLIC_ORIGIN_UNAVAILABLE"


def public_origin(value: object, *, debug: bool) -> str | None:
    """Accept a bare HTTPS origin. Development may use plain HTTP."""
    if not isinstance(value, str):
        return None
    origin = value.strip().removesuffix("/")
    if any(char in origin for char in "@*?#\\") or origin.endswith(":"):
        return None
    try:
        URLValidator(schemes=["https", "http"] if debug else ["https"])(origin)
        url = urlsplit(origin)
        if url.hostname and not url.path and url.port != 0:
            return url.geturl()
    except (ValidationError, ValueError):
        pass
    return None


def configured_public_origin() -> str:
    origin = public_origin(getattr(settings, "ANGEE_PUBLIC_ORIGIN", None), debug=settings.DEBUG)
    if origin is None:
        raise PublicOriginUnavailable
    return origin
