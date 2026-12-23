"""Withdraw workflows' published versions, as a trusted operator."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from rebac import system_context

from angee.base.exceptions import exception_text


class Command(BaseCommand):
    """Unpublish the named workflows together; one already unpublished is left as it is."""

    help = (
        "Withdraw the published version of each workflow named by key, so it cannot start, and disable its "
        "triggers, keeping its draft, versions, runs and history; all keys or none. Use it for a workflow no "
        "installed addon declares any more, such as one whose published version names step keys workflows.W003 "
        "reports as unregistered."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Accept the workflow keys."""

        parser.add_argument("keys", nargs="+", metavar="key", help="The key of a workflow to unpublish.")

    def handle(self, *args: Any, **options: Any) -> None:
        """Dispatch each key to ``WorkflowManager.unpublish`` and name the published parents that await it."""

        del args
        workflows = apps.get_model("workflows", "Workflow")
        with transaction.atomic(), system_context(reason="workflows.unpublish_workflow"):
            found = workflows.objects.in_bulk(options["keys"], field_name="key")
            missing = sorted(set(options["keys"]) - set(found))
            if missing:
                raise CommandError(f"No workflow has the key {', '.join(missing)}.")
            try:
                done = {key: workflows.objects.unpublish(workflow) for key, workflow in sorted(found.items())}
            except ValidationError as error:
                raise CommandError(f"Nothing was unpublished: {exception_text(error)}") from error
        for key, result in done.items():
            if not result.withdrawn:
                self.stdout.write(f"{key} was not published.")
                continue
            self.stdout.write(self.style.SUCCESS(
                f"Unpublished {key} and disabled {result.disabled_triggers} trigger(s)."
            ))
            if result.dependents:
                self.stdout.write(self.style.WARNING(
                    f"Published workflows awaiting {key} cannot start it: {', '.join(result.dependents)}."
                ))
