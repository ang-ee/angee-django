from __future__ import annotations

from django.apps import AppConfig
from django.core import checks

from angee.server.checks import check_public_origin


class ServerConfig(AppConfig):
    default = True
    name = "angee.server"

    def ready(self) -> None:
        checks.register(check_public_origin, checks.Tags.security)
