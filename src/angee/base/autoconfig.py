"""Settings the model foundation contributes to every composed project."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

SETTINGS = {
    "COMPOSE_FINGERPRINT_GLOBS:append": ["pyproject.toml", "**/*.zed"],
    "DEBUG": False,
    "STATIC_URL": "/static/",
    "MEDIA_URL": "/media/",
    "ANGEE_REBAC_FORCE_OVERWRITE": False,
    "ANGEE_MERGE_GUARDS": [],
    # Operator fixes for stored implementation keys nothing registers (angee.E052), by registry
    # setting and key; an addon that stops providing a key adds "ANGEE_IMPL_KEY_REMEDIES.<SETTING>.<key>".
    "ANGEE_IMPL_KEY_REMEDIES": {},
    "REBAC_LINT_BARE_PREFETCH": False,
    "REBAC_FIELD_READ_MODE": "redact",
    "REBAC_DISPLAY_FIELDS": "fallback",
    "USE_TZ": True,
    "DEFAULT_AUTO_FIELD": "django.db.models.BigAutoField",
    # A queryset with no actor raises instead of returning every row.
    "REBAC_STRICT_MODE": True,
    # Administrator reach is a relation in the schema, never a flag on the user.
    "REBAC_SUPERUSER_BYPASS": False,
}


def settings(namespace: Mapping[str, Any]) -> dict[str, Any]:
    """Derive local storage and traversal defaults from the selected database."""
    data = Path(namespace.get("ANGEE_DATA_DIR", Path(namespace["BASE_DIR"]) / ".angee" / "data")).expanduser().resolve()
    databases = namespace.get("DATABASES", {
        "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": data / "db.sqlite3"},
    })
    sqlite = databases.get("default", {}).get("ENGINE") == "django.db.backends.sqlite3"
    return {
        "ALLOWED_HOSTS": namespace.get("ALLOWED_HOSTS", ["*"] if namespace.get("DEBUG") else []),
        "ANGEE_DATA_DIR": data,
        "STATIC_ROOT": namespace.get("STATIC_ROOT", data / "static"),
        "MEDIA_ROOT": namespace.get("MEDIA_ROOT", data / "media"),
        "DATABASES": databases,
        "REBAC_DEPTH_LIMIT": namespace.get("REBAC_DEPTH_LIMIT", 8 if sqlite else 16),
    }
