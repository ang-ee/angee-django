"""Rename the checklists access links without dropping stored columns.

For a host upgrading from the pre-parent field names, copy this module to
``runtime/checklists/migrations/<next>_parent_link.py`` after composition and
before makemigrations/provision. Replace ``0000_checklists_leaf`` with the
host's explicit previous migration. Keep the copied history; then run
``makemigrations --check`` and migrate. Fresh hosts need only their initial
history. Retain this template until pre-parent hosts have crossed this upgrade.

Column-only SQL keeps foreign keys and large tables in place on both databases.
SeparateDatabaseAndState retargets Meta indexes/constraints; RenameIndex uses
PostgreSQL metadata renames (SQLite recreates only the named indexes).
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("checklists", "0000_checklists_leaf"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "checklists_checklistevidence" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "checklists_checklistevidence" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "checklists_checklistevidence" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "checklists_checklistevidence" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "checklists_checklistresult" '
                        'RENAME COLUMN "content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "checklists_checklistresult" '
                        'RENAME COLUMN "parent_content_type_id" TO "content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "checklists_checklistresult" '
                        'RENAME COLUMN "object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "checklists_checklistresult" '
                        'RENAME COLUMN "parent_object_id" TO "object_id"'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(
                    model_name="checklistevidence",
                    name="checklists__root_co_4e33ea_idx",
                ),
                migrations.RenameField(
                    model_name="checklistevidence",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="checklistevidence",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="checklistevidence",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="checklists__root_co_4e33ea_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="checklistresult",
                    name="checklists__content_62d668_idx",
                ),
                migrations.RenameField(
                    model_name="checklistresult",
                    old_name="content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="checklistresult",
                    old_name="object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="checklistresult",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id", "key", "created_at"],
                        name="checklists__content_62d668_idx",
                    ),
                ),
            ],
        ),
        migrations.RenameIndex(
            model_name="checklistevidence",
            new_name="checklists__parent__e9ab2f_idx",
            old_name="checklists__root_co_4e33ea_idx",
        ),
        migrations.RenameIndex(
            model_name="checklistresult",
            new_name="checklists__parent__62903f_idx",
            old_name="checklists__content_62d668_idx",
        ),
    ]
