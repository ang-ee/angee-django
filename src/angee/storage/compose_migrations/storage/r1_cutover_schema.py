"""R1 storage cutover, schema step: the changes that follow the data step.

Copy this module to ``runtime/storage/migrations/<next>_r1_cutover_schema.py``
directly after the copied ``r1_cutover``, replacing ``0000_storage_leaf`` with
it. It runs in its own transaction, after the data step has committed, so the
table changes never meet the data step's pending constraint checks. Retain this
template until pre-R1 hosts have crossed R1.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django_compose.operations import IntendedDeleteModel, IntendedRemoveField

import angee.base.fields.state
import angee.base.models.audit


class Migration(migrations.Migration):
    dependencies = [
        ("storage", "0000_storage_leaf"),
        ("contenttypes", "0002_remove_content_type_name"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="blob",
            name="drive",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, related_name="blobs", to="storage.drive"
            ),
        ),
        migrations.RemoveIndex(
            model_name="fileattachment",
            name="storage_fil_content_bd8442_idx",
        ),
        migrations.RemoveConstraint(
            model_name="fileattachment",
            name="uq_storage_file_attachment_edge",
        ),
        migrations.RemoveField(
            model_name="historicalfileattachment",
            name="changeset",
        ),
        migrations.RemoveField(
            model_name="historicalfileattachment",
            name="content_type",
        ),
        migrations.RemoveField(
            model_name="historicalfileattachment",
            name="created_by",
        ),
        migrations.RemoveField(
            model_name="historicalfileattachment",
            name="file",
        ),
        migrations.RemoveField(
            model_name="historicalfileattachment",
            name="history_user",
        ),
        migrations.RemoveField(
            model_name="historicalfileattachment",
            name="updated_by",
        ),
        migrations.DeleteModel(
            name="StorageRole",
        ),
        migrations.RemoveConstraint(
            model_name="file",
            name="uniq_storage_file_drive_content_hash",
        ),
        IntendedRemoveField(
            model_name="historicalfile",
            name="visibility",
        ),
        migrations.AlterField(
            model_name="drive",
            name="visibility",
            field=angee.base.fields.state.StateField(
                choices=[("private", "Private"), ("workspace", "Workspace"), ("signed_in", "Signed in")],
                db_default="private",
                db_index=True,
                default="private",
                max_length=9,
            ),
        ),
        migrations.AlterField(
            model_name="file",
            name="folder",
            field=models.ForeignKey(
                blank=True,
                limit_choices_to={"is_virtual": False},
                null=True,
                on_delete=angee.base.models.audit.retained_set_null,
                related_name="files",
                to="storage.folder",
            ),
        ),
        migrations.AlterField(
            model_name="file",
            name="home_content_type",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        migrations.AlterField(
            model_name="file",
            name="home_object_id",
            field=models.PositiveBigIntegerField(blank=True, editable=False),
        ),
        migrations.AlterField(
            model_name="historicalfile",
            name="home_content_type",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        migrations.AlterField(
            model_name="historicalfile",
            name="home_object_id",
            field=models.PositiveBigIntegerField(blank=True, editable=False),
        ),
        migrations.AddConstraint(
            model_name="blob",
            constraint=models.UniqueConstraint(fields=("drive", "content_hash"), name="uniq_storage_blob_drive_hash"),
        ),
        migrations.AddConstraint(
            model_name="file",
            constraint=models.UniqueConstraint(
                fields=("home_content_type", "home_object_id", "content_hash"),
                name="uniq_storage_file_home_content_hash",
            ),
        ),
        migrations.RemoveField(
            model_name="fileattachment",
            name="content_type",
        ),
        migrations.RemoveField(
            model_name="fileattachment",
            name="created_by",
        ),
        migrations.RemoveField(
            model_name="fileattachment",
            name="file",
        ),
        migrations.RemoveField(
            model_name="fileattachment",
            name="updated_by",
        ),
        IntendedDeleteModel(
            name="HistoricalFileAttachment",
        ),
        IntendedRemoveField(
            model_name="file",
            name="visibility",
        ),
        IntendedDeleteModel(
            name="FileAttachment",
        ),
    ]
