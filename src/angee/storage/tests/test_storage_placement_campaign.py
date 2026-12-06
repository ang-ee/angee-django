"""Storage placement contracts using the existing project test composition."""

from typing import Any

import pytest
from django.apps import apps
from rebac import actor_context, system_context

from angee.storage.testing import PNG_BYTES, PNG_SHA256
from angee.storage.testing import drive as drive

Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")

pytestmark = pytest.mark.django_db


def test_identical_bytes_in_separate_drives_keep_distinct_rows(drive: Any) -> None:
    with system_context(reason="test.storage.placement.seed"):
        second = Drive.objects.create(
            backend=drive.backend, name="Second", slug="second", prefix="second", owner=drive.alice,
        )
    rows = []
    with actor_context(drive.alice):
        for target in (drive, second):
            rows.append(
                File.objects.ingest_bytes(
                    PNG_BYTES,
                    filename="same.png",
                    drive_id=str(target.sqid),
                    owner_id=drive.alice.pk,
                )[0]
            )
    assert rows[0].pk != rows[1].pk
    assert rows[0].storage_path != rows[1].storage_path
    assert rows[0].content_hash == rows[1].content_hash == PNG_SHA256
