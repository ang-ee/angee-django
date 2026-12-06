"""Additive R1 schema; copy after the host's pinned migration leaves.

Generated from the composed projects models. No data is populated or rewritten.
The normal host makemigrations command also authors these schema operations.
"""

import django.db.models.deletion
import django.db.models.manager
from django.conf import settings
from django.db import migrations, models

import angee.base.fields.state


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("projects", "0000_projects_leaf"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Activity",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
                (
                    "root_object_id",
                    models.PositiveBigIntegerField(
                        blank=True, db_default=None, default=None, editable=False, null=True
                    ),
                ),
                ("title", models.CharField(db_default="", default="", editable=False, max_length=240)),
                ("due_date", models.DateField(blank=True, db_default=None, default=None, editable=False, null=True)),
                (
                    "state",
                    angee.base.fields.state.StateField(
                        choices=[("open", "Open"), ("done", "Done"), ("dropped", "Dropped")],
                        db_default="open",
                        db_index=True,
                        default="open",
                        editable=False,
                        max_length=7,
                    ),
                ),
                (
                    "activity_type",
                    models.ForeignKey(
                        blank=True,
                        db_default=None,
                        default=None,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="projects.activitytype",
                        to_field="key",
                    ),
                ),
                (
                    "assignee",
                    models.ForeignKey(
                        blank=True,
                        db_default=None,
                        default=None,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "root_content_type",
                    models.ForeignKey(
                        blank=True,
                        db_default=None,
                        default=None,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="contenttypes.contenttype",
                    ),
                ),
            ],
            options={
                "abstract": False,
                "base_manager_name": "_angee_base",
                "default_manager_name": "objects",
                "indexes": [
                    models.Index(fields=["root_content_type", "root_object_id"], name="projects_ac_root_co_35ef67_idx")
                ],
            },
            managers=[
                ("objects", django.db.models.manager.Manager()),
                ("_angee_base", django.db.models.manager.Manager()),
            ],
        ),
    ]
