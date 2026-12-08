"""Rename the projects access links without dropping stored columns.

For a host upgrading from the pre-parent field names, copy this module to
``runtime/projects/migrations/<next>_parent_link.py`` after composition and
before makemigrations/provision. Replace ``0000_projects_leaf`` with the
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

    model = apps.get_model("projects", "link")
    names = ("uq_projects_link_target_url", "uq_projects_link_parent_url")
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
        ("projects", "0000_projects_leaf"),
    ]

    operations = [
        migrations.RunPython(migrations.RunPython.noop, rename_constraint),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "projects_activity" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "projects_activity" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "projects_activity" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "projects_activity" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "projects_link" '
                        'RENAME COLUMN "content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "projects_link" '
                        'RENAME COLUMN "parent_content_type_id" TO "content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "projects_link" '
                        'RENAME COLUMN "object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "projects_link" '
                        'RENAME COLUMN "parent_object_id" TO "object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "projects_historicalactivity" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "projects_historicalactivity" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "projects_historicalactivity" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "projects_historicalactivity" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "projects_historicallink" '
                        'RENAME COLUMN "content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "projects_historicallink" '
                        'RENAME COLUMN "parent_content_type_id" TO "content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "projects_historicallink" '
                        'RENAME COLUMN "object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "projects_historicallink" '
                        'RENAME COLUMN "parent_object_id" TO "object_id"'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(
                    model_name="activity",
                    name="projects_ac_root_co_35ef67_idx",
                ),
                migrations.RenameField(
                    model_name="activity",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="activity",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="activity",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="projects_ac_root_co_35ef67_idx"
                    ),
                ),
                migrations.RemoveConstraint(
                    model_name="link",
                    name="uq_projects_link_target_url",
                ),
                migrations.RemoveIndex(
                    model_name="link",
                    name="projects_li_content_5eb877_idx",
                ),
                migrations.RenameField(
                    model_name="link",
                    old_name="content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="link",
                    old_name="object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="link",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="projects_li_content_5eb877_idx"
                    ),
                ),
                migrations.AddConstraint(
                    model_name="link",
                    constraint=models.UniqueConstraint(
                        fields=("parent_content_type", "parent_object_id", "url"), name="uq_projects_link_parent_url"
                    ),
                ),
                migrations.RenameField(
                    model_name="historicalactivity",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicalactivity",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.RenameField(
                    model_name="historicallink",
                    old_name="content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicallink",
                    old_name="object_id",
                    new_name="parent_object_id",
                ),
            ],
        ),
        migrations.RenameIndex(
            model_name="activity",
            new_name="projects_ac_parent__6e8b7c_idx",
            old_name="projects_ac_root_co_35ef67_idx",
        ),
        migrations.RenameIndex(
            model_name="link",
            new_name="projects_li_parent__c2abbd_idx",
            old_name="projects_li_content_5eb877_idx",
        ),
        migrations.RunPython(rename_constraint, migrations.RunPython.noop),
    ]
