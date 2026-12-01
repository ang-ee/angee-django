"""Webform delivery fixtures shared by the host contracts."""

from typing import Any

from django.apps import apps
from rebac import system_context

from angee.iam.testing import create_user


def channel(backend: str = "webform", name: str = "Enquiries") -> Any:
    """A channel of ``backend``, owned by a user made for it."""

    with system_context(reason="webforms messaging tests setup"):
        vendor = apps.get_model("integrate", "Vendor")
        channel_model = apps.get_model("messaging", "Channel")
        vendor.objects.get_or_create(slug=backend, defaults={"display_name": backend.title()})
        return channel_model.objects.create_disconnected(create_user(f"{name}-owner"), name=name, backend_class=backend)
