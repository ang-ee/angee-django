"""Author a new host's initial native migration history, and nothing more."""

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
    """Author the history of a host that has none; leave a host that has history as it is.

    The composed host answers where its history lives: the compiler's history labels,
    each routed by ``MIGRATION_MODULES`` to the package the native loader reads. A host
    with migrations for any of those labels has history, and later model changes are
    authored and reviewed by hand. A host with none, whose database already records
    applied migrations for those labels, is refused: authoring a new initial history
    there would be recorded as applied and never checked against the schema. Otherwise
    native ``makemigrations``, under the compiler's drop guard, authors the history of
    exactly those labels.

    Interim owner: initial authoring is generic composition lifecycle, which belongs to
    django-compose beside ``check_migrations``, ``retire_history`` and
    ``reset_migration_history``. When django-compose gains an initial-only authoring mode
    (author only history labels whose packages hold no migration, refuse when the recorder
    holds applied rows for them), the stack's job calls it and this command is deleted.
    """

    help = "Author the initial migration history of a host that has none; refuse one whose database records history."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS)
        parser.add_argument("--wait-db", type=int, default=60, metavar="SECONDS")

    def handle(self, *args: Any, **options: Any) -> None:
        require_serving_mode()
        labels = set(history_labels())
        # The files alone answer "has this host history"; building the graph would raise on a
        # partial history that depends on a missing node instead of answering.
        loader = MigrationLoader(None, ignore_no_migrations=True, load=False)
        loader.load_disk()
        authored = sorted({label for label, _ in loader.disk_migrations} & labels)
        if authored:
            self.stdout.write(f"initial_history: history exists for {', '.join(authored)}; nothing to author.")
            return
        alias = options["database"]
        wait_for_database(self, options["wait_db"], using=alias)
        recorder = MigrationRecorder(connections[alias])
        applied = recorder.applied_migrations() if recorder.has_table() else {}
        recorded = sorted({label for label, _ in applied} & labels)
        if recorded:
            raise CommandError(
                f"initial_history: database {alias!r} records applied migrations for {', '.join(recorded)}, "
                "but this host has no migration files for them. Restore the host's committed history into "
                "its migration packages, or point the stack at a database that holds no history; "
                "a new initial history would be recorded as applied without being checked against the schema."
            )
        targets = sorted(labels & {config.label for config in apps.get_app_configs()})
        if not targets:
            self.stdout.write("initial_history: the composition routes no history labels; nothing to author.")
            return
        call_command("makemigrations", *targets, interactive=False, stdout=self.stdout, stderr=self.stderr)
