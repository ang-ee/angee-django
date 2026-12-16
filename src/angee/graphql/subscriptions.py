"""GraphQL subscription surfaces for model change events."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator
from typing import Any

import strawberry
from asgiref.sync import sync_to_async
from django.db import close_old_connections, models
from rebac import current_actor

from angee.graphql.access import ChangeReadGate
from angee.graphql.constants import CHANGE_GROUP_RENEW_SECONDS
from angee.graphql.data.contracts import DataResourceRoots, DataResourceTypeNames
from angee.graphql.data.metadata import (
    DataResourceContribution,
    attach_data_resource_contribution,
    resource_wire_field_name,
)
from angee.graphql.events import ChangeEvent, ChangePayload
from angee.graphql.publishing import bind_subscriber_loop, change_channel_layer, change_group

logger = logging.getLogger(__name__)


def changes(
    model: type[models.Model],
    *,
    field: str,
    read_gate: type[ChangeReadGate] | None = None,
) -> type:
    """Return a subscription surface streaming read-gated changes to ``model``."""

    label = model._meta.label
    gate_type = read_gate or ChangeReadGate

    async def resolve(
        self: object,
        info: strawberry.Info,
    ) -> AsyncGenerator[ChangeEvent, None]:
        """Yield read-gated change events for one subscriber."""

        del self
        del info
        actor = current_actor()
        if actor is None:
            return
        # The gate work stays on the general sync executor so subscriptions can
        # filter concurrently. The wrappers bracket that thread's ORM work with
        # Django's connection lifecycle because long-lived subscriptions do not
        # ride the normal request boundary.
        gate = await sync_to_async(_change_read_gate, thread_sensitive=False)(
            model,
            actor,
            gate_type,
        )
        async for payload in subscribe(model):
            event = await sync_to_async(_filter_change_event, thread_sensitive=False)(gate, payload)
            if event is not None:
                yield event

    resolve.__name__ = field
    namespace = {field: strawberry.subscription(resolver=resolve, name=field)}
    surface = type(f"{model.__name__}Subscription", (), namespace)
    surface.__doc__ = f"Live changes to {label}."
    surface = strawberry.type(surface)
    return attach_data_resource_contribution(
        surface,
        DataResourceContribution(
            model=model,
            model_label=model._meta.label,
            roots=DataResourceRoots(changes_name=resource_wire_field_name(surface, field)),
            type_names=DataResourceTypeNames(),
            capabilities=("changes",),
        ),
    )


def _change_read_gate(
    model: type[models.Model],
    actor: Any,
    read_gate: type[ChangeReadGate] = ChangeReadGate,
) -> ChangeReadGate:
    """Build a read gate in a sync worker with healthy Django connections."""

    close_old_connections()
    try:
        return read_gate(model, actor)
    finally:
        close_old_connections()


def _filter_change_event(gate: ChangeReadGate, payload: Any) -> ChangeEvent | None:
    """Filter one change payload in a sync worker with healthy Django connections."""

    close_old_connections()
    try:
        return gate.filter(payload)
    finally:
        close_old_connections()


async def subscribe(
    model: type[models.Model],
    *,
    ready: asyncio.Event | None = None,
) -> AsyncGenerator[ChangePayload, None]:
    """Yield model changes; signal ``ready`` after subscribing, before a caller's snapshot.

    Payloads are unfiltered. Callers must read through their actor's row scope.
    A change publisher must be connected for this model, normally through a
    ``changes(...)`` declaration. Without a channel layer this raises immediately.
    """

    async with contextlib.aclosing(subscribe_group(change_group(model), ready=ready)) as stream:
        async for payload in stream:
            yield ChangePayload.from_mapping(payload)


async def subscribe_group(
    group: str,
    *,
    ready: asyncio.Event | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Own channel membership, lease renewal and cleanup for a change stream.

    Payloads are unfiltered; the subscribing surface owns authorization.
    """

    layer = change_channel_layer()
    if layer is None:
        raise RuntimeError("Model changes require a channel layer.")
    channel = await layer.new_channel()

    async def renew_lease() -> None:
        # Membership is a lease: a process that dies without discarding (a
        # restart) lets it expire instead of leaving a dead member for a day.
        while True:
            await asyncio.sleep(CHANGE_GROUP_RENEW_SECONDS)
            try:
                await layer.group_add(group, channel)
            except Exception:
                logger.warning("Renewing the %s change subscription failed.", group, exc_info=True)

    with bind_subscriber_loop(layer):
        await layer.group_add(group, channel)
        renewal = asyncio.create_task(renew_lease(), name=f"angee-change-lease:{group}")
        try:
            if ready is not None:
                ready.set()
            while True:
                message = await layer.receive(channel)
                payload = message.get("payload")
                if payload:
                    yield payload
        finally:
            # Stop renewing before leaving, so an in-flight renewal cannot re-add.
            renewal.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renewal
            await layer.group_discard(group, channel)
