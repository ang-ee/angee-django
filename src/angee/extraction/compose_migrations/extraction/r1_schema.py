"""Additive R1 schema; copy after the host's pinned migration leaves.

Generated from the composed extraction models. No data is populated or rewritten.
The normal host makemigrations command also authors these schema operations.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("agents", "0000_agents_leaf"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("extraction", "0000_extraction_leaf"),
        ("messaging", "0000_messaging_leaf"),
        ("storage", "0000_storage_leaf"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="extraction",
            name="root_content_type",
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
            model_name="extraction",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="extractionlineage",
            name="root_content_type",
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
            model_name="extractionlineage",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="extractionpage",
            name="root_content_type",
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
            model_name="extractionpage",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="extractionpart",
            name="root_content_type",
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
            model_name="extractionpart",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="extractionsource",
            name="root_content_type",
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
            model_name="extractionsource",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddIndex(
            model_name="extraction",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_356751_idx"),
        ),
        migrations.AddIndex(
            model_name="extractionlineage",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_78bd90_idx"),
        ),
        migrations.AddIndex(
            model_name="extractionpage",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_80386a_idx"),
        ),
        migrations.AddIndex(
            model_name="extractionpart",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_525661_idx"),
        ),
        migrations.AddIndex(
            model_name="extractionsource",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_d38455_idx"),
        ),
    ]
