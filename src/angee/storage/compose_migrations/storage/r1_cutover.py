"""R1 storage cutover: give every file its canonical home and its shared blob.

For a host upgrading across R1, copy this module to
``runtime/storage/migrations/<next>_r1_cutover.py`` after the storage
``r1_schema`` template and before ``parent_link``; replace
``0000_storage_leaf`` with the copied ``r1_schema`` migration. Quiesce web and
workers first. Retain this template until pre-R1 hosts have crossed R1.

What it carries over, in one transaction:

- ``File.home`` becomes the file's folder, or its drive when it has none (the
  place it already lived in); history rows get the same home.
- Every verified (``ready``) file binds a ``Blob`` per (drive, content hash),
  carrying its size and storage path; drafts keep no blob.

What it refuses, before changing anything, because R1 has no equivalent the
migration could choose for the operator:

- file attachments (``FileAttachment`` rows): R1 homes a file on one record and
  copies an occurrence per further record;
- a file ``visibility`` other than ``inherited``: R1 moves visibility to the drive;
- two verified files of one drive with one hash but different bytes or paths.

Resolve those by hand (or on the pre-R1 release) and run the migration again.
"""

from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django_compose.operations import IntendedDeleteModel, IntendedRemoveField

import angee.base.fields.state
import angee.base.models.audit
import django.db.models.deletion


def _refuse(problems: list[str]) -> None:
    if problems:
        raise RuntimeError("storage r1_cutover refused: " + "; ".join(problems))


def cut_over(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Refuse what R1 cannot carry, then backfill homes and blobs."""

    alias = schema_editor.connection.alias
    if schema_editor.connection.vendor == "postgresql":
        # Data and the following ALTER TABLEs share this migration's transaction.
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    files = apps.get_model("storage", "File")._base_manager.using(alias).order_by()
    history = apps.get_model("storage", "HistoricalFile")._base_manager.using(alias).order_by()
    blobs = apps.get_model("storage", "Blob")._base_manager.using(alias).order_by()
    attachments = apps.get_model("storage", "FileAttachment")._base_manager.using(alias).order_by()
    content_types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias).order_by()

    problems = []
    if count := attachments.count():
        problems.append(f"{count} file attachment(s) exist; R1 has no automatic home for attached files")
    if count := files.exclude(visibility="inherited").count():
        problems.append(f"{count} file(s) have a visibility other than inherited; R1 sets visibility per drive")
    clashes = (
        files.filter(upload_state="ready").values("drive_id", "content_hash")
        .annotate(paths=models.Count("storage_path", distinct=True), sizes=models.Count("size_bytes", distinct=True))
        .filter(models.Q(paths__gt=1) | models.Q(sizes__gt=1))
    )
    if count := clashes.count():
        problems.append(f"{count} (drive, content hash) group(s) disagree on size or storage path")
    _refuse(problems)

    folder_type = content_types.get_or_create(app_label="storage", model="folder")[0].pk
    drive_type = content_types.get_or_create(app_label="storage", model="drive")[0].pk
    for rows in (files, history):
        rows.filter(folder_id__isnull=False).update(
            home_content_type_id=folder_type, home_object_id=models.F("folder_id"),
        )
        rows.filter(folder_id__isnull=True).update(
            home_content_type_id=drive_type, home_object_id=models.F("drive_id"),
        )

    ready = files.filter(upload_state="ready", blob__isnull=True)
    known = set(blobs.values_list("drive_id", "content_hash"))
    new, seen = [], set()
    for drive_id, content_hash, size_bytes, storage_path in ready.values_list(
        "drive_id", "content_hash", "size_bytes", "storage_path",
    ).order_by("pk").iterator(chunk_size=2000):
        key = (drive_id, content_hash)
        if key in known or key in seen:
            continue
        seen.add(key)
        new.append(blobs.model(drive_id=drive_id, content_hash=content_hash, size_bytes=size_bytes, storage_path=storage_path))
    blobs.bulk_create(new, batch_size=2000)
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(
            "UPDATE storage_file f SET blob_id = b.id FROM storage_blob b "
            "WHERE f.upload_state = 'ready' AND f.blob_id IS NULL "
            "AND b.drive_id = f.drive_id AND b.content_hash = f.content_hash"
        )
    else:
        for blob in blobs.iterator():
            ready.filter(drive_id=blob.drive_id, content_hash=blob.content_hash).update(blob_id=blob.pk)


class Migration(migrations.Migration):

    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("storage", "0000_storage_leaf"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="blob",
            name="drive",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name="blobs", to="storage.drive"),
        ),
        migrations.RunPython(cut_over, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="blob",
            name="drive",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="blobs", to="storage.drive"),
        ),
        migrations.RemoveIndex(
            model_name='fileattachment',
            name='storage_fil_content_bd8442_idx',
        ),
        migrations.RemoveConstraint(
            model_name='fileattachment',
            name='uq_storage_file_attachment_edge',
        ),
        migrations.RemoveField(
            model_name='historicalfileattachment',
            name='changeset',
        ),
        migrations.RemoveField(
            model_name='historicalfileattachment',
            name='content_type',
        ),
        migrations.RemoveField(
            model_name='historicalfileattachment',
            name='created_by',
        ),
        migrations.RemoveField(
            model_name='historicalfileattachment',
            name='file',
        ),
        migrations.RemoveField(
            model_name='historicalfileattachment',
            name='history_user',
        ),
        migrations.RemoveField(
            model_name='historicalfileattachment',
            name='updated_by',
        ),
        migrations.DeleteModel(
            name='StorageRole',
        ),
        migrations.RemoveConstraint(
            model_name='file',
            name='uniq_storage_file_drive_content_hash',
        ),
        IntendedRemoveField(
            model_name='historicalfile',
            name='visibility',
        ),
        migrations.AlterField(
            model_name='drive',
            name='visibility',
            field=angee.base.fields.state.StateField(choices=[('private', 'Private'), ('workspace', 'Workspace'), ('signed_in', 'Signed in')], db_default='private', db_index=True, default='private', max_length=9),
        ),
        migrations.AlterField(
            model_name='file',
            name='folder',
            field=models.ForeignKey(blank=True, limit_choices_to={'is_virtual': False}, null=True, on_delete=angee.base.models.audit.retained_set_null, related_name='files', to='storage.folder'),
        ),
        migrations.AlterField(
            model_name='file',
            name='home_content_type',
            field=models.ForeignKey(blank=True, editable=False, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='contenttypes.contenttype'),
        ),
        migrations.AlterField(
            model_name='file',
            name='home_object_id',
            field=models.PositiveBigIntegerField(blank=True, editable=False),
        ),
        migrations.AlterField(
            model_name='historicalfile',
            name='home_content_type',
            field=models.ForeignKey(blank=True, db_constraint=False, editable=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='contenttypes.contenttype'),
        ),
        migrations.AlterField(
            model_name='historicalfile',
            name='home_object_id',
            field=models.PositiveBigIntegerField(blank=True, editable=False),
        ),
        migrations.AddConstraint(
            model_name='blob',
            constraint=models.UniqueConstraint(fields=('drive', 'content_hash'), name='uniq_storage_blob_drive_hash'),
        ),
        migrations.AddConstraint(
            model_name='file',
            constraint=models.UniqueConstraint(fields=('home_content_type', 'home_object_id', 'content_hash'), name='uniq_storage_file_home_content_hash'),
        ),
        migrations.RemoveField(
            model_name='fileattachment',
            name='content_type',
        ),
        migrations.RemoveField(
            model_name='fileattachment',
            name='created_by',
        ),
        migrations.RemoveField(
            model_name='fileattachment',
            name='file',
        ),
        migrations.RemoveField(
            model_name='fileattachment',
            name='updated_by',
        ),
        IntendedDeleteModel(
            name='HistoricalFileAttachment',
        ),
        IntendedRemoveField(
            model_name='file',
            name='visibility',
        ),
        IntendedDeleteModel(
            name='FileAttachment',
        ),
    ]
