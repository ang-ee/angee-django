"""HTTP defaults for every project that serves."""

from __future__ import annotations

SETTINGS = {
    "ROOT_URLCONF": "angee.server.urls",
    "ASGI_APPLICATION": "angee.server.asgi.application",
    "MIDDLEWARE:prepend": ["django.middleware.security.SecurityMiddleware"],
    "MIDDLEWARE:append": [
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csp.ContentSecurityPolicyMiddleware",
    ],
    # Enabled addons append dotted command-context factories; see ``angee.server.management``.
    "ANGEE_SERVER_COMMAND_CONTEXT": [],
}

