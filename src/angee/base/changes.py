"""Observe model writes locally before adapters project them for delivery on commit."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from types import MappingProxyType
from typing import Any, Literal
from uuid import UUID, uuid4

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist
from django.db import router, transaction
from django.db.models import Field, Model
from django.db.models.signals import post_delete, post_save
from django.dispatch import Signal

bulk_updated = Signal()
"""An owning bulk verb changed a batch of rows (instances, update_fields).

Observers receive persisted rows without pretending they were individually saved:
the queryset already owns history and authorization for the write.
"""


@dataclass(frozen=True, slots=True)
class ModelChange:
    """One local write observation, independent of any transport.

    The live instance stays available, including for deletes. Wire values,
    read gates and related-record projection belong to each adapter.
    """

    model: str
    """Django model label of the written row."""

    id: str
    """Public identifier of the written row."""

    action: str
    """``create``, ``update`` or ``delete``."""

    occurrence_id: str
    """Identity of this observable change, shared by every adapter projection."""

    changed_fields: tuple[str, ...] | None
    """Saved fields of a partial update, sorted; ``None`` for a full write."""

    instance: Model
    """The written row; never serialized."""

    changed_values: Mapping[str, Any] | None = None
    """Concrete field values of ``changed_fields``, captured before any receiver runs."""

    broadcasts: bool = True
    """Whether the owner requests transport; each adapter still applies its own policy."""

    mirrored: bool = False
    """True when a parent save was observed through this child view."""

    @classmethod
    def from_instance(
        cls, instance: Model, *, action: str, update_fields: Iterable[str] | None, broadcast: bool = True,
        mirrored: bool = False,
    ) -> ModelChange:
        """Capture identity and concrete values once, before observers can edit the live row."""

        # Keep observation importable before Django loads model declarations.
        from angee.base.models import public_id_of

        fields = tuple(sorted(str(name) for name in update_fields)) if update_fields is not None else None
        values = None
        if fields is not None:
            captured = {}
            for name in fields:
                try:
                    field = instance._meta.get_field(name)
                except FieldDoesNotExist:
                    continue  # Explicit notifications can also name logical fields.
                if isinstance(field, Field) and field.concrete:
                    captured[name] = _captured_value(getattr(instance, field.attname))
            values = MappingProxyType(captured)
        return cls(
            model=instance._meta.label, id=public_id_of(instance), action=action, occurrence_id=uuid4().hex,
            changed_fields=fields, instance=instance, changed_values=values, broadcasts=broadcast, mirrored=mirrored,
        )


change_published = Signal()
"""Sent robustly when an owner writes a row, inside its transaction.

Receivers get ``sender`` (the model class) and ``payload`` (:class:`ModelChange`).
Receiver exceptions are logged and never reach the writer or starve later
receivers. Observers queue external effects with ``transaction.on_commit``.
"""

change_observed = Signal()
"""Sent after every :data:`change_published` receiver ran, with the same arguments.

Transport adapters project and queue delivery here, so local observers' commit
effects run before transport. It is a later lifecycle point, not a second write.
A receiver's exception propagates to the writer: a projection that breaks its
contract, or a failing query it makes, aborts the write. Adapters queue their
delivery with ``transaction.on_commit(..., robust=True)``.
"""

_IMMUTABLE_VALUE_TYPES = frozenset({date, datetime, time, timedelta, Decimal, UUID})
"""Immutable field value types a deep copy would rebuild; builtin scalars it already returns as they are."""


class _CollectedChanges:
    """Keep committed keys only, grouped by database and concrete model."""

    def __init__(self) -> None:
        self.keys: defaultdict[str, defaultdict[str, set[Any]]] = defaultdict(lambda: defaultdict(set))

    def add(self, instance: Model) -> None:
        using = instance._state.db or router.db_for_write(type(instance), instance=instance)
        model = instance._meta.concrete_model or type(instance)
        keys = self.keys[using][model._meta.label]
        transaction.on_commit(partial(keys.add, instance.pk), using=using)

    def publish(self, using: str) -> None:
        from rebac.watch import by_key

        for label, keys in sorted(self.keys[using].items()):
            if keys:
                rows = apps.get_model(label)._base_manager.using(using).order_by("pk")
                for _, batch in by_key(rows, sorted(keys)):
                    for row in batch:
                        publish_change(row, action="update", update_fields=None)


# None publishes immediately. False discards writes, even inside a collecting block.
_muted: ContextVar[_CollectedChanges | Literal[False] | None] = ContextVar("angee_changes_muted", default=None)


def changes_muted() -> bool:
    """Whether per-row observation is suppressed in this context."""

    return _muted.get() is not None


@contextmanager
def mute_changes() -> Generator[None]:
    """Suppress observation while a writer prepares its own summary."""

    with _muted.set(False):
        yield


@contextmanager
def collect_changes() -> Generator[None]:
    """On successful exit, publish each surviving committed row once as a full update.

    Django drops key callbacks on savepoint rollback. Each database drains after
    its outermost commit, after the keys have been added. Local-only writes stay silent.
    """

    collected = _CollectedChanges()
    with _muted.set(collected):
        yield
    for using in sorted(collected.keys):
        transaction.on_commit(partial(collected.publish, using), using=using)


def publish_change(
    instance: Model, *, action: str, update_fields: Iterable[str] | None, broadcast: bool = True,
    mirrored: bool = False,
) -> None:
    """Observe one owner write: local observers first, then transport adapters."""

    muted = _muted.get()
    if muted is not None:
        if broadcast and muted is not False:
            muted.add(instance)
        return
    payload = ModelChange.from_instance(
        instance, action=action, update_fields=update_fields, broadcast=broadcast, mirrored=mirrored,
    )
    _dispatch(payload)


def _dispatch(payload: ModelChange) -> None:
    sender = type(payload.instance)
    change_published.send_robust(sender=sender, payload=payload)
    change_observed.send(sender=sender, payload=payload)


def _captured_value(value: Any) -> Any:
    """Return ``value`` as an observation captures it: a copy unless no receiver can mutate it."""

    return value if type(value) in _IMMUTABLE_VALUE_TYPES else deepcopy(value)


def publish_bulk_update(
    sender: type[Model], *, instances: Iterable[Model], update_fields: Iterable[str],
) -> None:
    """Notify original-batch observers, then publish rows or model-owned targets.

    Skip loading a lazy batch with no consumers. Projection errors propagate to
    the writing transaction just as they do for individual saves.
    """

    from angee.base.models import AngeeModel

    coalesce = sender.change_batch_targets if issubclass(sender, AngeeModel) else None
    observe = _muted.get() is not False and (
        changes_muted() or coalesce is not None
        or change_published.has_listeners(sender) or change_observed.has_listeners(sender)
    )
    if not observe and not bulk_updated.has_listeners(sender):
        return
    rows = tuple(instances)
    fields = frozenset(update_fields)
    # Freeze all targets before either batch or per-row observers can edit them.
    events = []
    if observe:
        targets = rows if coalesce is None else coalesce(rows, update_fields=fields)
        for row in targets:
            if changes_muted():
                publish_change(row, action="update", update_fields=None)
            else:
                events.append(ModelChange.from_instance(
                    row, action="update", update_fields=fields if coalesce is None else None,
                ))
    bulk_updated.send_robust(sender=sender, instances=rows, update_fields=fields)
    for event in events:
        _dispatch(event)


def connect_observers(model: type[Model], *, include_parents: bool = False) -> None:
    """Observe ``model``'s native saves and deletes.

    With ``include_parents``, a write through an MTI parent class is observed as
    a write of ``model``'s row too. Connecting an already observed model is a
    no-op: one dispatch uid per model.
    """

    uid = f"angee-changes-{model._meta.label}"
    receiver = partial(_on_save, observed_model=model)
    for sender in (model, *model._meta.get_parent_list()) if include_parents else (model,):
        # Django sends only the saved class's signal, including parent writes.
        post_save.connect(
            receiver, sender=sender, weak=False,
            dispatch_uid=f"{uid}-save" if sender is model else f"{uid}-save-{sender._meta.label}",
        )
    post_delete.connect(_on_delete, sender=model, weak=False, dispatch_uid=f"{uid}-delete")


def _on_save(
    sender: type[Model], instance: Model, *, observed_model: type[Model], created: bool = False,
    update_fields: Iterable[str] | None = None, raw: bool = False, using: str | None = None,
    created_batch: tuple[Model, ...] | None = None, **kwargs: Any,
) -> None:
    """Observe each row; an inherited view reads a creation batch once, on its final send.

    The view is read on the database Django saved to.
    """

    if raw or _muted.get() is False:
        return
    if sender is observed_model:
        publish_change(instance, action="create" if created else "update", update_fields=update_fields)
        return
    sources = created_batch if created_batch is not None else (instance,)
    if not sources or instance is not sources[-1]:
        return
    rows = observed_model._base_manager.db_manager(using).in_bulk(row.pk for row in sources)
    for source in sources:
        if source.pk in rows:
            publish_change(rows[source.pk], action="update", update_fields=update_fields, mirrored=True)


def _on_delete(sender: type[Model], instance: Model, **kwargs: Any) -> None:
    """Observe a delete while the row's identity is still available."""

    publish_change(instance, action="delete", update_fields=None)
