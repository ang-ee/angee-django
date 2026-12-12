"""Rebuild the stored checklist states from the recorded results."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError, CommandParser


class Command(BaseCommand):
    """Assess the stored checklist states again from the results; a second run writes nothing."""

    help = (
        "Assess again, from the recorded results and at each record's current content token, the stored checklist "
        "state of every record whose model keeps one. By default only the states that are behind: a record with "
        "results and no state, a state under another declaration, and a state with no results or no model keeping "
        "it. Runs on every provision."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Accept a full rebuild and a read-only check."""

        parser.add_argument(
            "--all", action="store_true", dest="everything",
            help="Assess every stored state again, not only those behind.",
        )
        parser.add_argument(
            "--check", action="store_true",
            help="Write nothing; name each state that differs from the results now and end non-zero if any does. "
            "A state whose refresh has not reached a change of its record yet differs too.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Dispatch to ``ChecklistStateManager.rebuild`` and report what it wrote, deleted or found different."""

        del args
        rebuild = apps.get_model("checklists", "ChecklistState").objects.rebuild(
            everything=options["everything"], check=options["check"],
        )
        if options["check"]:
            if rebuild.differing:
                for state in rebuild.differing:
                    self.stderr.write(f"Differs from its results: {state}")
                raise CommandError(f"{len(rebuild.differing)} stored checklist state(s) differ from their results.")
            self.stdout.write(self.style.SUCCESS("Every stored checklist state matches its results."))
            return
        self.stdout.write(self.style.SUCCESS(
            f"Assessed {rebuild.written} checklist state(s) again and deleted {rebuild.deleted}."
        ))
