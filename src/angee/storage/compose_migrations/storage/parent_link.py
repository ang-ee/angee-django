"""Rename the storage access links without dropping stored columns.

For a host upgrading from the pre-parent field names, copy this module to
``runtime/storage/migrations/<next>_parent_link.py`` after composition and
before makemigrations/provision. Replace ``0000_storage_leaf`` with the
host's explicit previous migration. Keep the copied history; then run
``makemigrations --check`` and migrate. Fresh hosts need only their initial
history. Retain this template until pre-parent hosts have crossed this upgrade.

Column-only SQL keeps foreign keys and large tables in place on both databases.
SeparateDatabaseAndState retargets Meta indexes/constraints; RenameIndex uses
PostgreSQL metadata renames (SQLite recreates only the named indexes).
"""

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def rename_constraint(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Use the historical state's name; PostgreSQL preserves the unique index.

    SQLite has no constraint rename, so its native schema editor rebuilds this
    table. The forward/reverse calls bracket the state change so both receive
    the destination model, including the destination constraint name.
    """

    model = apps.get_model("storage", "file")
    names = ("uniq_storage_file_home_content_hash", "uniq_storage_file_parent_content_hash")
    constraint = next(item for item in model._meta.constraints if item.name in names)
    old_name = next(name for name in names if name != constraint.name)
    if schema_editor.connection.vendor == "postgresql":
        quote = schema_editor.quote_name
        schema_editor.execute(
            f"ALTER TABLE {quote(model._meta.db_table)} RENAME CONSTRAINT {quote(old_name)} TO {quote(constraint.name)}"
        )
    elif schema_editor.connection.vendor == "sqlite":
        schema_editor.add_constraint(model, constraint)
    else:
        raise NotImplementedError(f"Rename {old_name} on {schema_editor.connection.vendor} by hand.")


class Migration(migrations.Migration):
    dependencies = [
        ("storage", "0000_storage_leaf"),
    ]

    operations = [
        migrations.RunPython(migrations.RunPython.noop, rename_constraint),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "storage_file" '
                        'RENAME COLUMN "home_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "storage_file" '
                        'RENAME COLUMN "parent_content_type_id" TO "home_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "storage_file" '
                        'RENAME COLUMN "home_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "storage_file" '
                        'RENAME COLUMN "parent_object_id" TO "home_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "storage_historicalfile" '
                        'RENAME COLUMN "home_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "storage_historicalfile" '
                        'RENAME COLUMN "parent_content_type_id" TO "home_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "storage_historicalfile" '
                        'RENAME COLUMN "home_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "storage_historicalfile" '
                        'RENAME COLUMN "parent_object_id" TO "home_object_id"'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveConstraint(
                    model_name="file",
                    name="uniq_storage_file_home_content_hash",
                ),
                migrations.RemoveIndex(
                    model_name="file",
                    name="storage_fil_home_co_5ceb99_idx",
                ),
                migrations.RenameField(
                    model_name="file",
                    old_name="home_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="file",
                    old_name="home_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="file",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="storage_fil_home_co_5ceb99_idx"
                    ),
                ),
                migrations.AddConstraint(
                    model_name="file",
                    constraint=models.UniqueConstraint(
                        fields=("parent_content_type", "parent_object_id", "content_hash"),
                        name="uniq_storage_file_parent_content_hash",
                    ),
                ),
                migrations.RenameField(
                    model_name="historicalfile",
                    old_name="home_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicalfile",
                    old_name="home_object_id",
                    new_name="parent_object_id",
                ),
            ],
        ),
        migrations.RenameIndex(
            model_name="file",
            new_name="storage_fil_parent__ef714e_idx",
            old_name="storage_fil_home_co_5ceb99_idx",
        ),
        migrations.RunPython(rename_constraint, migrations.RunPython.noop),
    ]
