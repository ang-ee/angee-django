"""Native model lifecycle bindings and transport-independent write observations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from itertools import batched
from types import MappingProxyType
from typing import Any
from uuid import UUID, uuid4

from django.apps import AppConfig, apps
from django.db import connections, router, transaction
from django.db.models import Model, QuerySet
from django.db.models.signals import class_prepared, post_delete, post_save, pre_delete, pre_save
from django.dispatch import Signal

pre_merge = Signal()
"""Open addon contexts around a fold (survivor, join, contexts)."""

pre_grant_write = Signal()
"""Open invariant contexts around admitted grants (grants, revocations, origin, contexts, using)."""

record_access_granted = Signal()
"""Observe a direct grant in its write transaction (instance, relation, subject, origin)."""

record_access_revoked = Signal()
"""Observe a direct revocation, including an absent tuple (instance, relation, subject, origin)."""

bulk_updated = Signal()
"""Observe persisted rows from one owning bulk write (instances, update_fields)."""


def send_bulk_update(
    *, sender: type[Model], instances: Iterable[Model], update_fields: Iterable[str],
) -> None:
    """Share one stable batch across the bulk observers."""

    bulk_updated.send_robust(sender, instances=tuple(instances), update_fields=frozenset(update_fields))


def send_created_batch(
    *, sender: type[Model], instances: Iterable[Model], using: str, **kwargs: Any,
) -> None:
    """Send each Django creation event with its completed batch attached."""

    batch = tuple(instances)
    for instance in batch:
        post_save.send(
            sender, instance=instance, created=True, raw=False, using=using,
            update_fields=None, created_batch=batch, **kwargs,
        )


def migrated_model(*, app_config: AppConfig, using: str, app_label: str, model_name: str) -> type[Model] | None:
    """Return a live, writable model once its own app's migrated table exists."""

    if app_config.label != app_label:
        return None
    try:
        model = apps.get_model(app_label, model_name)
    except LookupError:
        return None
    if router.db_for_write(model) == using and router.allow_migrate_model(using, model) and has_table(using, model):
        return model
    return None


def has_table(using: str, model: type[Model]) -> bool:
    connection = connections[using]
    with connection.cursor() as cursor:
        return model._meta.db_table in connection.introspection.table_names(cursor)


def connect_model_signals() -> None:
    """Bind guards once Django has populated all apps, keeping unrelated models eligible for fast deletes."""
    from django.contrib.contenttypes.fields import GenericRelation
    from rebac.field_backing import canonical_model

    from angee.base.grants import check_grant_snapshot
    from angee.base.models.append_only import AppendOnlyModel, refuse_retained_delete
    from angee.base.models.locks import RowLockMixin, refuse_locked_row_delete
    from angee.base.models.refs import delete_record_refs
    from angee.base.writes import PersistenceRulesMixin, refuse_persistence_delete, refuse_raw_persistence

    for label in ("rebac.Relationship", "rebac.RelationshipRegistry"):
        pre_save.connect(check_grant_snapshot, sender=label)
        pre_delete.connect(check_grant_snapshot, sender=label)

    for model in apps.get_models():
        if issubclass(model, AppendOnlyModel):
            pre_delete.connect(refuse_retained_delete, sender=model)
        if issubclass(model, PersistenceRulesMixin):
            pre_save.connect(refuse_raw_persistence, sender=model)
            if model.requires_system_write("delete"):
                pre_delete.connect(refuse_persistence_delete, sender=model)
        if issubclass(model, RowLockMixin):
            pre_delete.connect(refuse_locked_row_delete, sender=model)
        if canonical_model(model) or any(isinstance(field, GenericRelation) for field in model._meta.private_fields):
            pre_delete.connect(delete_record_refs, sender=model)


def connect_for_models(
    signal: Signal,
    receiver: Callable[..., Any],
    *,
    applies: Callable[[type[Model]], bool],
    dispatch_uid: str,
    prepare: Callable[[type[Model]], None] | None = None,
) -> None:
    """Bind current and future matching model senders in the live app registry."""

    def bind(sender: type[Model], **kwargs: Any) -> None:
        meta = sender._meta
        if meta.abstract or meta.apps is not apps or not applies(sender):
            return
        if prepare is not None:
            prepare(sender)
        signal.connect(receiver, sender=sender, dispatch_uid=f"{dispatch_uid}.{meta.label_lower}")

    for model in apps.get_models():
        bind(model)
    class_prepared.connect(bind, dispatch_uid=f"{dispatch_uid}.class_prepared", weak=False)


def starts_delete(instance: Model, origin: Model | QuerySet[Any] | None) -> bool:
    """Interpret the deletion root supplied by the Django collector.

    A queryset names its model as the root, even for a same-model cascade.
    A collector without an origin treats every visited row as a root.
    """

    if isinstance(origin, QuerySet):
        return isinstance(instance, origin.model)
    return origin is None or (
        instance._meta.concrete_model is origin._meta.concrete_model and instance.pk == origin.pk
    )


@dataclass(frozen=True, slots=True)
class ModelChange:
    """One observable write, shared by local receivers and publication adapters."""

    model: str
    id: str
    action: str
    occurrence_id: str
    changed_fields: tuple[str, ...] | None
    instance: Model
    changed_values: Mapping[str, Any] | None = None
    broadcasts: bool = True


change_published = Signal()
"""Deliver a ModelChange to every local receiver, logging receiver failures."""

change_observed = Signal()
"""Deliver the same ModelChange to adapters after local observation. Failures propagate."""

_PUBLISH_CHUNK = 500
_IMMUTABLE_VALUE_TYPES = frozenset({date, datetime, time, timedelta, Decimal, UUID})


class MutedChanges:
    """Collect committed row identities to observe once when the caller requests publication."""

    def __init__(self) -> None:
        self._keys: defaultdict[str, set[tuple[str, Any]]] = defaultdict(set)

    def _suppressed(self, instance: Model) -> None:
        using = instance._state.db or router.db_for_write(type(instance), instance=instance)
        model = instance._meta.concrete_model or type(instance)
        key = (model._meta.label, instance.pk)
        self._keys.setdefault(using, set())
        transaction.on_commit(partial(self._remember, using, key), using=using)

    def _remember(self, using: str, key: tuple[str, Any]) -> None:
        self._keys[using].add(key)

    def publish(self) -> None:
        """Read back committed rows and publish a full update for each surviving row."""

        for using in sorted(self._keys):
            transaction.on_commit(partial(self._publish, using), using=using)

    def _publish(self, using: str) -> None:
        by_model: defaultdict[str, list[Any]] = defaultdict(list)
        for label, key in self._keys.pop(using, ()):
            by_model[label].append(key)
        for label, keys in sorted(by_model.items()):
            manager = apps.get_model(label)._base_manager.db_manager(using)
            for batch in batched(sorted(keys), _PUBLISH_CHUNK):
                for row in manager.filter(pk__in=batch).order_by("pk"):
                    publish_change(row, action="update", update_fields=None)


_mute: ContextVar[bool | MutedChanges] = ContextVar("angee_change_mute", default=False)


def changes_muted() -> bool:
    """Return whether the current owner suppresses per-row observation."""

    return bool(_mute.get())


@contextmanager
def mute_changes(*, collect: MutedChanges | None = None) -> Iterator[None]:
    """Mute observations here. The innermost scope selects whether to collect keys."""

    token = _mute.set(collect if collect is not None else True)
    try:
        yield
    finally:
        _mute.reset(token)


def publish_change(
    instance: Model, *, action: str, update_fields: Iterable[str] | None, broadcast: bool = True,
) -> None:
    """Capture one write, then dispatch locally before calling publication adapters."""

    muted = _mute.get()
    if muted:
        if broadcast and isinstance(muted, MutedChanges):
            muted._suppressed(instance)
        return

    # Model declarations require app population, unlike the signal bindings.
    from angee.base.models.identity import public_id_of

    fields = None
    values = None
    if update_fields is not None:
        fields = tuple(sorted(map(str, update_fields)))
        attnames = {
            name: field.attname
            for field in instance._meta.concrete_fields
            for name in (field.name, field.attname)
        }
        values = MappingProxyType({
            name: _captured_value(getattr(instance, attnames[name])) for name in fields if name in attnames
        })

    payload = ModelChange(
        model=instance._meta.label,
        id=public_id_of(instance),
        action=action,
        occurrence_id=uuid4().hex,
        changed_fields=fields,
        instance=instance,
        changed_values=values,
        broadcasts=broadcast,
    )
    sender = type(instance)
    change_published.send_robust(sender, payload=payload)
    change_observed.send(sender, payload=payload)


def _captured_value(value: Any) -> Any:
    return value if type(value) in _IMMUTABLE_VALUE_TYPES else deepcopy(value)


def publish_bulk_update(
    sender: type[Model], *, instances: Iterable[Model], update_fields: Iterable[str],
    broadcast: bool = True, **kwargs: Any,
) -> None:
    """Publish per row, or observe the projected targets declared by the write model."""

    muted = _mute.get()
    if muted and (muted is True or not broadcast):
        return
    coalesce = getattr(sender, "change_batch_targets", None)
    fields: Iterable[str] | None = update_fields
    if coalesce is not None:
        instances = coalesce(instances, update_fields=update_fields)
        fields = None
    for instance in instances:
        publish_change(instance, action="update", update_fields=fields, broadcast=broadcast)


def _observer_bindings(
    model: type[Model], *, include_parents: bool,
) -> Iterator[tuple[Signal, type[Model], str, Callable[..., None]]]:
    uid = f"angee-changes-{model._meta.label}"
    save = partial(_on_save, observed_model=model)
    yield post_save, model, f"{uid}-save", save
    yield post_delete, model, f"{uid}-delete", _on_delete
    yield bulk_updated, model, f"{uid}-bulk", publish_bulk_update
    if include_parents:
        for parent in model._meta.get_parent_list():
            yield post_save, parent, f"{uid}-save-{parent._meta.label}", save


def connect_observers(model: type[Model], *, include_parents: bool = False) -> None:
    """Bind native saves, deletes and bulk writes, optionally mirroring parent saves."""

    for signal, sender, uid, receiver in _observer_bindings(model, include_parents=include_parents):
        signal.connect(receiver, sender=sender, dispatch_uid=uid, weak=False)


def disconnect_observers(model: type[Model]) -> bool:
    """Remove this model's observers and any parent mirrors."""

    removed = False
    for signal, sender, uid, _receiver in _observer_bindings(model, include_parents=True):
        removed = signal.disconnect(sender=sender, dispatch_uid=uid) or removed
    return removed


def _on_save(
    sender: type[Model], instance: Model, *, observed_model: type[Model], created: bool = False,
    update_fields: Iterable[str] | None = None, raw: bool = False, using: str | None = None,
    created_batch: tuple[Model, ...] | None = None, **kwargs: Any,
) -> None:
    if raw or _mute.get() is True:
        return
    if type(instance) is observed_model:
        publish_change(instance, action="create" if created else "update", update_fields=update_fields)
        return
    sources = created_batch if created_batch is not None else (instance,)
    if not sources or instance is not sources[-1]:
        return
    views = observed_model._base_manager.db_manager(using).in_bulk(row.pk for row in sources)
    for source in sources:
        if (view := views.get(source.pk)) is not None:
            publish_change(view, action="update", update_fields=update_fields)


def _on_delete(sender: type[Model], instance: Model, **kwargs: Any) -> None:
    publish_change(instance, action="delete", update_fields=None)
