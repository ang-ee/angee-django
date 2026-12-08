"""Rename the tags access links without dropping stored columns.

For a host upgrading from the pre-parent field names, copy this module to
``runtime/tags/migrations/<next>_parent_link.py`` after composition and
before makemigrations/provision. Replace ``0000_tags_leaf`` with the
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
        ("tags", "0000_tags_leaf"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "tags_tagassignment" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "tags_tagassignment" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "tags_tagassignment" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "tags_tagassignment" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "tags_historicaltagassignment" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "tags_historicaltagassignment" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "tags_historicaltagassignment" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "tags_historicaltagassignment" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(
                    model_name="tagassignment",
                    name="tags_tagass_root_co_944118_idx",
                ),
                migrations.RenameField(
                    model_name="tagassignment",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="tagassignment",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="tagassignment",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="tags_tagass_root_co_944118_idx"
                    ),
                ),
                migrations.RenameField(
                    model_name="historicaltagassignment",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicaltagassignment",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
            ],
        ),
        migrations.RenameIndex(
            model_name="tagassignment",
            new_name="tags_tagass_parent__202db8_idx",
            old_name="tags_tagass_root_co_944118_idx",
        ),
    ]
