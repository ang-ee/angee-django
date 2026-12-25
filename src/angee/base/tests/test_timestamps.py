"""A creation time is kept only when its creating owner states it for the insert."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest
from django.db import models
from django.db.models.functions import Coalesce
from django.utils import timezone

from angee.base.fields import CreatedAtField

from .models import TimestampRow

pytestmark = pytest.mark.django_db
SOURCE_CREATED = datetime(2019, 4, 2, 10, 30, tzinfo=UTC)


def stated(at: datetime = SOURCE_CREATED) -> TimestampRow:
    row = TimestampRow(title="from a source").stamp_created_at(at)
    row.save()
    return row


def test_a_creation_time_stated_for_the_insert_is_kept() -> None:
    row = stated()
    row.refresh_from_db()
    assert row.created_at == SOURCE_CREATED


def test_a_creation_time_in_the_future_is_clamped_to_the_insert() -> None:
    before = timezone.now()
    row = stated(at=before + timedelta(days=30))
    row.refresh_from_db()
    assert before <= row.created_at <= timezone.now()


def test_a_saved_row_cannot_be_dated() -> None:
    row = stated()
    with pytest.raises(ValueError, match="before the row is saved"):
        row.stamp_created_at(SOURCE_CREATED - timedelta(days=1))


def test_partial_save_updates_the_modification_time() -> None:
    row = stated()
    before = timezone.now()
    row.title = "edited"
    row.save(update_fields=["title"])
    row.refresh_from_db()
    assert row.updated_at >= before


def test_a_stated_time_is_used_up_by_one_insert() -> None:
    row = stated()
    before = timezone.now()
    row._set_pk_val(None)
    row._state.adding = True
    row.save()
    assert before <= TimestampRow.objects.get(pk=row.pk).created_at


def test_a_copied_row_carries_no_stated_time_and_the_original_keeps_its_own() -> None:
    original = TimestampRow(title="from a source").stamp_created_at(SOURCE_CREATED)
    before = timezone.now()
    duplicate = copy.copy(original)
    duplicate.save()
    original.save()
    duplicate.refresh_from_db()
    original.refresh_from_db()
    assert before <= duplicate.created_at <= timezone.now()
    assert original.created_at == SOURCE_CREATED


def test_a_bulk_insert_keeps_a_stated_creation_time() -> None:
    TimestampRow.objects.bulk_create([TimestampRow(title="stated").stamp_created_at(SOURCE_CREATED)])
    assert TimestampRow.objects.get(title="stated").created_at == SOURCE_CREATED


def test_an_expression_combines_the_creation_time_with_another_datetime_in_either_order() -> None:
    row = TimestampRow.objects.create(title="imported")
    TimestampRow.objects.filter(pk=row.pk).update(created_at=SOURCE_CREATED)
    assert TimestampRow.objects.annotate(at=Coalesce("updated_at", "created_at")).get().at > SOURCE_CREATED
    assert TimestampRow.objects.annotate(at=Coalesce("created_at", "updated_at")).get().at == SOURCE_CREATED


def test_the_field_deconstructs_as_djangos_own() -> None:
    field = CreatedAtField(auto_now_add=True, db_index=True)
    plain = models.DateTimeField(auto_now_add=True, db_index=True)
    assert field.deconstruct()[1:] == plain.deconstruct()[1:]
