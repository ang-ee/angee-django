"""Serving system checks, registered by ServerConfig.ready()."""

from __future__ import annotations

from collections.abc import Iterator

from django.apps import apps
from django.conf import settings
from django.core.checks import CheckMessage, Error
from django.urls import URLPattern, URLResolver
from django.urls.resolvers import RegexPattern, RoutePattern

from angee.base.hooks import check_hook
from angee.server.origins import public_origin

type _Route = tuple[tuple[object, ...], ...]

SERVING_TAG = "serving"
"""Checks registered with this tag and ``deploy=True`` run only for the launcher's serving commands, never for build
or data commands such as ``makemigrations``."""


def _routes(pattern: URLPattern | URLResolver, prefix: _Route = ()) -> Iterator[_Route]:
    native = pattern.pattern
    if type(pattern) not in (URLPattern, URLResolver) or type(native) not in (RoutePattern, RegexPattern):
        return
    # Each include matches independently. Preserve native boundaries, anchors,
    # flags and converter identity instead of approximating one combined regex.
    route = prefix + (
        (
            type(native),
            native.regex.pattern,
            native.regex.flags,
            native._is_endpoint,  # type: ignore[union-attr]  # Native attribute omitted by django-stubs.
            tuple((name, id(converter)) for name, converter in native.converters.items()),
        ),
    )
    if isinstance(pattern, URLResolver):
        for child in pattern.url_patterns:
            yield from _routes(child, route)
    else:
        yield route


def check_url_collisions(**kwargs: object) -> list[Error]:
    """Report identical native matching chains across URL contributions.

    Pattern type, regex text/flags, endpoint behavior and converter instances
    must agree at every include boundary, regardless of reverse namespace.
    Differently expressed chains and custom pattern types keep Django's ordered
    resolution without a proof. No converter is executed by this check.
    """

    del kwargs
    # The root URLconf composes only after setup; checks run after setup.
    from angee.server.urls import contributions

    owners: dict[_Route, str] = {}
    errors = []
    # Retain native resolvers throughout the proof so converter IDs stay live.
    for owner, pattern in tuple(contributions()):
        for route in _routes(pattern):
            previous = owners.get(route)
            owners[route] = owner
            if previous is not None:
                errors.append(
                    Error(
                        f"URL pattern chain {tuple(part[1] for part in route)!r} "
                        f"is claimed by {previous} and {owner}",
                        id="angee.server.E001",
                    )
                )
    return errors


def check_profiling(**kwargs: object) -> list[CheckMessage]:
    """Validate django-silk's access hook and refuse silk with ``DEBUG`` off by default.

    Silk stores every recorded request's headers, bodies, responses and SQL in the
    database. ``ANGEE_PROFILING_ALLOW_PRODUCTION`` accepts that only as the boolean
    ``True``; an environment string never counts. Without silk nothing is checked.
    """

    del kwargs
    if not apps.is_installed("silk"):
        return []
    errors = check_hook("ANGEE_PROFILING_PERMISSION")
    if not settings.DEBUG and settings.ANGEE_PROFILING_ALLOW_PRODUCTION is not True:
        errors.append(
            Error(
                "django-silk is installed with DEBUG off: it records every request's headers, "
                "bodies, responses and SQL into the database.",
                hint="Remove 'silk' from INSTALLED_APPS, or set ANGEE_PROFILING_ALLOW_PRODUCTION: true "
                "in settings.yaml to record this deployment's traffic.",
                id="angee.server.E002",
            )
        )
    return errors


def check_public_origin(**kwargs: object) -> list[Error]:
    """Report an invalid ``ANGEE_PUBLIC_ORIGIN`` before it is used for CSRF or links."""

    del kwargs
    value = getattr(settings, "ANGEE_PUBLIC_ORIGIN", "")
    if not value or public_origin(value, debug=settings.DEBUG) is not None:
        return []
    return [
        Error(
            f"ANGEE_PUBLIC_ORIGIN {value!r} is not a valid public origin.",
            hint="Use https://host[:port] (http only with DEBUG), without user info, a wildcard or a path.",
            id="angee.E051",
        )
    ]
