"""Recorder rows over a private storage drive, shared by the import suites."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from rebac import system_context

from angee.integrate.testing.records import make_integration


def make_recorder(drive: Any, *, slug: str = "recorder", backend_class: str = "none") -> Any:
    """Return a connected recorder whose fresh owner also owns the drive it reads."""

    recorder = make_integration(
        slug, model=apps.get_model("agents", "SessionRecorder"), backend_class=backend_class, drive=drive,
    )
    with system_context(reason="tests.recorder.drive"):
        drive.owner = recorder.owner
        drive.save(update_fields=["owner", "updated_at"])
    return recorder


def store_file(recorder: Any, path: str, content: bytes) -> Any:
    """Store one file at a path of the recorder's drive, as a folder source would place it."""

    *folders, filename = path.split("/")
    with system_context(reason="tests.recorder.file"):
        folder = apps.get_model("storage", "Folder").objects.ensure_path(recorder.drive, folders) if folders else None
        file, _created = apps.get_model("storage", "File").objects.ingest_bytes(
            content, filename=filename, drive_id=recorder.drive.public_id, owner_id=recorder.owner_id,
            folder_id=folder.public_id if folder is not None else "",
        )
    return file
