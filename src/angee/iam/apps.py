"""Django app config for IAM."""

from __future__ import annotations

from django.apps import AppConfig
from django.core import checks

from angee.iam.checks import check_account_actions


class IAMConfig(AppConfig):
    default = True
    name = "angee.iam"
    requires_apps = ("axes", "django.contrib.auth", "django.contrib.sessions")

    def ready(self) -> None:
        checks.register(check_account_actions, checks.Tags.security)
