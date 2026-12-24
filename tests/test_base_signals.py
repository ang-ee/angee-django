"""Base write observation: the change hooks a model declares and the batches it publishes."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

import pytest
from django.db import models, transaction
from django.utils import timezone

from angee.base import signals
from angee.base.models.base import AngeeModel
from angee.workflows.testing.models import RunSubjectRecord
from tests.core_persistence import OwnedRow, TrashRow


@pytest.fixture
def observed() -> Iterator[list[tuple[str, tuple[str, ...] | None]]]:
    """Capture each published change of the probe models as ``(id, changed_fields)``."""

    payloads: list[tuple[str, tuple[str, ...] | None]] = []

    def receiver(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        payloads.append((payload.id, payload.changed_fields))

    for model in (OwnedRow, TrashRow):
        signals.change_published.connect(receiver, sender=model, dispatch_uid=f"tests.base_signals.{model.__name__}")
    try:
        yield payloads
    finally:
        for model in (OwnedRow, TrashRow):
            signals.change_published.disconnect(sender=model, dispatch_uid=f"tests.base_signals.{model.__name__}")


def test_angee_models_declare_the_change_hooks_with_neutral_defaults() -> None:
    """Every Angee row answers the hooks: no read anchor, no related records, no batch coalescing."""

    row = OwnedRow(pk=1)

    assert isinstance(row, AngeeModel)
    assert row.change_read_resource() is None
    assert row.change_related_records() == ()
    assert OwnedRow.change_batch_targets is None
    assert not issubclass(TrashRow, AngeeModel)


def test_bulk_delivery_logs_a_failed_receiver_and_reaches_the_next(caplog) -> None:
    row = TrashRow(pk=1)
    received = []

    def broken(sender, **kwargs):
        raise RuntimeError("observer failed")

    def healthy(sender, *, instances, update_fields, **kwargs):
        assert "using" not in kwargs
        received.append((instances, update_fields))

    signals.bulk_updated.connect(broken, sender=TrashRow)
    signals.bulk_updated.connect(healthy, sender=TrashRow)
    try:
        signals.send_bulk_update(sender=TrashRow, instances=(row,), update_fields=("title",))
    finally:
        signals.bulk_updated.disconnect(broken, sender=TrashRow)
        signals.bulk_updated.disconnect(healthy, sender=TrashRow)
    assert received == [((row,), frozenset({"title"}))]
    assert any(record.name == "angee.base.signals" and record.exc_info for record in caplog.records)


def test_bulk_publication_observes_the_batch_rows_unless_the_model_coalesces(
    monkeypatch: pytest.MonkeyPatch,
    observed: list[tuple[str, tuple[str, ...] | None]],
) -> None:
    """A batch publishes its own rows as partial updates; a declared coalescer publishes its targets in full."""

    signals.publish_bulk_update(TrashRow, instances=(TrashRow(pk=1),), update_fields=("title",))
    signals.publish_bulk_update(OwnedRow, instances=(OwnedRow(pk=2), OwnedRow(pk=3)), update_fields=("title",))
    assert observed == [("1", ("title",)), ("2", ("title",)), ("3", ("title",))]

    calls: list[tuple[tuple[int, ...], tuple[str, ...]]] = []

    def coalesce(cls: type[OwnedRow], instances: Any, *, update_fields: Any) -> tuple[OwnedRow, ...]:
        calls.append((tuple(row.pk for row in instances), tuple(update_fields)))
        return (OwnedRow(pk=9),)

    monkeypatch.setattr(OwnedRow, "change_batch_targets", classmethod(coalesce))
    observed.clear()
    origins: list[str | None] = []

    def origin(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        origins.append(payload.coalesced_from)

    signals.change_published.connect(origin, sender=OwnedRow, dispatch_uid="tests.base_signals.coalesced_from")
    try:
        signals.publish_bulk_update(TrashRow, instances=(TrashRow(pk=1),), update_fields=("title",))
        signals.publish_bulk_update(OwnedRow, instances=(OwnedRow(pk=2), OwnedRow(pk=3)), update_fields=("title",))
    finally:
        signals.change_published.disconnect(sender=OwnedRow, dispatch_uid="tests.base_signals.coalesced_from")

    assert calls == [((2, 3), ("title",))]
    assert observed == [("1", ("title",)), ("9", None)]
    # The coalesced row was not written: its observation names the batch's model, for observers of its own writes.
    assert origins == [OwnedRow._meta.label]


def test_published_changes_copy_mutable_values_and_keep_immutable_ones() -> None:
    """A captured value never follows the row: mutable values are copied, immutable ones are kept as they are."""

    stamped = timezone.now()
    row = RunSubjectRecord(pk=1, settlements=[{"status": "done"}], updated_at=stamped)
    captured: list[Mapping[str, Any] | None] = []

    def receiver(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        captured.append(payload.changed_values)

    signals.change_published.connect(receiver, sender=RunSubjectRecord, dispatch_uid="tests.base_signals.values")
    try:
        signals.publish_change(row, action="update", update_fields=("settlements", "updated_at"))
    finally:
        signals.change_published.disconnect(sender=RunSubjectRecord, dispatch_uid="tests.base_signals.values")
    row.settlements[0]["status"] = "reopened"

    [values] = captured
    assert values is not None
    assert values["settlements"] == [{"status": "done"}]
    assert values["updated_at"] is stamped


@pytest.mark.parametrize("depth", [475, 550])
def test_observation_detaches_deep_json_without_recursing(depth: int) -> None:
    leaf = ["original"]
    nested = leaf
    for _ in range(depth):
        nested = [nested]
    row = RunSubjectRecord(pk=1, settlements=nested)
    captured = []

    def receiver(sender, payload, **kwargs):
        captured.append(payload.changed_values["settlements"])

    signals.change_published.connect(receiver, sender=RunSubjectRecord)
    try:
        signals.publish_change(row, action="update", update_fields=("settlements",))
    finally:
        signals.change_published.disconnect(receiver, sender=RunSubjectRecord)
    leaf.clear()
    (snapshot,) = captured
    for _ in range(depth):
        (snapshot,) = snapshot
    assert snapshot == ["original"]


def _stored(*titles: str) -> list[TrashRow]:
    return [TrashRow._base_manager.create(title=title) for title in titles]


def test_a_collecting_mute_observes_each_committed_row_once_after_the_outermost_commit(
    db: None,
    observed: list[tuple[str, tuple[str, ...] | None]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    """The block keeps keys, not rows; ``publish`` observes each once, in pk order, as a full update, after commit."""

    del db
    first, second = _stored("first", "second")
    observed.clear()
    written = signals.MutedChanges()

    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            with signals.mute_changes(collect=written):
                for row in (second, first, second):
                    signals.publish_change(row, action="update", update_fields=("title",))
                signals.publish_bulk_update(TrashRow, instances=(first,), update_fields=("title",))
            written.publish()
            assert observed == []

    assert observed == [(str(first.pk), None), (str(second.pk), None)]


def test_a_collecting_mute_drops_the_rows_of_a_block_that_rolled_back(
    db: None,
    observed: list[tuple[str, tuple[str, ...] | None]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    del db
    kept, undone = _stored("kept", "undone")
    observed.clear()
    written = signals.MutedChanges()

    with django_capture_on_commit_callbacks(execute=True):
        with signals.mute_changes(collect=written):
            signals.publish_change(kept, action="update", update_fields=None)
            with pytest.raises(RuntimeError), transaction.atomic():
                signals.publish_change(undone, action="update", update_fields=None)
                raise RuntimeError("the set rolled back")
        written.publish()

    assert observed == [(str(kept.pk), None)]


def test_an_ordinary_mute_still_collects_nothing_even_inside_a_collecting_one(
    db: None,
    observed: list[tuple[str, tuple[str, ...] | None]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    """A caller that mutes on purpose and publishes its own summary is unchanged; no-transport writes stay muted."""

    del db
    inner, outer, silent, plain = _stored("inner", "outer", "silent", "plain")
    observed.clear()
    written = signals.MutedChanges()

    with django_capture_on_commit_callbacks(execute=True):
        with signals.mute_changes(collect=written):
            with signals.mute_changes():
                signals.publish_change(inner, action="update", update_fields=None)
            signals.publish_change(outer, action="update", update_fields=None)
            signals.publish_change(silent, action="update", update_fields=None, broadcast=False)
        with signals.mute_changes():
            signals.publish_change(plain, action="update", update_fields=None)
        written.publish()

    assert observed == [(str(outer.pk), None)]

