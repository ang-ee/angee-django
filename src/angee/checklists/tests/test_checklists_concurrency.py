"""PostgreSQL races of checklist recordings, each worker on its own connection.

A recording against a known token locks the record before it compares, and the
completion test runs under that lock. A recording keeps the record's stored
state under that state's own lock. SQLite takes no row locks, so only
PostgreSQL can show any of them.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event, local
from typing import Any

import pytest
from django.apps import apps
from django.db import OperationalError, close_old_connections, connection, connections, transaction
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships
from tests.checklistdemo.models import Depot, Inspection, Shipment

from angee.base.models.persistence import lock_subject_of
from angee.base.querysets import row_lock_queryset
from angee.checklists.contracts import ChecklistFinding
from angee.checklists.managers import StaleChecklistRevision
from angee.checklists.signals import checklist_completed
from angee.iam.testing import create_user

ChecklistResult = apps.get_model("checklists", "ChecklistResult")
ChecklistState = apps.get_model("checklists", "ChecklistState")

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required."),
]


def in_connection(fn: Any, *args: Any) -> Any:
    """Run a worker on its own connection and close it even after a failed assertion."""
    close_old_connections()
    try:
        return fn(*args)
    finally:
        connections.close_all()


@pytest.fixture
def checked() -> tuple[Any, Any]:
    """A writer and the inspection they record on."""
    writer = create_user("writer")
    with system_context(reason="tests.checklists.concurrency"):
        inspection = Inspection.objects.create(name="Harbour crane", notes="Annual survey")
    write_relationships([RelationshipTuple(to_object_ref(inspection), "writer", to_subject_ref(writer))])
    return writer, inspection


def test_recording_against_a_token_waits_for_a_concurrent_edit_and_then_refuses(checked: tuple[Any, Any]) -> None:
    writer, inspection = checked
    with actor_context(writer):
        token = inspection.checklist_revision()
    locked, release = Event(), Event()

    def edit() -> None:
        with transaction.atomic(), system_context(reason="tests.checklists.concurrent_edit"):
            lock_subject_of(Inspection._base_manager.get(pk=inspection.pk))
            Inspection._base_manager.filter(pk=inspection.pk).update(notes="Revised survey")
            locked.set()
            assert release.wait(15)

    def record() -> Any:
        assert locked.wait(15)
        with actor_context(writer):
            return Inspection._base_manager.get(pk=inspection.pk).checklist_record("owner", "passed", revision=token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        editing = pool.submit(in_connection, edit)
        recording = pool.submit(in_connection, record)
        assert locked.wait(15)
        with pytest.raises(TimeoutError):
            recording.result(timeout=1)
        release.set()
        editing.result(timeout=15)
        with pytest.raises(StaleChecklistRevision):
            recording.result(timeout=15)
    assert not ChecklistResult._base_manager.exists()


def test_a_recording_waits_for_another_that_has_not_committed_and_then_announces_completion(
    checked: tuple[Any, Any],
) -> None:
    writer, inspection = checked
    received: list[str] = []

    def receive(sender: Any, **facts: Any) -> None:
        del sender
        received.append(facts["revision"])

    checklist_completed.connect(receive, sender=Inspection)
    try:
        *first, third, fourth = Inspection.checklist().keys
        with actor_context(writer):
            token = inspection.checklist_revision()
            for key in first:
                inspection.checklist_record(key, "passed", revision=token)
        assert received == []
        appended, release = Event(), Event()

        def record_and_hold() -> None:
            # Recorded and not committed: no other session can see this result yet.
            with actor_context(writer), transaction.atomic():
                Inspection._base_manager.get(pk=inspection.pk).checklist_record(third, "passed", revision=token)
                appended.set()
                assert release.wait(15)

        def record() -> None:
            assert appended.wait(15)
            with actor_context(writer):
                Inspection._base_manager.get(pk=inspection.pk).checklist_record(fourth, "passed", revision=token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            holding = pool.submit(in_connection, record_and_hold)
            recording = pool.submit(in_connection, record)
            assert appended.wait(15)
            with pytest.raises(TimeoutError):
                recording.result(timeout=1)
            release.set()
            holding.result(timeout=20)
            recording.result(timeout=20)
        # Neither saw the other's result without the lock; with it the second sees the first.
        assert received == [token]
    finally:
        checklist_completed.disconnect(receive, sender=Inspection)


def test_a_repeated_announcement_waits_for_an_edit_and_does_not_announce_the_token_it_left(
    checked: tuple[Any, Any],
) -> None:
    writer, inspection = checked
    received: list[str] = []

    def receive(sender: Any, **facts: Any) -> None:
        del sender
        received.append(facts["revision"])

    checklist_completed.connect(receive, sender=Inspection)
    try:
        with actor_context(writer):
            token = inspection.checklist_revision()
            for key in Inspection.checklist().keys:
                inspection.checklist_record(key, "passed", revision=token)
        assert received == [token]
        received.clear()
        locked, release = Event(), Event()

        def edit() -> None:
            with transaction.atomic(), system_context(reason="tests.checklists.concurrent_edit"):
                Inspection._base_manager.filter(pk=inspection.pk).update(notes="Revised survey")
                locked.set()
                assert release.wait(15)

        def announce() -> bool:
            assert locked.wait(15)
            return ChecklistResult.objects.announce_completion(Inspection._base_manager.get(pk=inspection.pk))

        with ThreadPoolExecutor(max_workers=2) as pool:
            editing = pool.submit(in_connection, edit)
            announcing = pool.submit(in_connection, announce)
            assert locked.wait(15)
            with pytest.raises(TimeoutError):
                announcing.result(timeout=1)
            release.set()
            editing.result(timeout=15)
            assert announcing.result(timeout=15) is False
        assert received == []
    finally:
        checklist_completed.disconnect(receive, sender=Inspection)


@pytest.fixture
def shipped() -> tuple[Any, Any]:
    """A writer and a shipment whose lock owner takes its depot first."""
    writer = create_user("shipper")
    with system_context(reason="tests.checklists.concurrency"):
        shipment = Shipment.objects.create(depot=Depot.objects.create(name="North quay"), contents="Crated")
    write_relationships([RelationshipTuple(to_object_ref(shipment), "writer", to_subject_ref(writer))])
    return writer, shipment


def _row_is_free(model: Any, pk: int) -> bool:
    """Whether another connection could lock the row right now."""
    try:
        with transaction.atomic():
            model._base_manager.select_for_update(nowait=True).get(pk=pk)
    except OperationalError:
        return False
    return True


@pytest.mark.parametrize("path", ["record", "batch"])
def test_a_recording_takes_the_parent_before_the_record(shipped: tuple[Any, Any], path: str) -> None:
    writer, shipment = shipped
    with actor_context(writer):
        token = shipment.checklist_revision()
    held, release = Event(), Event()

    def hold_the_parent() -> None:
        with transaction.atomic():
            row_lock_queryset(Depot).get(pk=shipment.depot_id)
            held.set()
            assert release.wait(15)

    def record() -> None:
        assert held.wait(15)
        fresh = Shipment._base_manager.get(pk=shipment.pk)
        with actor_context(writer):
            if path == "record":
                fresh.checklist_record("packed", "passed", revision=token)
            else:
                fresh.checklist_record_batch(
                    revision=token, results=[ChecklistFinding(key, "passed") for key in Shipment.checklist().keys],
                )

    with ThreadPoolExecutor(max_workers=3) as pool:
        holding = pool.submit(in_connection, hold_the_parent)
        recording = pool.submit(in_connection, record)
        assert held.wait(15)
        with pytest.raises(TimeoutError):
            recording.result(timeout=1)
        # It waits for the parent and has not taken the record: the owner's order.
        assert pool.submit(in_connection, _row_is_free, Shipment, shipment.pk).result(timeout=15)
        release.set()
        holding.result(timeout=15)
        recording.result(timeout=15)
    assert ChecklistResult._base_manager.count() == (1 if path == "record" else 2)


def test_a_recording_does_not_deadlock_a_writer_that_locks_through_the_owner(
    shipped: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer, shipment = shipped
    with actor_context(writer):
        token = shipment.checklist_revision()
    parent_locked, proceed = Event(), Event()
    pausing = local()

    def after_the_parent() -> None:
        if getattr(pausing, "on", False):
            parent_locked.set()
            assert proceed.wait(15)

    monkeypatch.setattr(Shipment, "parent_locked", after_the_parent)

    def write() -> None:
        pausing.on = True
        with transaction.atomic(), system_context(reason="tests.checklists.concurrent_write"):
            Shipment._base_manager.get(pk=shipment.pk).lock_subject()
            Shipment._base_manager.filter(pk=shipment.pk).update(contents="Repacked")

    def record_then_lock() -> str:
        assert parent_locked.wait(15)
        fresh = Shipment._base_manager.get(pk=shipment.pk)
        with transaction.atomic(), actor_context(writer):
            try:
                fresh.checklist_record("packed", "passed", revision=token)
            except StaleChecklistRevision:
                return "refused"
            # What a workflow run does when it ends: lock its subject through the owner.
            fresh.lock_subject()
            return "recorded"

    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(in_connection, write)
        recording = pool.submit(in_connection, record_then_lock)
        assert parent_locked.wait(15)
        with pytest.raises(TimeoutError):
            recording.result(timeout=1.5)
        proceed.set()
        writing.result(timeout=20)
        assert recording.result(timeout=20) == "refused"
    assert not ChecklistResult._base_manager.exists()


def test_the_records_lock_holds_back_a_row_that_refers_to_it(shipped: tuple[Any, Any]) -> None:
    _writer, shipment = shipped
    held, release = Event(), Event()

    def hold() -> None:
        # An Angee model's own lock, as a recording takes it on the checked record.
        with transaction.atomic():
            lock_subject_of(Depot._base_manager.get(pk=shipment.depot_id))
            held.set()
            assert release.wait(15)

    def refer() -> int:
        assert held.wait(15)
        with system_context(reason="tests.checklists.concurrent_insert"):
            return Shipment.objects.create(depot_id=shipment.depot_id, contents="Second crate").pk

    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(in_connection, hold)
        referring = pool.submit(in_connection, refer)
        assert held.wait(15)
        with pytest.raises(TimeoutError):
            referring.result(timeout=1)
        release.set()
        holding.result(timeout=15)
        assert referring.result(timeout=15)


@pytest.fixture
def kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inspections keep their checklist state, as a model whose refresh reaches every token change does."""

    monkeypatch.setattr(Inspection, "checklist_state_kept", True)


def _state_items(inspection: Any) -> dict[str, str]:
    return ChecklistState._base_manager.get(parent_object_id=inspection.pk).items


def test_two_recordings_on_one_record_each_reach_its_stored_state(checked: tuple[Any, Any], kept: None) -> None:
    """Without a token neither takes the record's lock; the state's own lock orders them."""

    writer, inspection = checked
    appended, release = Event(), Event()

    def record_and_hold() -> None:
        with actor_context(writer), transaction.atomic():
            Inspection._base_manager.get(pk=inspection.pk).checklist_record("owner", "passed")
            appended.set()
            assert release.wait(15)

    def record() -> None:
        assert appended.wait(15)
        with actor_context(writer):
            Inspection._base_manager.get(pk=inspection.pk).checklist_record("signature", "risk")

    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(in_connection, record_and_hold)
        recording = pool.submit(in_connection, record)
        assert appended.wait(15)
        with pytest.raises(TimeoutError):
            recording.result(timeout=1)
        release.set()
        holding.result(timeout=20)
        recording.result(timeout=20)
    items = _state_items(inspection)
    assert (items["owner"], items["signature"]) == ("passed", "risk")


def test_a_refresh_leaves_a_state_a_recording_holds_to_it(checked: tuple[Any, Any], kept: None) -> None:
    writer, inspection = checked
    with actor_context(writer):
        inspection.checklist_record("owner", "passed")
    with system_context(reason="tests.checklists.concurrent_edit"):
        Inspection._base_manager.filter(pk=inspection.pk).update(notes="Revised survey")
    appended, release = Event(), Event()

    def record_and_hold() -> None:
        with actor_context(writer), transaction.atomic():
            Inspection._base_manager.get(pk=inspection.pk).checklist_record("signature", "passed")
            appended.set()
            assert release.wait(15)

    def refresh() -> dict[Any, dict[str, Any]]:
        assert appended.wait(15)
        return ChecklistState.objects.refresh(Inspection._base_manager.filter(pk=inspection.pk))

    with ThreadPoolExecutor(max_workers=2) as pool:
        holding = pool.submit(in_connection, record_and_hold)
        refreshing = pool.submit(in_connection, refresh)
        assert appended.wait(15)
        # It does not wait for the recording: the state it holds reads incomplete and is left to it.
        assert refreshing.result(timeout=10)[inspection.pk]["complete"] is False
        release.set()
        holding.result(timeout=20)
    items = _state_items(inspection)
    # The recording assessed the state at the revised token: the earlier pass is stale, the new one current.
    assert (items["owner"], items["signature"]) == ("unresolved", "passed")
