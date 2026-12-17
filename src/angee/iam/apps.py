"""Django configuration for Angee identity."""

from __future__ import annotations

from django.apps import AppConfig


class IAMConfig(AppConfig):
    """The identity app: it owns the user table and the sign-in API."""

    default = True
    name = "angee.iam"
    requires_apps = ("django.contrib.auth", "django.contrib.sessions")
