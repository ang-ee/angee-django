"""Test storage drives through the models installed by the running host."""

import hashlib
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import actor_context, system_context

from angee.storage.models import UploadState


@pytest.fixture
def drive(tmp_path: Path, db: None) -> Any:
    """Provide a local-backend drive owned by the ``alice`` test user."""

    del db
    backend_model = apps.get_model("storage", "Backend")
    drive_model = apps.get_model("storage", "Drive")
    mime_model = apps.get_model("storage", "MimeType")
    alice = get_user_model().objects.create_person_as_system(
        username="storage-alice", email="alice@example.com", audience="member", reason="tests.storage.alice",
    )
    with system_context(reason="test storage setup"):
        backend = backend_model._base_manager.create(
            slug="local",
            label="Local",
            backend_class="local",
            backend_config={"root": str(tmp_path), "base_url": "/media/"},
        )
        mime_model._base_manager.create(mime_type="image/png", category="image", label="PNG image")
        mime_model._base_manager.create(mime_type="application/octet-stream", category="other", label="Binary file")
        row = drive_model._base_manager.create(
            backend=backend,
            slug="assets",
            name="Assets",
            prefix="assets",
            created_by=alice,
            owner=alice,
        )
    setattr(row, "alice", alice)
    return row


@pytest.fixture
def image_drive(drive: Any) -> Any:
    """Provision storage's image drive beside the ``assets`` drive, as its first use does."""

    mime_model = apps.get_model("storage", "MimeType")
    drive_model = apps.get_model("storage", "Drive")
    with system_context(reason="test storage image drive"):
        mime_model._base_manager.create(mime_type="image/gif", category="image", label="GIF image")
        row = drive_model.objects.image_drive()
    assert row is not None
    setattr(row, "alice", drive.alice)
    setattr(row, "assets", drive)
    return row


# A real 1x1 PNG, including the chunks media detection reads.
PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6360000002000100ffff03000006000557bfabd4000000"
    "0049454e44ae426082"
)
PNG_SHA256 = hashlib.sha256(PNG_BYTES).hexdigest()
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def proxy_upload(drive: Any, payload: bytes, **draft_kwargs: Any) -> Any:
    """Run the draft → push → finalize cycle as the drive owner."""

    file_model = apps.get_model("storage", "File")
    with actor_context(drive.alice):
        row = file_model.objects.draft(
            filename="test.png",
            mime_type="image/png",
            size_bytes=len(payload),
            drive_id=str(drive.sqid),
            **draft_kwargs,
        )
        if row.upload_state == UploadState.READY:
            return row
        token = row.issue_upload_token()
        file_model.objects.for_upload_token(token).receive_bytes(BytesIO(payload))
        fresh = file_model.objects.all().from_public_id(str(row.sqid))
        assert fresh is not None
        return fresh.finalize(expected_hash=hashlib.sha256(payload).hexdigest(), expected_size=len(payload))
