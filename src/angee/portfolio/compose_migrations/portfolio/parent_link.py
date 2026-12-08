"""Rename the portfolio access links without dropping stored columns.

For a host upgrading from the pre-parent field names, copy this module to
``runtime/portfolio/migrations/<next>_parent_link.py`` after composition and
before makemigrations/provision. Replace ``0000_portfolio_leaf`` with the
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
        ("portfolio", "0000_portfolio_leaf"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "portfolio_update" '
                        'RENAME COLUMN "content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "portfolio_update" '
                        'RENAME COLUMN "parent_content_type_id" TO "content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "portfolio_update" '
                        'RENAME COLUMN "object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "portfolio_update" '
                        'RENAME COLUMN "parent_object_id" TO "object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "portfolio_historicalupdate" '
                        'RENAME COLUMN "content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "portfolio_historicalupdate" '
                        'RENAME COLUMN "parent_content_type_id" TO "content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "portfolio_historicalupdate" '
                        'RENAME COLUMN "object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "portfolio_historicalupdate" '
                        'RENAME COLUMN "parent_object_id" TO "object_id"'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(
                    model_name="update",
                    name="portfolio_u_content_9b70fe_idx",
                ),
                migrations.RenameField(
                    model_name="update",
                    old_name="content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="update",
                    old_name="object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="update",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id", "updated_at"],
                        name="portfolio_u_content_9b70fe_idx",
                    ),
                ),
                migrations.RenameField(
                    model_name="historicalupdate",
                    old_name="content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicalupdate",
                    old_name="object_id",
                    new_name="parent_object_id",
                ),
            ],
        ),
        migrations.RenameIndex(
            model_name="update",
            new_name="portfolio_u_parent__e2f27d_idx",
            old_name="portfolio_u_content_9b70fe_idx",
        ),
    ]
