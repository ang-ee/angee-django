"""Rename the extraction access links without dropping stored columns.

For a host upgrading from the pre-parent field names, copy this module to
``runtime/extraction/migrations/<next>_parent_link.py`` after composition and
before makemigrations/provision. Replace ``0000_extraction_leaf`` with the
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
        ("extraction", "0000_extraction_leaf"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extraction" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extraction" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extraction" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extraction" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extractionlineage" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extractionlineage" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extractionlineage" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extractionlineage" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extractionpage" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extractionpage" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extractionpage" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extractionpage" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extractionpart" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extractionpart" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extractionpart" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extractionpart" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extractionsource" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extractionsource" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "extraction_extractionsource" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "extraction_extractionsource" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(
                    model_name="extraction",
                    name="extraction__root_co_356751_idx",
                ),
                migrations.RenameField(
                    model_name="extraction",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="extraction",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="extraction",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="extraction__root_co_356751_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="extractionlineage",
                    name="extraction__root_co_78bd90_idx",
                ),
                migrations.RenameField(
                    model_name="extractionlineage",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="extractionlineage",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="extractionlineage",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="extraction__root_co_78bd90_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="extractionpage",
                    name="extraction__root_co_80386a_idx",
                ),
                migrations.RenameField(
                    model_name="extractionpage",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="extractionpage",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="extractionpage",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="extraction__root_co_80386a_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="extractionpart",
                    name="extraction__root_co_525661_idx",
                ),
                migrations.RenameField(
                    model_name="extractionpart",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="extractionpart",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="extractionpart",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="extraction__root_co_525661_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="extractionsource",
                    name="extraction__root_co_d38455_idx",
                ),
                migrations.RenameField(
                    model_name="extractionsource",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="extractionsource",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="extractionsource",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="extraction__root_co_d38455_idx"
                    ),
                ),
            ],
        ),
        migrations.RenameIndex(
            model_name="extraction",
            new_name="extraction__parent__ea610d_idx",
            old_name="extraction__root_co_356751_idx",
        ),
        migrations.RenameIndex(
            model_name="extractionlineage",
            new_name="extraction__parent__93813b_idx",
            old_name="extraction__root_co_78bd90_idx",
        ),
        migrations.RenameIndex(
            model_name="extractionpage",
            new_name="extraction__parent__93eee5_idx",
            old_name="extraction__root_co_80386a_idx",
        ),
        migrations.RenameIndex(
            model_name="extractionpart",
            new_name="extraction__parent__4cf95c_idx",
            old_name="extraction__root_co_525661_idx",
        ),
        migrations.RenameIndex(
            model_name="extractionsource",
            new_name="extraction__parent__d98ff4_idx",
            old_name="extraction__root_co_d38455_idx",
        ),
    ]
