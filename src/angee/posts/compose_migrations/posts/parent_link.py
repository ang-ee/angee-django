"""Rename the posts access links without dropping stored columns.

For a host upgrading from the pre-parent field names, copy this module to
``runtime/posts/migrations/<next>_parent_link.py`` after composition and
before makemigrations/provision. Replace ``0000_posts_leaf`` with the
host's explicit previous migration. Keep the copied history; then run
``makemigrations --check`` and migrate. Fresh hosts need only their initial
history. Retain this template until pre-parent hosts have crossed this upgrade.

Column-only SQL keeps foreign keys and large tables in place on both databases.
SeparateDatabaseAndState retargets Meta indexes/constraints; RenameIndex uses
PostgreSQL metadata renames (SQLite recreates only the named indexes).
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("posts", "0000_posts_leaf"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "posts_postmetrics" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "posts_postmetrics" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "posts_postmetrics" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "posts_postmetrics" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
            ],
            state_operations=[
                migrations.RenameField(
                    model_name="postmetrics",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="postmetrics",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
            ],
        ),
    ]
