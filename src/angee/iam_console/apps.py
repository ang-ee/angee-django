"""Django app config for the IAM admin console."""

from __future__ import annotations

from django.apps import AppConfig


class IAMConsoleConfig(AppConfig):
    default = True
    name = "angee.iam_console"
