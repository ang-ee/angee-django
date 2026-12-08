"""Additive R1 schema; copy after the host's pinned migration leaves.

Generated from the composed tags models. No data is populated or rewritten.
The normal host makemigrations command also authors these schema operations.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("tags", "0000_tags_leaf"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="historicaltagassignment",
            name="root_content_type",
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
            model_name="historicaltagassignment",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="tagassignment",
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
            model_name="tagassignment",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddIndex(
            model_name="tagassignment",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="tags_tagass_root_co_944118_idx"),
        ),
    ]
