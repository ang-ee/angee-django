"""Selective Django receiver registration and delete-origin classification."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.apps import apps
from django.db.models import Model, QuerySet
from django.db.models.signals import class_prepared
from django.dispatch import Signal


pre_grant_write = Signal()
"""Enter invariant contexts around admitted changes (grants, revocations, origin, contexts, using).

Like ``pre_merge``, ``contexts`` is the writer's ExitStack, inside its transaction.
Receivers may lock before the write and validate the resulting reach before commit.
"""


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
