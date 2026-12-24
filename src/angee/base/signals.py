"""Model-lifecycle signals, per-model receiver binding and write observation.

Write observation is transport-neutral: an owner's write becomes one
:class:`ModelChange`, delivered robustly to local observers
(:data:`change_published`) and then to adapters (:data:`change_observed`),
such as GraphQL's change feeds, inside the writing transaction. An adapter's
failure fails the write; its delivery is queued robustly on commit.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from types import MappingProxyType
from typing import Any
from uuid import UUID, uuid4

from django.apps import AppConfig, apps
from django.db import connections, router, transaction
from django.db.models import Field, JSONField, Model, QuerySet
from django.db.models.signals import class_prepared, post_delete, post_save
from django.dispatch import Signal

logger = logging.getLogger(__name__)

pre_merge = Signal()
"""Enter addon-owned contexts around one record fold (survivor, join, contexts).

``contexts`` is the fold's ExitStack. Receivers may enter a context there;
its cleanup runs after the fold, including when validation or a write fails.
"""

bulk_updated = Signal()
"""An owning bulk verb changed a batch of rows (instances, update_fields).

Observers receive persisted rows without pretending they were individually saved:
the queryset already owns history and authorization for the write.
"""


def send_bulk_update(
    *, sender: type[Model], instances: Iterable[Model], update_fields: Iterable[str],
) -> None:
    """Deliver one persisted batch to every observer, logging receiver failures."""

    for receiver, response in bulk_updated.send_robust(
        sender=sender, instances=tuple(instances), update_fields=frozenset(update_fields),
    ):
        if isinstance(response, Exception):
            logger.error(
                "bulk_updated receiver %r failed for %s.", receiver, sender._meta.label,
                exc_info=(type(response), response, response.__traceback__),
            )


pre_grant_write = Signal()
"""Enter invariant contexts around admitted changes (grants, revocations, origin, contexts, using).

Like ``pre_merge``, ``contexts`` is the writer's ExitStack, inside its transaction.
Receivers may lock before the write and validate the resulting reach before commit.
"""


record_access_granted = Signal()
"""A direct record relation was granted (instance, relation, subject, origin).

Receivers run inside the native relationship write transaction. The subject
is the normalized SubjectRef.
"""


record_access_revoked = Signal()
"""A direct record relation was revoked (instance, relation, subject, origin).

The subject is the normalized native SubjectRef. Receivers run synchronously
inside the relationship write transaction, including for an absent tuple.
"""


def send_created_batch(
    *, sender: type[Model], instances: Iterable[Model], using: str, **kwargs: Any,
) -> None:
    """Send every native creation event, carrying the immutable persisted batch.

    Batch-aware observers act on its final send; all ordinary receivers still
    receive each instance. Callers finish initialization and actor binding first.
    """

    rows = tuple(instances)
    for instance in rows:
        post_save.send(
            sender=sender, instance=instance, created=True, raw=False, using=using,
            update_fields=None, created_batch=rows, **kwargs,
        )


def migrated_model(*, app_config: AppConfig, using: str, app_label: str, model_name: str) -> type[Model] | None:
    """Return the model a ``post_migrate`` receiver may work on now, or ``None``.

    Django sends ``post_migrate`` for every app on every migrate, test databases
    included, so a receiver acts once: on its own app's signal, for the connection
    the router writes the model to, and only while migrations have created the
    model's table (not after migrating back past it).
    """

    if app_config.label != app_label:
        return None
    try:
        model = apps.get_model(app_label, model_name)
    except LookupError:
        return None
    if using != router.db_for_write(model) or not router.allow_migrate_model(using, model):
        return None
    return model if has_table(using, model) else None


def has_table(using: str, model: type[Model]) -> bool:
    """Return whether migrations have created ``model``'s table on the ``using`` connection."""

    connection = connections[using]
    with connection.cursor() as cursor:
        return model._meta.db_table in connection.introspection.table_names(cursor)


def connect_for_models(
    signal: Signal,
    receiver: Callable[..., Any],
    *,
    applies: Callable[[type[Model]], bool],
    dispatch_uid: str,
    prepare: Callable[[type[Model]], None] | None = None,
) -> None:
    """Connect ``receiver`` to each concrete model ``applies`` admits, now and as models prepare.

    A model signal receiver connected without a sender listens to every model, and a
    delete receiver of that kind stops Django from deleting any table's rows in bulk:
    the collector loads each row to send it. Owners bind to the models they concern
    instead. Proxies bind too, since a delete through a proxy queryset sends the proxy.
    Historical migration models never bind.
    """

    def bind(model: type[Model]) -> None:
        if model._meta.abstract or model._meta.apps is not apps or not applies(model):
            return
        if prepare is not None:
            prepare(model)
        signal.connect(receiver, sender=model, dispatch_uid=f"{dispatch_uid}.{model._meta.label_lower}")

    for model in apps.get_models():
        bind(model)
    # Models prepared after app population (test-defined records, for one) bind as they finalize.
    class_prepared.connect(
        lambda sender, **_kwargs: bind(sender), dispatch_uid=f"{dispatch_uid}.class_prepared", weak=False,
    )


def starts_delete(instance: Model, origin: Model | QuerySet[Any] | None) -> bool:
    """Return whether a delete starts at ``instance``, from the ``origin`` Django's collector names.

    Where a row sits in its delete, as ``AngeeModel.delete_blocker(cascaded=)``
    takes it: a ``pre_delete`` receiver passes ``cascaded=not starts_delete(instance,
    origin)``. An instance delete starts at its own row (the origin's concrete model
    and key; its multi-table parents are cascaded). The collector does not say which
    rows a queryset selected, so for a queryset origin every row of its model counts
    as a start, one only a cascade reaches (a self-referencing key) included. A delete
    without an origin (a hand-built ``Collector``) starts at every row.
    """

    if origin is None:
        return True
    if isinstance(origin, QuerySet):
        return isinstance(instance, origin.model)
    return instance._meta.concrete_model is origin._meta.concrete_model and instance.pk == origin.pk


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

    coalesced_from: str | None = None
    """The label of the model whose batch write this row's observation stands for, or ``None``.

    Set when a bulk update is coalesced onto the rows its readers observe
    (``AngeeModel.change_batch_targets``): the row itself was not written, a
    row derived from it was. An observer that reacts to writes of the row's own
    columns skips such an observation. A muted block's replay
    (:meth:`MutedChanges.publish`) observes each collected row as a full update
    and does not carry it.
    """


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

_mute_depth: ContextVar[int] = ContextVar("angee_change_mute_depth", default=0)

_PUBLISH_CHUNK = 500
"""How many collected rows of one model :meth:`MutedChanges.publish` reads back at a time."""


class MutedChanges:
    """The rows a collecting :func:`mute_changes` kept from observation, held as keys and observed once on request.

    It holds ``(concrete model label, pk)`` keys per database, deduplicated, and
    never an instance or a payload, so a large block keeps no rows in memory. A key
    joins when its write's transaction commits (``transaction.on_commit``): a block,
    or a savepoint inside it, that rolled back contributes nothing.
    """

    def __init__(self) -> None:
        self._keys: defaultdict[str, set[tuple[str, Any]]] = defaultdict(set)
        self._databases: set[str] = set()

    def _suppressed(self, instance: Model) -> None:
        """Keep the key of one muted write, once its transaction commits."""

        using = instance._state.db or router.db_for_write(type(instance), instance=instance)
        key = ((instance._meta.concrete_model or type(instance))._meta.label, instance.pk)
        self._databases.add(using)
        transaction.on_commit(partial(self._keys[using].add, key), using=using)

    def publish(self) -> None:
        """Observe each collected row once, as a full update, after the outermost transaction commits.

        Registered through ``transaction.on_commit``: called inside a transaction it
        waits for the outermost commit, and called outside one it runs at once,
        after every write it collected has committed. Each database's rows are read
        back by model, in ``(model label, pk)`` order and :data:`_PUBLISH_CHUNK` at a
        time, and observed through :func:`publish_change`, so each passes every
        adapter's own gate. A row deleted inside the block has no live row to gate
        and is not observed.
        """

        for using in sorted(self._databases):
            transaction.on_commit(partial(self._publish, using), using=using)

    def _publish(self, using: str) -> None:
        pks: defaultdict[str, list[Any]] = defaultdict(list)
        for label, pk in self._keys.pop(using, set()):
            pks[label].append(pk)
        for label in sorted(pks):
            manager = apps.get_model(label)._base_manager.db_manager(using)
            ordered = sorted(pks[label])
            for start in range(0, len(ordered), _PUBLISH_CHUNK):
                for row in manager.filter(pk__in=ordered[start:start + _PUBLISH_CHUNK]).order_by("pk"):
                    publish_change(row, action="update", update_fields=None)


_collecting: ContextVar[MutedChanges | None] = ContextVar("angee_change_collecting", default=None)

_IMMUTABLE_VALUE_TYPES = frozenset({date, datetime, time, timedelta, Decimal, UUID})
"""Immutable field value types a deep copy would rebuild; builtin scalars it already returns as they are."""


def changes_muted() -> bool:
    """Whether the current owner suppresses local observation and transport."""

    return _mute_depth.get() > 0


@contextmanager
def mute_changes(*, collect: MutedChanges | None = None) -> Iterator[None]:
    """Suppress per-row change observation for the duration of the block.

    A bulk teardown deleting thousands of rows would otherwise observe each one,
    and every adapter would probe and queue transport per row. Reentrant and
    context-local: it never touches the shared signal registry, so it is safe
    under concurrent requests. A coarse change the caller still wants observed
    (the purged root's own row) runs outside the block.

    With ``collect`` the block also keeps the key of every row it suppressed, as
    its transaction commits, and the caller observes each once later with
    :meth:`MutedChanges.publish`; a write that asked for no transport
    (``broadcast=False``) stays muted. The innermost mute decides: an ordinary mute
    nested inside a collecting one collects nothing, since its caller publishes
    its own summary.
    """

    token = _mute_depth.set(_mute_depth.get() + 1)
    collecting = _collecting.set(collect)
    try:
        yield
    finally:
        _collecting.reset(collecting)
        _mute_depth.reset(token)


def publish_change(
    instance: Model, *, action: str, update_fields: Iterable[str] | None, broadcast: bool = True,
    coalesced_from: str | None = None,
) -> None:
    """Observe one owner write: local observers first, then transport adapters.

    ``coalesced_from`` names the model whose batch write this observation of
    ``instance`` stands for (:attr:`ModelChange.coalesced_from`).
    """

    if changes_muted():
        if broadcast and (collector := _collecting.get()) is not None:
            collector._suppressed(instance)
        return
    # models.identity declares models, which need a ready app registry; this
    # signals module stays importable before apps load.
    from angee.base.models.identity import public_id_of

    fields = tuple(sorted(str(name) for name in update_fields)) if update_fields is not None else None
    values = None
    if fields is not None:
        columns = {name: field for field in instance._meta.concrete_fields for name in (field.name, field.attname)}
        values = MappingProxyType(
            {name: _captured_value(instance, columns[name]) for name in fields if name in columns}
        )
    payload = ModelChange(
        model=instance._meta.label, id=public_id_of(instance), action=action, occurrence_id=uuid4().hex,
        changed_fields=fields, instance=instance, changed_values=values, broadcasts=broadcast,
        coalesced_from=coalesced_from,
    )
    for receiver, response in change_published.send_robust(sender=type(instance), payload=payload):
        if isinstance(response, Exception):
            logger.error(
                "change_published receiver %r failed for %s %s.", receiver, payload.model, payload.id,
                exc_info=(type(response), response, response.__traceback__),
            )
    change_observed.send(sender=type(instance), payload=payload)


def _captured_value(instance: Model, field: Field[Any, Any]) -> Any:
    """Return ``value`` as an observation captures it: a copy unless no receiver can mutate it."""

    value = getattr(instance, field.attname)
    if type(value) in _IMMUTABLE_VALUE_TYPES:
        return value
    try:
        return deepcopy(value)
    except RecursionError:
        # deepcopy spends multiple Python frames per container. A JSONField can
        # still round-trip an accepted value through its own storage codecs.
        if not isinstance(field, JSONField):
            raise
        return json.loads(json.dumps(value, cls=field.encoder), cls=field.decoder)


def publish_bulk_update(
    sender: type[Model], *, instances: Iterable[Model], update_fields: Iterable[str],
    broadcast: bool = True, **kwargs: Any,
) -> None:
    """Observe an owner's bounded batch write (:data:`bulk_updated`) row by row.

    An Angee model may coalesce the batch onto the rows its readers observe
    through its declared ``AngeeModel.change_batch_targets``; those rows are
    observed as full updates that name the batch's model in
    :attr:`ModelChange.coalesced_from`.
    """

    if changes_muted() and _collecting.get() is None:
        return
    # models.base declares models, which need a ready app registry; this
    # signals module stays importable before apps load.
    from angee.base.models.base import AngeeModel

    coalesce = sender.change_batch_targets if issubclass(sender, AngeeModel) else None
    fields: Iterable[str] | None = update_fields
    coalesced_from = None
    if coalesce is not None:
        instances = coalesce(instances, update_fields=update_fields)
        fields, coalesced_from = None, sender._meta.label
    for instance in instances:
        publish_change(
            instance, action="update", update_fields=fields, broadcast=broadcast, coalesced_from=coalesced_from,
        )


def connect_observers(model: type[Model], *, include_parents: bool = False) -> None:
    """Observe ``model``'s native saves, deletes and bulk updates.

    With ``include_parents``, a write through an MTI parent class is observed as
    a write of ``model``'s row too. Connecting an already observed model is a
    no-op: one dispatch uid per model.
    """

    uid = f"angee-changes-{model._meta.label}"
    bulk_updated.connect(publish_bulk_update, sender=model, weak=False, dispatch_uid=f"{uid}-bulk")
    receiver = partial(_on_save, observed_model=model)
    for sender in (model, *model._meta.get_parent_list()) if include_parents else (model,):
        # Django sends only the saved class's signal, including parent writes.
        post_save.connect(
            receiver, sender=sender, weak=False,
            dispatch_uid=f"{uid}-save" if sender is model else f"{uid}-save-{sender._meta.label}",
        )
    post_delete.connect(_on_delete, sender=model, weak=False, dispatch_uid=f"{uid}-delete")


def disconnect_observers(model: type[Model]) -> bool:
    """Disconnect ``model``'s observation, including parent mirrors; return whether any was wired."""

    uid = f"angee-changes-{model._meta.label}"
    disconnected = post_save.disconnect(sender=model, dispatch_uid=f"{uid}-save")
    for parent in model._meta.get_parent_list():
        disconnected = post_save.disconnect(
            sender=parent, dispatch_uid=f"{uid}-save-{parent._meta.label}",
        ) or disconnected
    disconnected = post_delete.disconnect(sender=model, dispatch_uid=f"{uid}-delete") or disconnected
    disconnected = bulk_updated.disconnect(sender=model, dispatch_uid=f"{uid}-bulk") or disconnected
    return bool(disconnected)


def _on_save(
    sender: type[Model], instance: Model, *, observed_model: type[Model], created: bool = False,
    update_fields: Iterable[str] | None = None, raw: bool = False, using: str | None = None,
    created_batch: tuple[Model, ...] | None = None, **kwargs: Any,
) -> None:
    """Observe each row; an inherited view reads a creation batch once, on its final send.

    The view is read on the database Django saved to.
    """

    if raw:
        return
    instances: Iterable[Model] = (instance,)
    if type(instance) is not observed_model:
        sources = created_batch if created_batch is not None else (instance,)
        if not sources or instance is not sources[-1]:
            return
        rows = observed_model._base_manager.db_manager(using).in_bulk(row.pk for row in sources)
        instances = (rows[row.pk] for row in sources if row.pk in rows)
        created = False
    for row in instances:
        publish_change(row, action="create" if created else "update", update_fields=update_fields)


def _on_delete(sender: type[Model], instance: Model, **kwargs: Any) -> None:
    """Observe a delete while the row's identity is still available."""

    publish_change(instance, action="delete", update_fields=None)
