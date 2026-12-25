"""A history snapshot keeps the creation time stated for the insert; its own date is when it was recorded."""

from datetime import UTC, datetime

import pytest
from django.utils import timezone
from rebac import system_context

from tests.core_persistence import OwnedRow

SOURCE_CREATED = datetime(2019, 4, 2, 10, 30, tzinfo=UTC)


@pytest.mark.django_db
def test_historys_creation_snapshot_carries_the_stated_time_and_its_date_is_the_recording_moment() -> None:
    before = timezone.now()
    with system_context(reason="tests.timestamps.history"):
        row = OwnedRow(title="from a source").stamp_created_at(SOURCE_CREATED)
        row.save()

    created = row.history.model.objects.get(id=row.pk, history_type="+")
    assert created.created_at == SOURCE_CREATED
    assert created.history_date >= before
