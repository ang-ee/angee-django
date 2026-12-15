"""Load Django fixtures under an explicit REBAC system actor."""

from typing import Any

from django.core.management.commands.loaddata import Command as DjangoLoadData
from rebac import system_context


class Command(DjangoLoadData):
    def handle(self, *fixture_labels: str, **options: Any) -> None:
        with system_context(reason="fixtures.load"):
            super().handle(*fixture_labels, **options)
