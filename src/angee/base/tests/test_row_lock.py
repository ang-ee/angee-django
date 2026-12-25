"""System row locks apply equally to instance saves and native collection writes."""

from concurrent.futures import ThreadPoolExecutor
from copy import copy
from threading import Event
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection, connections, models
from django.test.utils import isolate_apps
from rebac import actor_context, system_context

from angee.base.models import RowLockMixin
from angee.base.testing.queries import statement_startswith

from .models import LockedRow


def test_collection_writes_cannot_mutate_or_create_system_rows(db: None, users: Any) -> None:
    writer = users.create(username="row-lock-writer")
    with system_context(reason="test.row_lock.seed"):
        row = LockedRow.objects.create(label="System", pinned=True)
    with actor_context(writer):
        with pytest.raises(ValidationError):
            LockedRow.objects.filter(pk=row.pk).update(label="Changed")
        with pytest.raises(ValidationError):
            LockedRow.objects.filter(pk=row.pk).delete()
        with pytest.raises(ValidationError):
            LockedRow.objects.bulk_create([LockedRow(label="New system", pinned=True)])
        LockedRow.objects.filter(pk=row.pk).update(quantity=models.F("quantity") + 1)
    row.refresh_from_db()
    assert (row.label, row.quantity) == ("System", 2)


@isolate_apps()
def test_row_lock_model_requires_collection_guard_on_default_and_base_managers() -> None:
    class Unguarded(RowLockMixin, models.Model):
        objects = models.Manager()
        plain = models.Manager()

        class Meta:
            app_label = "base"
            base_manager_name = "plain"

    assert [error.id for error in Unguarded.check()].count("angee.E048") == 2


def test_unfiltered_conflict_updates_cannot_mutate_system_rows(db: None) -> None:
    with system_context(reason="test.row_lock.conflict_seed"):
        row = LockedRow.objects.create(label="System", pinned=True)
    candidate = copy(row)
    candidate.pinned = False
    candidate.label = "Changed"
    with pytest.raises(ValidationError, match="Conflict updates require checked saves"):
        LockedRow._base_manager.bulk_create(
            [candidate], update_conflicts=True, update_fields=["label"], unique_fields=["pk"],
        )
    row.refresh_from_db()
    assert row.label == "System"


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Real READ COMMITTED interleaving is required.")
def test_collection_write_excludes_rows_entering_predicate_after_validation(users: Any) -> None:
    writer = users.create(username="row-lock-concurrent-writer")
    with system_context(reason="test.row_lock.concurrent_seed"):
        editable = LockedRow.objects.create(label="Selected editable")
    ready, proceed = Event(), Event()

    def update() -> int:
        close_old_connections()

        def pause_mutation(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            if statement_startswith(sql.lstrip().upper(), "UPDATE ") and LockedRow._meta.db_table in sql:
                ready.set()
                if not proceed.wait(timeout=10):
                    raise TimeoutError("Competing insertion did not complete.")
            return execute(sql, params, many, context)

        try:
            with actor_context(writer), connection.execute_wrapper(pause_mutation):
                return LockedRow.objects.filter(label__startswith="Selected ").update(label="Changed")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        mutation = pool.submit(update)
        try:
            assert ready.wait(timeout=10), "Writer did not finish validation and reach its UPDATE."
            with system_context(reason="test.row_lock.concurrent_insert"):
                entered = LockedRow.objects.create(label="Selected system", pinned=True)
        finally:
            proceed.set()
        assert mutation.result(timeout=10) == 1
    editable.refresh_from_db()
    entered.refresh_from_db()
    assert (editable.label, entered.label) == ("Changed", "Selected system")


def test_named_system_scope_and_pinned_actor_keep_native_row_lock_precedence(db: None, users: Any) -> None:
    """Ambient system work owns rows; a pinned user keeps the user invariant."""

    writer = users.create(username="row-lock-pinned-writer")
    with system_context(reason="test.row_lock.native_authority"):
        row = LockedRow.objects.create(label="System", pinned=True)
        with pytest.raises(ValidationError):
            LockedRow.objects.with_actor(writer).filter(pk=row.pk).update(label="User change")
        row.with_actor(writer)
        row.label = "User instance change"
        with pytest.raises(ValidationError):
            row.save(update_fields=("label",))
        with pytest.raises(ValidationError):
            row.delete()
        LockedRow.objects.filter(pk=row.pk).update(label="System change")
        LockedRow.objects.bulk_create([LockedRow(label="System bulk", pinned=True)])
        assert LockedRow.objects.delete()[0] == 2
