"""Trash and restore: the reason rule, refused no-op changes and bulk trash."""

from typing import Any

import pytest
from django.core.exceptions import ValidationError
from rebac import actor_context
from rebac.schema import parse_zed
from rebac.testing import install_schema

from angee.base.changes import bulk_updated
from angee.base.models import TRASH_REASON_MAX_LENGTH, clean_trash_reason

from .models import TrashRow

SCHEMA = parse_zed("""
definition auth/user {}
definition base_suite/trash_row {
    permission read = authenticated
    permission create = authenticated
    permission write = authenticated
    permission delete = authenticated
}
""")


@pytest.fixture
def manager(users: Any) -> Any:
    install_schema(SCHEMA)
    user = users.create(username="trash-manager")
    with actor_context(user):
        yield user


def test_a_trash_reason_is_stripped_and_bounded() -> None:
    assert clean_trash_reason("  Off topic  ") == "Off topic"
    with pytest.raises(ValidationError) as refused:
        clean_trash_reason("x" * (TRASH_REASON_MAX_LENGTH + 1))
    assert set(refused.value.message_dict) == {"reason"}


def test_trash_and_restore_refuse_a_change_that_does_nothing(manager: Any, users: Any) -> None:
    row = TrashRow.objects.create()
    stale = TrashRow.objects.get(pk=row.pk)
    with pytest.raises(ValidationError):
        row.restore()
    row.trash(reason="first")
    with actor_context(users.create(username="trash-second")), pytest.raises(ValidationError):
        stale.trash(reason="second")
    stored = TrashRow.objects.trashed().get(pk=row.pk)
    assert (stored.trash_reason, stored.trashed_by, stored.trashed_at) == ("first", manager, row.trashed_at)
    row.restore()
    with pytest.raises(ValidationError):
        stored.restore()


def test_bulk_trash_skips_trashed_rows_stamps_the_actor_and_publishes_only_changed_rows(manager: Any) -> None:
    kept, removed, swept = (TrashRow.objects.create(title=title) for title in ("kept", "removed", "swept"))
    removed.trash(reason="first")
    published = []

    def observed(sender: Any, *, instances: Any, **kwargs: Any) -> None:
        published.extend(row.pk for row in instances)

    bulk_updated.connect(observed, sender=TrashRow)
    try:
        assert TrashRow.objects.including_trashed().exclude(pk=kept.pk).trash(reason="vanished") == 1
        assert published == [swept.pk]
        published.clear()
        assert TrashRow.objects.including_trashed().exclude(pk=kept.pk).trash() == 0
        assert published == []
    finally:
        bulk_updated.disconnect(observed, sender=TrashRow)
    removed.refresh_from_db()
    swept.refresh_from_db()
    assert removed.trash_reason == "first"
    assert (swept.is_trashed, swept.trashed_by, swept.trash_reason) == (True, manager, "vanished")
    restorable = TrashRow.objects.including_trashed().filter(pk__in=[kept.pk, removed.pk])
    assert restorable.restore() == 1
    assert restorable.restore() == 0


def test_bulk_trash_stamps_rows_trashed_together(manager: Any) -> None:
    first, second = TrashRow.objects.create(), TrashRow.objects.create()
    first.trash()
    TrashRow.objects.filter(pk=second.pk).trash(at=first.trashed_at)
    second.refresh_from_db()
    assert second.trashed_at == first.trashed_at
