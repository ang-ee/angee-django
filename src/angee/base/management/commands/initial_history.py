"""Author the initial native migration of every history label that has none, and nothing more."""

from typing import Any

from django.apps import apps
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django_compose.management import require_serving_mode
from django_compose.migrations import check_native_history, history_labels, history_only_labels
from django_compose.provision import wait_for_database


class Command(BaseCommand):
    """Author each new history label's initial migration; leave a label that has history as it is.

    The composed host answers which labels count and where their history lives, by the
    compiler's own rules: its history labels, less the history-only labels of removed
    addons and the labels whose ``MIGRATION_MODULES`` switches migrations off, each
    routed to the package the native loader reads. The rule is per label, so a fresh
    host gets its whole initial history and an addon installed later gets its first
    migration:

    - a label with migration files is left alone: a changed model on it is authored
      and reviewed by hand;
    - a label with no files, whose database records no applied migration for it, is
      authored by native ``makemigrations`` under the compiler's drop guard, together
      with the other new labels in one call;
    - a label with no files, whose database records applied migrations for it, is
      refused: a new initial migration there would be recorded as applied and never
      checked against the schema.

    Native ``makemigrations <labels>`` can also write the pending changes of the labels
    the new ones depend on, so when there are new labels to write, the labels that have
    history must first be model-clean, by the same ``check_native_history`` that
    ``check_migrations`` and ``provision`` run. A refusal authors nothing. With no new
    labels the command authors nothing, and ``provision`` reports such a change itself.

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
        labels = {
            label for label in set(history_labels()) - history_only_labels()
            if MigrationLoader.migrations_module(label)[0] is not None
        }
        # The files alone answer "has this label history"; building the graph would raise on a
        # partial history that depends on a missing node instead of answering.
        loader = MigrationLoader(None, ignore_no_migrations=True, load=False)
        loader.load_disk()
        authored = {label for label, _ in loader.disk_migrations} & labels
        new = sorted(labels - authored)
        if not new:
            self.stdout.write("initial_history: every history label has migrations; nothing to author.")
            return
        try:
            check_native_history(apps, labels=sorted(authored))
        except RuntimeError as error:
            raise CommandError(
                f"initial_history: {error}. The initial migrations of {', '.join(new)} are waiting, but "
                "those labels have history: write and review their migrations "
                "(manage.py makemigrations <label>), then run the chain again (Restart application). "
                "Writing the new labels now could write those changes too, and provision refuses them "
                "anyway. Nothing was authored."
            ) from error
        alias = options["database"]
        wait_for_database(self, options["wait_db"], using=alias)
        recorded = sorted({label for label, _ in MigrationRecorder(connections[alias]).applied_migrations()} & set(new))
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
