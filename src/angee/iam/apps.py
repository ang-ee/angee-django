"""Django app config for IAM."""

from __future__ import annotations

from django.apps import AppConfig


class IAMConfig(AppConfig):
    default = True
    name = "angee.iam"
    requires_apps = ("django.contrib.auth",)
