"""Default deployment and REBAC settings contributed by the foundation."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from angee.base.conf import sqlite_connection_options
from angee.base.origins import public_origin
from angee.base.paths import resolve_path

_Settings = TypedDict(
    "_Settings",
    {
        "COMPOSE_INTEGRATIONS:append": list[str],
        "COMPOSE_FINGERPRINT_GLOBS:append": list[str],
        "COMPOSE_EXTERNAL_ARTIFACT_ROOTS:append": list[str],
        "ANGEE_PROJECT_YAML_SETTINGS": frozenset[str],
        "DEBUG": bool,
        "USE_TZ": bool,
        "DEFAULT_AUTO_FIELD": str,
        "STATIC_URL": str,
        "MEDIA_URL": str,
        "ANGEE_REBAC_FORCE_OVERWRITE": bool,
        "ANGEE_MERGE_GUARDS": list[str],
        "REBAC_LOCAL_BACKEND_STORAGE": str,
        "REBAC_STRICT_MODE": bool,
        "REBAC_LINT_BARE_PREFETCH": bool,
        "REBAC_FIELD_READ_MODE": str,
        "REBAC_DISPLAY_FIELDS": str,
        "REBAC_ALLOW_SUDO": bool,
        "REBAC_SUPERUSER_BYPASS": bool,
        "ANGEE_PUBLIC_ORIGIN": str,
    },
)

SETTINGS: _Settings = {
    "COMPOSE_INTEGRATIONS:append": ["angee.base.build.PermissionIntegration"],
    "COMPOSE_FINGERPRINT_GLOBS:append": ["pyproject.toml", "**/*.zed"],
    "COMPOSE_EXTERNAL_ARTIFACT_ROOTS:append": ["permissions"],
    "ANGEE_PROJECT_YAML_SETTINGS": frozenset(),
    "DEBUG": False,
    "USE_TZ": True,
    "DEFAULT_AUTO_FIELD": "django.db.models.BigAutoField",
    "STATIC_URL": "/static/",
    "MEDIA_URL": "/media/",
    "ANGEE_REBAC_FORCE_OVERWRITE": False,
    "ANGEE_MERGE_GUARDS": [],
    "REBAC_LOCAL_BACKEND_STORAGE": "denormalized",
    "REBAC_STRICT_MODE": True,
    "REBAC_LINT_BARE_PREFETCH": False,
    "REBAC_FIELD_READ_MODE": "redact",
    "REBAC_DISPLAY_FIELDS": "fallback",
    "REBAC_ALLOW_SUDO": True,
    "REBAC_SUPERUSER_BYPASS": False,
    "ANGEE_PUBLIC_ORIGIN": "",
}

_DerivedSettings = TypedDict(
    "_DerivedSettings",
    {
        "REBAC_DEPTH_LIMIT": int,
        "ALLOWED_HOSTS": list[str],
        "ANGEE_DATA_DIR": Path,
        "STATIC_ROOT": Path,
        "MEDIA_ROOT": Path,
        "DATABASES": dict[str, Any],
        "CSRF_TRUSTED_ORIGINS:append": NotRequired[list[str]],
    },
)


def settings(namespace: Mapping[str, Any]) -> _DerivedSettings:
    """Derive file locations and defaults for the selected database and browser origin."""

    data = resolve_path(namespace.get("ANGEE_DATA_DIR", Path(namespace["BASE_DIR"]) / ".angee" / "data"))
    authored_databases = namespace.get("DATABASES")
    databases = authored_databases if authored_databases is not None else {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": data / "db.sqlite3",
            "OPTIONS": sqlite_connection_options(),
        },
    }
    sqlite = databases.get("default", {}).get("ENGINE") == "django.db.backends.sqlite3"
    debug = bool(namespace.get("DEBUG"))
    defaults: _DerivedSettings = {
        "ANGEE_DATA_DIR": data,
        "STATIC_ROOT": resolve_path(namespace.get("STATIC_ROOT", data / "static")),
        "MEDIA_ROOT": resolve_path(namespace.get("MEDIA_ROOT", data / "media")),
        "DATABASES": databases,
        "ALLOWED_HOSTS": namespace.get("ALLOWED_HOSTS", ["*"] if debug else []),
        "REBAC_DEPTH_LIMIT": int(namespace.get("REBAC_DEPTH_LIMIT", 8 if sqlite else 16)),
    }
    origin = public_origin(namespace.get("ANGEE_PUBLIC_ORIGIN"), debug=debug)
    if origin is not None and origin not in namespace.get("CSRF_TRUSTED_ORIGINS", ()):
        defaults["CSRF_TRUSTED_ORIGINS:append"] = [origin]
    return defaults
