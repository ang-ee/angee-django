"""Claim each channel's configured account addresses as its owner's own."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    """Run the channel address repair; a second run claims nothing new."""

    help = (
        "Mark the addresses each channel's account signs in and is configured to send as "
        "as controlled by the channel's owner (HandleManager.claim_control); "
        "an address someone else holds is left for review. Disconnected channels claim nothing."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        """Dispatch to the Channel manager and report what it claimed."""

        del args, options
        controlled, contested = apps.get_model("messaging", "Channel").objects.claim_own_addresses()
        self.stdout.write(
            self.style.SUCCESS(
                f"{controlled} channel address(es) controlled by their channel's owner; "
                f"{contested} held by someone else, left for review."
            )
        )
