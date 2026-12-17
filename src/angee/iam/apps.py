"""Django app config for IAM."""

from __future__ import annotations

from django.apps import AppConfig
from django.core import checks


class IAMConfig(AppConfig):
    default = True
    name = "angee.iam"
    requires_apps = ("axes", "django.contrib.auth", "django.contrib.sessions")

    def ready(self) -> None:
        # base's checks import models, which do not exist yet when Django loads this file.
        from angee.iam.checks import check_account_actions, check_view_as  # noqa: PLC0415

        checks.register(check_account_actions, checks.Tags.security)
        checks.register(check_view_as, checks.Tags.security)
