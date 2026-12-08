"""Audit Django fixture loading at its native command boundary."""

from django.core.management.commands.loaddata import Command as LoadDataCommand
from rebac import system_context


class Command(LoadDataCommand):
    """Keep native fixture discovery and transactions inside an explicit loader scope."""

    def handle(self, *fixture_labels, **options):
        with system_context(reason="fixtures.load"):
            return super().handle(*fixture_labels, **options)
