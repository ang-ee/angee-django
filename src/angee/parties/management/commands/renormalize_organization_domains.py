"""Key again each organization whose stored domain key is not its domain under the domain-spelling rule."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.management.base import BaseCommand

from angee.parties.management import KeyRepairIncomplete


class Command(BaseCommand):
    """Run the organization domain-key repair; a second run writes nothing."""

    help = (
        "Write again the domain key of each organization whose stored key is not its domain in the one spelling the "
        "domain-spelling rule gives: a row stored before the key existed, a domain a queryset update wrote, or a "
        "changed rule."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        """Dispatch to the Organization manager and report how many organizations it keyed; end non-zero
        (``KeyRepairIncomplete``) when one could not be keyed."""

        del args, options
        repair = apps.get_model("parties", "Organization").objects.renormalize_domains()
        self.stdout.write(self.style.SUCCESS(f"Saved the domain key of {repair.saved} organization(s) again."))
        if repair.failed:
            raise KeyRepairIncomplete(
                f"The domain key of {repair.failed} organization(s) could not be saved; the log has each error, "
                "and the next provision or renormalize_organization_domains run tries them again."
            )
