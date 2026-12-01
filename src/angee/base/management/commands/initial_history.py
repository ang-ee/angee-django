"""Author the initial native migration of every history label that has none, and nothing more."""

from typing import Any

from django.apps import apps
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django_compose.management import require_serving_mode
from django_compose.migrations import history_labels
from django_compose.provision import wait_for_database


class Command(BaseCommand):
    """Author each new history label's initial migration; leave a label that has history as it is.

    The composed host answers where its history lives: the compiler's history labels,
    each routed by ``MIGRATION_MODULES`` to the package the native loader reads. The
    rule is per label, so a fresh host gets its whole initial history and an addon
    installed later gets its first migration:

    - a label with migration files is left alone: a changed model on it is authored
      and reviewed by hand;
    - a label with no files, whose database records no applied migration for it, is
      authored by native ``makemigrations`` under the compiler's drop guard, together
      with the other new labels in one call, so dependencies between them resolve;
    - a label with no files, whose database records applied migrations for it, is
      refused, and nothing is authored: a new initial migration there would be
      recorded as applied and never checked against the schema.

    Interim owner: initial authoring is generic composition lifecycle, which belongs to
    django-compose beside ``check_migrations``, ``retire_history`` and
    ``reset_migration_history``. When django-compose gains an initial-only authoring mode
    with this per-label rule, the stack's job calls it and this command is deleted.
    """

    help = (
        "Author the initial migration of every history label that has none; "
        "refuse one whose database records history."
    )
    requires_system_checks: list[str] = []

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)
        parser.add_argument("--wait-db", type=int, default=60, metavar="SECONDS")

    def handle(self, *args: Any, **options: Any) -> None:
        require_serving_mode()
        labels = set(history_labels())
        # The files alone answer "has this label history"; building the graph would raise on a
        # partial history that depends on a missing node instead of answering.
        loader = MigrationLoader(None, ignore_no_migrations=True, load=False)
        loader.load_disk()
        authored = {label for label, _ in loader.disk_migrations}
        # A history-only label (its addon removed) keeps its files and is never authored.
        new = sorted((labels - authored) & {config.label for config in apps.get_app_configs()})
        if not new:
            self.stdout.write("initial_history: every history label has migrations; nothing to author.")
            return
        alias = options["database"]
        wait_for_database(self, options["wait_db"], using=alias)
        recorder = MigrationRecorder(connections[alias])
        applied = recorder.applied_migrations() if recorder.has_table() else {}
        recorded = sorted({label for label, _ in applied} & set(new))
        if recorded:
            raise CommandError(
                f"initial_history: database {alias!r} records applied migrations for {', '.join(recorded)}, "
                "but this host has no migration files for them. Restore their committed migration files "
                "into their migration packages, or reset their recorded history explicitly, for example by "
                "pointing the stack at a database that holds none; a new initial migration would be "
                "recorded as applied without being checked against the schema. Nothing was authored."
            )
        self.stdout.write(f"initial_history: authoring the initial migrations of {', '.join(new)}.")
        call_command("makemigrations", *new, interactive=False, stdout=self.stdout, stderr=self.stderr)
