"""Additive R1 schema; copy after the host's pinned migration leaves.

Generated from the composed storage models. No data is populated or rewritten.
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
        ("storage", "0000_storage_leaf"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Blob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
                (
                    "content_hash",
                    models.CharField(db_default="", db_index=True, default="", editable=False, max_length=64),
                ),
                ("size_bytes", models.PositiveBigIntegerField(db_default=0, default=0, editable=False)),
                ("storage_path", models.CharField(db_default="", default="", editable=False, max_length=2048)),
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
        migrations.AddField(
            model_name="drive",
            name="visibility",
            field=angee.base.fields.state.StateField(
                choices=[("private", "Private"), ("workspace", "Workspace"), ("signed_in", "Signed in")],
                db_default="private",
                db_index=True,
                default="private",
                editable=False,
                max_length=9,
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="home_content_type",
            field=models.ForeignKey(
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
        migrations.AddField(
            model_name="file",
            name="home_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="historicalfile",
            name="home_content_type",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_default=None,
                default=None,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        migrations.AddField(
            model_name="historicalfile",
            name="home_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="file",
            name="blob",
            field=models.ForeignKey(
                blank=True,
                db_default=None,
                default=None,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="files",
                to="storage.blob",
            ),
        ),
        migrations.AddField(
            model_name="historicalfile",
            name="blob",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_default=None,
                default=None,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="storage.blob",
            ),
        ),
        migrations.AddIndex(
            model_name="file",
            index=models.Index(fields=["home_content_type", "home_object_id"], name="storage_fil_home_co_5ceb99_idx"),
        ),
    ]
