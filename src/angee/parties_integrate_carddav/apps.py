"""Django config for Angee's CardDAV parties integration."""

from __future__ import annotations

from django.apps import AppConfig


class PartiesIntegrateCarddavConfig(AppConfig):
    """CardDAV's parties integration; its untrusted DAV XML goes through ``angee.integrate.xml``."""

    default = True
    name = "angee.parties_integrate_carddav"
