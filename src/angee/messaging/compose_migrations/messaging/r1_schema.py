"""Additive R1 schema; copy after the host's pinned migration leaves.

Generated from the composed messaging models. No data is populated or rewritten.
The normal host makemigrations command also authors these schema operations.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("messaging", "0000_messaging_leaf"),
        ("parties", "0000_parties_leaf"),
        ("spaces", "0000_spaces_leaf"),
        ("storage", "0000_storage_leaf"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="historicalreaction",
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
            model_name="historicalreaction",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="historicalthread",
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
            model_name="historicalthread",
            name="home_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="historicalthreadattachment",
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
            model_name="historicalthreadattachment",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="historicalthreadfollower",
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
            model_name="historicalthreadfollower",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="message",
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
            model_name="message",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="messageedge",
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
            model_name="messageedge",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="part",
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
            model_name="part",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="reaction",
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
            model_name="reaction",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="recipient",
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
            model_name="recipient",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="thread",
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
            model_name="thread",
            name="home_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="threadattachment",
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
            model_name="threadattachment",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="threadfollower",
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
            model_name="threadfollower",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddIndex(
            model_name="message",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="messaging_m_root_co_4c763c_idx"),
        ),
        migrations.AddIndex(
            model_name="messageedge",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="messaging_m_root_co_45d8e3_idx"),
        ),
        migrations.AddIndex(
            model_name="part",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="messaging_p_root_co_a58db0_idx"),
        ),
        migrations.AddIndex(
            model_name="reaction",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="messaging_r_root_co_bbf737_idx"),
        ),
        migrations.AddIndex(
            model_name="recipient",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="messaging_r_root_co_9b01d7_idx"),
        ),
        migrations.AddIndex(
            model_name="thread",
            index=models.Index(fields=["home_content_type", "home_object_id"], name="messaging_t_home_co_84c53e_idx"),
        ),
        migrations.AddIndex(
            model_name="threadattachment",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="messaging_t_root_co_20d093_idx"),
        ),
        migrations.AddIndex(
            model_name="threadfollower",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="messaging_t_root_co_d6236c_idx"),
        ),
    ]
