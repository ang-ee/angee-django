"""Keep IAM's R1 data classification inseparable from its generated schema upgrade."""

from django.db import migrations
from django_compose.management.commands.makemigrations import Command as ComposeCommand

from angee.iam.compose_migrations.iam.user_audience import classify_existing_accounts


class Command(ComposeCommand):
    """Extend guarded native authoring at serialization, including --adopt and --update.

    Both migrate and makemigrations retain the compiler's same drop autodetector.
    """

    def write_migration_files(
        self, changes: dict[str, list[migrations.Migration]],
        update_previous_migration_paths: dict[str, str] | None = None,
    ) -> None:
        for migration in changes.get("iam", ()):
            if any(isinstance(operation, migrations.RunPython) and operation.code is classify_existing_accounts
                   for operation in migration.operations):
                continue
            operations = []
            for operation in migration.operations:
                operations.append(operation)
                if (
                    isinstance(operation, migrations.AddField)
                    and operation.model_name_lower == "user" and operation.name == "audience"
                    or isinstance(operation, migrations.CreateModel) and operation.name_lower == "user"
                    and any(name == "audience" for name, _field in operation.fields)
                ):
                    operations.append(migrations.RunPython(classify_existing_accounts, migrations.RunPython.noop))
            # Django Migration.__init__ copies the class operations to an instance list. Stubs say ClassVar.
            migration.operations = operations  # type: ignore[misc]
        super().write_migration_files(changes, update_previous_migration_paths)
