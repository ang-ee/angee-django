"""HTTP defaults for every project that serves."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from angee.server.origins import public_origin

SETTINGS = {
    "ROOT_URLCONF": "angee.server.urls",
    "ASGI_APPLICATION": "angee.server.asgi.application",
    "ANGEE_PUBLIC_ORIGIN": "",
    "MIDDLEWARE:prepend": ["django.middleware.security.SecurityMiddleware"],
    "MIDDLEWARE:append": [
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csp.ContentSecurityPolicyMiddleware",
    ],
    "ANGEE_WEB_STATEMENT_TIMEOUT": 60,
    # Enabled addons append dotted command-context factories; see ``angee.server.management``.
    "ANGEE_SERVER_COMMAND_CONTEXT": [],
}


def settings(namespace: Mapping[str, Any]) -> dict[str, list[str]]:
    """Trust the configured public origin for CSRF."""

    origin = public_origin(namespace.get("ANGEE_PUBLIC_ORIGIN"), debug=bool(namespace.get("DEBUG", False)))
    if origin and origin not in namespace.get("CSRF_TRUSTED_ORIGINS", ()):
        return {"CSRF_TRUSTED_ORIGINS:append": [origin]}
    return {}
