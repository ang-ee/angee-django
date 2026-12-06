"""Checklist evidence root schema; apply after the host's pinned checklists leaf.

Generated from composed models. No data is populated or rewritten.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("checklists", "0000_checklists_leaf"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations = [
        migrations.AddField(
            model_name="checklistevidence",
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
            model_name="checklistevidence",
            name="root_object_id",
            field=models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
        migrations.AddIndex(
            model_name="checklistevidence",
            index=models.Index(fields=["root_content_type", "root_object_id"], name="checklists__root_co_4e33ea_idx"),
        ),
    ]
