"""Additive R1 schema; copy after the host's pinned migration leaves.

Generated from the composed proposals models. No data is populated or rewritten.
The normal host makemigrations command also authors these schema operations.
"""

import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("proposals", "0000_proposals_leaf"),
        ("spaces", "0000_spaces_leaf"),
    ]

    operations = [
        migrations.CreateModel(
            name="Call",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
                ("name", models.CharField(db_default="", default="", editable=False, max_length=240)),
                ("body", models.TextField(blank=True, db_default="", default="", editable=False)),
                (
                    "team",
                    models.ForeignKey(
                        blank=True,
                        db_default=None,
                        default=None,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="spaces.group",
                    ),
                ),
            ],
            options={
                "abstract": False,
                "base_manager_name": "_angee_base",
                "default_manager_name": "objects",
            },
            managers=[
                ("objects", django.db.models.manager.Manager()),
                ("_angee_base", django.db.models.manager.Manager()),
            ],
        ),
        migrations.CreateModel(
            name="Note",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
                ("body", models.TextField(blank=True, db_default="", default="", editable=False)),
                (
                    "proposal",
                    models.ForeignKey(
                        blank=True,
                        db_default=None,
                        default=None,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="proposals.proposal",
                    ),
                ),
                (
                    "round",
                    models.ForeignKey(
                        blank=True,
                        db_default=None,
                        default=None,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="proposals.round",
                    ),
                ),
                (
                    "topic",
                    models.ForeignKey(
                        blank=True,
                        db_default=None,
                        default=None,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="proposals.topic",
                    ),
                ),
            ],
            options={
                "abstract": False,
                "base_manager_name": "_angee_base",
                "default_manager_name": "objects",
            },
            managers=[
                ("objects", django.db.models.manager.Manager()),
                ("_angee_base", django.db.models.manager.Manager()),
            ],
        ),
    ]
