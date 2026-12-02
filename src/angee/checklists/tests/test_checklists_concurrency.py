"""PostgreSQL races of checklist recordings, each worker on its own connection.

A recording against a known token locks the record before it compares, and the
completion test runs under that lock. SQLite takes no row locks, so only
PostgreSQL can show either.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from typing import Any

import pytest
from django.apps import apps
from django.db import close_old_connections, connection, connections, transaction
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships
from tests.checklistdemo.models import Inspection

from angee.base.models.persistence import lock_record
from angee.checklists.managers import StaleChecklistRevision
from angee.checklists.signals import checklist_completed
from angee.iam.testing import create_user

ChecklistResult = apps.get_model("checklists", "ChecklistResult")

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
            lock_record(Inspection._base_manager.get(pk=inspection.pk))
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


def test_two_recordings_that_commit_together_announce_completion(checked: tuple[Any, Any]) -> None:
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
        ready = Barrier(2)

        def record(key: str) -> None:
            ready.wait(15)
            with actor_context(writer):
                Inspection._base_manager.get(pk=inspection.pk).checklist_record(key, "passed", revision=token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            for future in [pool.submit(in_connection, record, key) for key in (third, fourth)]:
                future.result(timeout=20)
        assert received and set(received) == {token}
    finally:
        checklist_completed.disconnect(receive, sender=Inspection)
