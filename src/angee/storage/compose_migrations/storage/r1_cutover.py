"""R1 storage cutover: give every file its canonical home and its shared blob.

For a host upgrading across R1, copy this module to
``runtime/storage/migrations/<next>_r1_cutover.py`` after the storage
``r1_schema`` template, follow it with ``r1_cutover_schema``, then
``parent_link``; replace ``0000_storage_leaf`` with the copied ``r1_schema``
migration. Quiesce web and workers first. Retain this template until pre-R1
hosts have crossed R1. This data step cannot be reversed: restore the archive.

What it carries over, in one transaction (the schema step follows in its own):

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

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def _refuse(problems: list[str]) -> None:
    if problems:
        raise RuntimeError("storage r1_cutover refused: " + "; ".join(problems))


def cut_over(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Refuse what R1 cannot carry, then backfill homes and blobs."""

    alias = schema_editor.connection.alias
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
        files.filter(upload_state="ready")
        .values("drive_id", "content_hash")
        .annotate(paths=models.Count("storage_path", distinct=True), sizes=models.Count("size_bytes", distinct=True))
        .filter(models.Q(paths__gt=1) | models.Q(sizes__gt=1))
    )
    if count := clashes.count():
        problems.append(f"{count} (drive, content hash) group(s) disagree on size or storage path")
    _refuse(problems)

    folder_type = content_types.get_or_create(app_label="storage", model="folder")[0].pk
    drive_type = content_types.get_or_create(app_label="storage", model="drive")[0].pk
    for rows in (files, history):
        # Only rows without a home: a re-run, or a copy onto a host that already
        # has homes, leaves existing homes alone.
        homeless = rows.filter(home_object_id__isnull=True)
        homeless.filter(folder_id__isnull=False).update(
            home_content_type_id=folder_type,
            home_object_id=models.F("folder_id"),
        )
        homeless.filter(folder_id__isnull=True).update(
            home_content_type_id=drive_type,
            home_object_id=models.F("drive_id"),
        )

    ready = files.filter(upload_state="ready", blob__isnull=True)
    known = set(blobs.values_list("drive_id", "content_hash"))
    new, seen = [], set()
    for drive_id, content_hash, size_bytes, storage_path in (
        ready.values_list(
            "drive_id",
            "content_hash",
            "size_bytes",
            "storage_path",
        )
        .order_by("pk")
        .iterator(chunk_size=2000)
    ):
        key = (drive_id, content_hash)
        if key in known or key in seen:
            continue
        seen.add(key)
        new.append(
            blobs.model(drive_id=drive_id, content_hash=content_hash, size_bytes=size_bytes, storage_path=storage_path)
        )
    blobs.bulk_create(new, batch_size=2000)
    # One statement on every database: each ready file takes the blob of its drive and hash.
    ready.update(
        blob_id=models.Subquery(
            blobs.filter(drive_id=models.OuterRef("drive_id"), content_hash=models.OuterRef("content_hash")).values(
                "pk"
            )[:1],
        )
    )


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
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, related_name="blobs", to="storage.drive"
            ),
        ),
        migrations.RunPython(cut_over),
    ]
