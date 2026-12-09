"""Settings fragments required by Angee IAM."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from typing import Any, TypedDict

from django.conf import settings as django_settings

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_SERVER_COMMAND_CONTEXT:append": list[str],
        "AUTH_USER_MODEL": str,
        "ANGEE_IAM_INITIAL_GUESTS": list[str],
        "REBAC_UNIVERSAL_ADMIN_ROLE": str,
        "ANGEE_PROFILING_PERMISSION": str,
        "ANGEE_IMPL_CHOICES_ADMISSION": str,
        "MIDDLEWARE:append": list[str],
        "AUTHENTICATION_BACKENDS:append": list[str],
        "SILENCED_SYSTEM_CHECKS:append": list[str],
        "AXES_COOLOFF_TIME": int,
        "AXES_USERNAME_CALLABLE": str,
        "AXES_WHITELIST_CALLABLE": str,
    },
)

SETTINGS: _Settings = {
    "ANGEE_SERVER_COMMAND_CONTEXT:append": ["angee.iam.context.command_context"],
    "AUTH_USER_MODEL": "iam.User",
    # Only these explicitly approved legacy usernames stay guests in the R1 upgrade.
    "ANGEE_IAM_INITIAL_GUESTS": [],
    # IAM owns the platform-admin role used by its schema and bootstrap command.
    "REBAC_UNIVERSAL_ADMIN_ROLE": "angee/role:admin",
    # Only platform admins open the server's request profiling UI.
    "ANGEE_PROFILING_PERMISSION": "angee.iam.permissions.is_platform_admin",
    # Only platform admins read implementation choices beyond a model's own policy (and so repair a
    # record's selector): another intent than profiling, kept in its own setting.
    "ANGEE_IMPL_CHOICES_ADMISSION": "angee.iam.permissions.is_platform_admin",
    "MIDDLEWARE:append": [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "rebac.middleware.ActorMiddleware",
        "angee.iam.middleware.RequesterIdentityMiddleware",
        "angee.iam.middleware.BearerTokenCsrfExemptMiddleware",
        "axes.middleware.AxesMiddleware",
    ],
    "AUTHENTICATION_BACKENDS:append": [
        "axes.backends.AxesStandaloneBackend",
        "angee.iam.auth.ModelBackend",
    ],
    # IAM calls REBAC actions directly and deliberately omits Django's optional
    # has_perm/codename bridge; its absence is not a configuration defect here.
    "SILENCED_SYSTEM_CHECKS:append": ["rebac.W001"],
    # IAM's login throttling policy (django-axes): a lockout lifts after an
    # hour. A success clears nothing, so a client cannot interleave its own
    # sign-ins with guesses; each request makes one attempt (`authenticate_once`).
    "AXES_COOLOFF_TIME": 1,
    # A credential attempt is recorded under the account it names, never an
    # empty username; a genuine but spent credential is not a guess.
    "AXES_USERNAME_CALLABLE": "angee.iam.auth.axes_username",
    "AXES_WHITELIST_CALLABLE": "angee.iam.auth.spent_credential",
}
"""Django settings contributed when IAM is installed."""


def settings(namespace: Mapping[str, Any]) -> dict[str, str]:
    """Isolate local projects' cookies; browsers share localhost cookies across ports.

    Production and explicit cookie names retain their host-defined behavior.
    The project path is stable across process reloads and source workspaces.
    """

    if not namespace.get("DEBUG") or not namespace.get("BASE_DIR"):
        return {}
    suffix = hashlib.blake2s(str(namespace["BASE_DIR"]).encode(), digest_size=6).hexdigest()
    return {
        name: f"angee_{suffix}_{cookie}"
        for name, cookie in (("SESSION_COOKIE_NAME", "session"), ("CSRF_COOKIE_NAME", "csrf"))
        if name not in namespace
    }


def bootstrap_admin_settings() -> dict[str, str | None]:
    """Read explicit bootstrap inputs, preferring Django settings over the environment.

    Empty values fall through to the Angee environment name, then Django's
    createsuperuser name. Defaults belong to the command so provision can tell
    whether a deployment explicitly requested bootstrapping.
    """

    values: dict[str, str | None] = {}
    for field in ("username", "email", "password"):
        setting_name = f"ANGEE_BOOTSTRAP_ADMIN_{field.upper()}"
        value = getattr(django_settings, setting_name, None)
        if value in (None, ""):
            value = os.environ.get(setting_name) or os.environ.get(f"DJANGO_SUPERUSER_{field.upper()}")
        values[field] = str(value) if value not in (None, "") else None
    return values
