"""Django app config for IAM."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from django.apps import AppConfig
from django.contrib.auth import get_user_model
from django.core import checks
from rebac import system_context

if TYPE_CHECKING:
    from django_compose.provision import ProvisionContext


class IAMConfig(AppConfig):
    default = True
    name = "angee.iam"
    requires_apps = ("axes", "django.contrib.auth", "django.contrib.sessions")

    def ready(self) -> None:
        # base's checks import models, which do not exist yet when Django loads this file.
        from angee.iam.checks import check_account_actions, check_view_as  # noqa: PLC0415

        checks.register(check_account_actions, checks.Tags.security)
        checks.register(check_view_as, checks.Tags.security)

    def compose_provision(self, context: ProvisionContext) -> None:
        """Create the first admin from Django's DJANGO_SUPERUSER_* variables, only while the site has none."""
        with system_context(reason="iam.first_admin"):
            if "DJANGO_SUPERUSER_USERNAME" in os.environ and not get_user_model().objects.has_admin():
                context.call("createsuperuser", interactive=False)
