"""Tests for ``changes`` model-change subscriptions and REBAC gating."""

from __future__ import annotations

import asyncio
import contextlib
import json
import multiprocessing
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast

import pytest
import strawberry
import strawberry_django
from asgiref.sync import async_to_sync, sync_to_async
from channels.layers import InMemoryChannelLayer
from channels.testing import WebsocketCommunicator
from channels_redis.core import RedisChannelLayer
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.db.models.signals import post_save
from django.test import override_settings
from rebac import (
    RelationshipTuple,
    actor_context,
    anonymous_actor,
    current_actor,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.graphql.strawberry import RebacChannelsConsumerMixin
from rebac.roles import grant as grant_role
from rebac.roles import revoke as revoke_role
from strawberry_django.utils.requests import get_request
from tests.scopedemo.models import FactoryDoc, Scope, ScopedDoc

from angee.base.deadlines import bounded_effects
from angee.base.serialization import MAX_JSON_DOCUMENT_DEPTH
from angee.base.signals import publish_change
from angee.graphql import access, publishing, subscriptions
from angee.graphql.actions import session_user
from angee.graphql.consumers import AngeeGraphQLWSConsumer
from angee.graphql.events import ChangeEvent, ChangePayload, ChangeRelatedRecord
from angee.graphql.mixins import ChangeBroadcastMixin
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.subscriptions import changes
from angee.graphql.testing import capture_broadcasts
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam import schema as iam_schema
from angee.iam.identity import user_display_label, user_label
from angee.iam.models import UserAccountAction
from angee.iam.schema import IAMQuery
from angee.iam.testing import create_platform_admin
from angee.timeline import schema as timeline_schema

ANON = anonymous_actor()
SubscriptionResolver = Callable[
    [object, object],
    AsyncGenerator[ChangeEvent, None],
]


def _payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "model": "auth.Group",
        "id": "1",
        "action": "update",
        "changed_fields": ["name"],
        "changed_values": {"name": "x"},
    }
    payload.update(overrides)
    return payload


def _subscription_resolver(surface: type) -> SubscriptionResolver:
    """Return the generated subscription resolver from ``surface``."""

    definition = getattr(surface, "__strawberry_definition__")
    field = definition.fields[0]
    return cast(SubscriptionResolver, field.base_resolver.wrapped_func)


def _receiver_count(signal: Any, dispatch_uid: str) -> int:
    """Return receivers connected with ``dispatch_uid``."""

    return sum(1 for receiver in signal.receivers if receiver[0][0] == dispatch_uid)


def test_changes_builds_a_named_subscription_field() -> None:
    """``changes`` exposes one subscription field without wiring publishers."""

    receiver_count = _receiver_count(post_save, "angee-changes-auth.Group-save")
    surface = changes(Group, field="groupChanged")

    @strawberry.type
    class Query:
        @strawberry.field
        def ok(self) -> bool:
            return True

    sdl = strawberry.Schema(query=Query, subscription=surface).as_str()
    assert "groupChanged: ChangeEvent!" in sdl
    assert _receiver_count(post_save, "angee-changes-auth.Group-save") == receiver_count


def test_schema_build_does_not_wire_change_publishers_from_subscription_metadata() -> None:
    """Building a schema is not the publisher-connection side effect."""

    dispatch_uid = "angee-changes-auth.Group-save"
    was_connected = _receiver_count(post_save, dispatch_uid) > 0
    post_save.disconnect(sender=Group, dispatch_uid=dispatch_uid)

    @strawberry.type
    class Query:
        @strawberry.field
        def ok(self) -> bool:
            return True

    try:
        surface = changes(Group, field="groupChanged")
        GraphQLSchemas(
            [
                SchemaAddon(
                    {
                        "public": {
                            "query": (Query,),
                            "subscription": (surface,),
                        }
                    }
                )
            ]
        ).build("public")
        assert _receiver_count(post_save, dispatch_uid) == 0
    finally:
        if was_connected:
            publishing.connect_publishers(Group)
        else:
            post_save.disconnect(sender=Group, dispatch_uid=dispatch_uid)


def test_subscribe_yields_broadcast_payloads(monkeypatch) -> None:
    """A payload sent to the model group reaches an active subscriber."""

    layer = InMemoryChannelLayer()
    monkeypatch.setattr(subscriptions, "change_channel_layer", lambda: layer)

    async def scenario() -> ChangePayload:
        ready = asyncio.Event()
        stream = subscriptions.subscribe(Group, ready=ready)
        pending = asyncio.ensure_future(stream.__anext__())
        await asyncio.wait_for(ready.wait(), timeout=1)
        await layer.group_send(
            publishing.change_group(Group),
            {"type": "angee.change", "payload": _payload(id="7")},
        )
        try:
            return await asyncio.wait_for(pending, timeout=1)
        finally:
            await stream.aclose()

    payload = asyncio.run(scenario())
    assert payload.id == "7"


def test_subscribe_requires_a_channel_layer(monkeypatch) -> None:
    monkeypatch.setattr(subscriptions, "change_channel_layer", lambda: None)

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="require a channel layer"):
            await subscriptions.subscribe(Group).__anext__()

    asyncio.run(scenario())


def test_subscription_renews_its_group_lease_and_releases_it_on_close(monkeypatch) -> None:
    """A live subscriber keeps refreshing membership; closing cancels renewal and leaves."""

    layer = InMemoryChannelLayer()
    monkeypatch.setattr(subscriptions, "change_channel_layer", lambda: layer)
    monkeypatch.setattr(subscriptions, "CHANGE_GROUP_RENEW_SECONDS", 0.02)
    group = publishing.change_group(Group)

    async def scenario() -> tuple[float, float, dict[str, float], int]:
        stream = subscriptions.subscribe(Group)
        pending = asyncio.ensure_future(stream.__anext__())
        await asyncio.sleep(0.01)
        (joined,) = layer.groups[group].values()
        await asyncio.sleep(0.1)
        (renewed,) = layer.groups[group].values()
        pending.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pending
        await stream.aclose()
        renewals = [task for task in asyncio.all_tasks() if task.get_name().startswith("angee-change-lease:")]
        return joined, renewed, dict(layer.groups.get(group, {})), len(renewals)

    joined, renewed, remaining, renewals = asyncio.run(scenario())
    assert renewed > joined
    assert remaining == {}
    assert renewals == 0


def test_subscription_resolver_gates_events_through_sync_adapter(
    monkeypatch,
) -> None:
    """Gate construction and filtering do not use the shared thread-sensitive executor."""

    closed_connections: list[str] = []
    thread_flags: list[bool] = []

    async def subscribe(model: type[Group]):
        """Yield one payload without touching the channel layer."""

        assert model is Group
        yield _payload(id="9")

    class Gate:
        """Gate stub that returns a visible event for any payload."""

        def __init__(self, model: type[Group], actor: object) -> None:
            assert model is Group
            assert actor == ANON

        def filter(self, payload: dict[str, object]) -> ChangeEvent:
            return ChangeEvent.from_payload(payload)

    def sync_adapter(
        func: Callable[..., object],
        *,
        thread_sensitive: bool,
    ) -> Callable[..., Awaitable[object]]:
        """Record each offloaded call's thread-sensitivity, then run it."""

        thread_flags.append(thread_sensitive)

        async def wrapper(*args: object) -> object:
            return func(*args)

        return wrapper

    monkeypatch.setattr(subscriptions, "subscribe", subscribe)
    monkeypatch.setattr(subscriptions, "ChangeReadGate", Gate)
    monkeypatch.setattr(
        subscriptions,
        "close_old_connections",
        lambda: closed_connections.append("close"),
        raising=False,
    )
    monkeypatch.setattr(
        subscriptions,
        "sync_to_async",
        sync_adapter,
        raising=False,
    )
    surface = changes(Group, field="groupChanged")
    resolver = _subscription_resolver(surface)

    async def scenario() -> list[ChangeEvent]:
        events: list[ChangeEvent] = []
        info = SimpleNamespace(context={"actor": ANON})
        with actor_context(ANON):
            async for event in resolver(object(), info):
                events.append(event)
        return events

    events = asyncio.run(scenario())

    # One gate construction + one payload filter, both on the general sync executor.
    assert thread_flags == [False, False]
    assert closed_connections == ["close", "close", "close", "close"]
    assert [event.id for event in events] == [strawberry.ID("9")]


def test_subscription_resolver_uses_current_actor(monkeypatch) -> None:
    """Subscription gating reads the ambient REBAC actor."""

    seen: list[object] = []

    async def subscribe(model: type[Group]):
        """Yield one payload without touching the channel layer."""

        assert model is Group
        yield _payload(id="10")

    class Gate:
        """Gate stub that records the actor it gates for."""

        def __init__(self, model: type[Group], actor: object) -> None:
            assert model is Group
            self.actor = actor

        def filter(self, payload: dict[str, object]) -> ChangeEvent:
            seen.append((self.actor, current_actor()))
            return ChangeEvent.from_payload(payload)

    monkeypatch.setattr(subscriptions, "subscribe", subscribe)
    monkeypatch.setattr(subscriptions, "ChangeReadGate", Gate)
    surface = changes(Group, field="groupChanged")
    resolver = _subscription_resolver(surface)

    async def scenario() -> list[ChangeEvent]:
        events: list[ChangeEvent] = []
        info = SimpleNamespace(context={})
        with actor_context(ANON):
            async for event in resolver(object(), info):
                events.append(event)
        return events

    events = asyncio.run(scenario())

    assert seen == [(ANON, ANON)]
    assert [event.id for event in events] == [strawberry.ID("10")]


def test_subscription_resolver_denies_without_current_actor(
    monkeypatch,
) -> None:
    """A subscription with no ambient actor yields no change events."""

    calls: list[object] = []

    async def subscribe(model: type[Group]):
        """Yield one payload without touching the channel layer."""

        assert model is Group
        yield _payload(id="11")

    class Gate:
        """Gate stub that fails the test if no-actor subscriptions reach it."""

        def __init__(self, model: type[Group], actor: object) -> None:
            self.actor = actor

        def filter(self, payload: dict[str, object]) -> ChangeEvent:
            calls.append(payload)
            return ChangeEvent.from_payload(payload)

    monkeypatch.setattr(subscriptions, "subscribe", subscribe)
    monkeypatch.setattr(subscriptions, "ChangeReadGate", Gate)
    surface = changes(Group, field="groupChanged")
    resolver = _subscription_resolver(surface)

    async def scenario() -> list[ChangeEvent]:
        events: list[ChangeEvent] = []
        info = SimpleNamespace(context={})
        async for event in resolver(object(), info):
            events.append(event)
        return events

    events = asyncio.run(scenario())

    assert events == []
    assert calls == []


def test_change_occurrence_identity_round_trips_and_legacy_payloads_remain_unidentified() -> None:
    payload = ChangePayload(
        model="tests.Row",
        id="1",
        action="update",
        occurrence_id="change-1",
        related_records=(ChangeRelatedRecord(model="tests.Parent", id="parent-1"),),
    )
    assert ChangePayload.from_mapping(payload.as_message()).occurrence_id == "change-1"
    assert ChangePayload.from_mapping(payload.as_message()).related_records == payload.related_records
    assert ChangePayload.from_mapping({"model": "tests.Row", "id": "1", "action": "update"}).occurrence_id is None
    assert payload.redacted({"secret"}).occurrence_id == "change-1"


def test_change_gate_omits_an_unreadable_related_parent(monkeypatch) -> None:
    """A readable child event never discloses a parent outside the actor's read scope."""

    gate = object.__new__(access.ChangeReadGate)
    gate.actor = ANON
    monkeypatch.setattr(access.apps, "get_model", lambda label: ScopedDoc)
    scopes = []

    def unreadable(model, public_id, *, queryset):
        assert model is ScopedDoc
        assert queryset.model is ScopedDoc
        scopes.append(queryset)
        return None

    monkeypatch.setattr(access, "instance_from_public_id", unreadable)
    change = ChangePayload(
        model="tests.Child",
        id="child-1",
        action="update",
        related_records=(ChangeRelatedRecord(model="tests.Parent", id="parent-1"),),
    )
    assert gate._filter_related_records(change).related_records == ()
    assert len(scopes) == 1


def test_publish_respects_broadcasts_changes_optout(monkeypatch) -> None:
    """A declared feed keeps opted-out rows off the subscription transport.

    The emission mirror of a read scope that hides rows: a model isolates some rows
    (record chatter) to a record-scoped surface, so their changes never reach the
    generic ``changes`` subscription — checked while the instance is live, so it
    holds for deletes too. A row without the hook broadcasts by default.
    """

    class OptOutGroup(ChangeBroadcastMixin, Group):
        """Feed row carrying only the broadcast opt-out decision."""

        class Meta:
            proxy = True
            app_label = "auth"

        def broadcasts_changes(self) -> bool:
            return self.name != "hidden"

    # Run the on_commit callback inline so the (non-)broadcast is observable now.
    monkeypatch.setattr(publishing.transaction, "on_commit", lambda callback, **kwargs: callback())
    publishing.connect_publishers(OptOutGroup)
    publishing.connect_publishers(Group)
    try:
        with capture_broadcasts() as sent:
            publish_change(OptOutGroup(id=1, name="hidden"), action="update", update_fields=None)
            assert sent == []

            publish_change(OptOutGroup(id=2, name="shown"), action="delete", update_fields=None)
            assert [(event["id"], event["action"]) for event in sent] == [("2", "delete")]

            # A feed row with no hook keeps the default broadcast behavior.
            publish_change(Group(id=3, name="plain"), action="create", update_fields=None)
            assert [(event["id"], event["action"]) for event in sent] == [("2", "delete"), ("3", "create")]
    finally:
        publishing.disconnect_publishers(OptOutGroup)
        publishing.disconnect_publishers(Group)


@pytest.mark.parametrize(
    ("debug", "broker", "allow", "safe"),
    [
        (True, "redis://localhost:6379/0", False, False),
        (False, "redis://localhost:6379/0", False, False),
        (True, "redis://localhost:6379/0", True, True),
        (True, None, False, True),
        (False, None, False, False),
        (True, "amqp://guest:guest@localhost//", False, False),
    ],
)
def test_inmemory_channel_layer_requires_brokerless_dev_or_test_opt_in(
    debug: bool,
    broker: str | None,
    allow: bool,
    safe: bool,
) -> None:
    """A host with a Celery broker cannot share an in-memory subscription transport."""

    with override_settings(
        DEBUG=debug,
        CELERY_BROKER_URL=broker,
        ANGEE_GRAPHQL_ALLOW_INMEMORY_CHANNEL_LAYER=allow,
        CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    ):
        if safe:
            assert publishing.change_channel_layer() is not None
        else:
            with pytest.raises(ImproperlyConfigured, match="cannot deliver GraphQL changes across processes"):
                publishing.change_channel_layer()


class PoolCountingLayer(RedisChannelLayer):
    """A channels-redis layer that counts its per-loop connection pools and opens no socket.

    Its ``group_send`` only resolves the client a real send starts with, through
    the layer's own per-loop ``connection``, so each counted pool is one a real
    send would have connected.
    """

    def __init__(self) -> None:
        super().__init__()
        self.pools = 0
        self.sent = 0

    def create_pool(self, index: int) -> Any:
        self.pools += 1
        return super().create_pool(index)

    async def group_send(self, group: str, message: dict[str, Any]) -> None:
        self.connection(self.consistent_hash(group))
        self.sent += 1


def _broadcast_group_change(_: object = None) -> None:
    publishing.broadcast_group("angee.changes.auth.group", _payload())


def test_sync_broadcasts_share_one_redis_connection_pool(monkeypatch) -> None:
    """Broadcasts from sync code, in order or from several threads, reuse one Redis pool.

    channels-redis keeps a connection pool per running event loop, so a fresh loop
    per send would open and drop a Redis connection for every change a worker makes.
    """

    layer = PoolCountingLayer()
    monkeypatch.setattr(publishing, "change_channel_layer", lambda: layer)
    for _ in range(20):
        _broadcast_group_change()
    with ThreadPoolExecutor(max_workers=4) as threads:
        list(threads.map(_broadcast_group_change, range(20)))
    assert (layer.sent, layer.pools) == (40, 1)


# The parent forks with its transport thread running: that is the case under test.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_forked_worker_broadcasts_through_a_pool_of_its_own(monkeypatch) -> None:
    """A prefork child, which inherits the parent's loop but not its thread, opens one pool of its own."""

    layer = PoolCountingLayer()
    monkeypatch.setattr(publishing, "change_channel_layer", lambda: layer)
    _broadcast_group_change()

    def worker(result: Any) -> None:
        for _ in range(5):
            _broadcast_group_change()
        result.put((layer.sent, layer.pools))

    context = multiprocessing.get_context("fork")
    result = context.Queue()
    process = context.Process(target=worker, args=(result,))
    process.start()
    try:
        process.join(10)
        assert process.exitcode == 0
        assert result.get(timeout=2) == (6, 2)
    finally:
        if process.is_alive():
            process.kill()


def test_a_stopped_transport_loop_is_started_again(monkeypatch) -> None:
    """A transport loop that stopped is replaced, with a pool of its own, instead of hanging every later send."""

    layer = PoolCountingLayer()
    monkeypatch.setattr(publishing, "change_channel_layer", lambda: layer)
    _broadcast_group_change()
    stopped = publishing._transport.loop
    assert stopped is not None
    stopped.call_soon_threadsafe(stopped.stop)
    assert publishing._transport.thread is not None
    publishing._transport.thread.join(5)
    _broadcast_group_change()
    assert publishing._transport.loop is not stopped
    assert (layer.sent, layer.pools) == (2, 2)


class StalledLayer(PoolCountingLayer):
    """A shared layer whose send never completes, noting that it was cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.cancelled = threading.Event()

    async def group_send(self, group: str, message: dict[str, Any]) -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


def test_a_send_that_outlasts_the_layer_timeout_is_cancelled(monkeypatch) -> None:
    layer = StalledLayer()
    monkeypatch.setattr(publishing, "change_channel_layer", lambda: layer)
    monkeypatch.setattr(publishing, "CHANNEL_LAYER_SOCKET_TIMEOUT_SECONDS", 0.2)
    with pytest.raises(TimeoutError):
        _broadcast_group_change()
    assert layer.cancelled.wait(5)


class ProcessLocalLayer(InMemoryChannelLayer):
    """An in-memory layer under another name: still process-local."""


@override_settings(
    DEBUG=False, CELERY_BROKER_URL="redis://localhost:6379/0", ANGEE_GRAPHQL_ALLOW_INMEMORY_CHANNEL_LAYER=False,
    CHANNEL_LAYERS={"default": {"BACKEND": f"{__name__}.ProcessLocalLayer"}},
)
def test_any_in_memory_layer_is_refused_where_writers_run_in_another_process() -> None:
    """One predicate decides what is process-local, for the deployment check and for how a change is sent."""

    with pytest.raises(ImproperlyConfigured, match="cannot deliver GraphQL changes across processes"):
        publishing.validate_channel_layer()


def test_ws_consumer_uses_rebac_channels_mixin() -> None:
    """The GraphQL WS consumer delegates actor setup to REBAC."""

    assert issubclass(AngeeGraphQLWSConsumer, RebacChannelsConsumerMixin)


def ping_message(depth: int) -> str:
    """A ``{ ping }`` subscribe message whose extension nests its innermost member in ``depth`` containers."""

    levels = depth - 3
    return (
        '{"id": "1", "type": "subscribe", "payload": {"query": "{ ping }", "extensions": {"x": '
        + "[" * levels + "0" + "]" * levels + "}}}"
    )


async def ping_over_ws(message: str) -> list[dict[str, Any]]:
    """Send ``message`` after the handshake and return what the consumer answers until it closes or completes."""

    @strawberry.type
    class Query:
        @strawberry.field
        def ping(self) -> bool:
            return True

    communicator = WebsocketCommunicator(
        AngeeGraphQLWSConsumer.as_asgi(schema=strawberry.Schema(query=Query)),
        "/graphql",
        subprotocols=["graphql-transport-ws"],
    )
    communicator.scope["user"] = AnonymousUser()
    connected, _subprotocol = await communicator.connect()
    assert connected
    await communicator.send_json_to({"type": "connection_init"})
    assert await communicator.receive_json_from() == {"type": "connection_ack"}
    await communicator.send_to(text_data=message)
    answers: list[dict[str, Any]] = []
    while True:
        output = await communicator.receive_output()
        if output["type"] == "websocket.close":
            await communicator.wait()
            return [*answers, output]
        answers.append(json.loads(output["text"]))
        if answers[-1]["type"] == "complete":
            await communicator.disconnect()
            return answers


def test_ws_message_nested_past_the_document_bound_closes_as_invalid_json() -> None:
    """A level past ``MAX_JSON_DOCUMENT_DEPTH`` gets Strawberry's own close for a message that is not JSON."""

    assert asyncio.run(ping_over_ws(ping_message(MAX_JSON_DOCUMENT_DEPTH + 1))) == [
        {"type": "websocket.close", "code": 4400, "reason": "WebSocket message must be valid JSON"},
    ]


def test_ws_message_at_the_document_bound_is_executed() -> None:
    assert asyncio.run(ping_over_ws(ping_message(MAX_JSON_DOCUMENT_DEPTH))) == [
        {"id": "1", "type": "next", "payload": {"data": {"ping": True}}},
        {"id": "1", "type": "complete"},
    ]


@pytest.mark.django_db(transaction=True)
def test_ws_query_runs_inside_actor_context() -> None:
    """GraphQL-over-WebSocket queries install the connection actor."""

    @strawberry.type
    class Query:
        """Minimal query root for the consumer."""

        @strawberry.field
        def actor_active(self) -> bool:
            """Return whether the ambient actor is installed."""

            return current_actor() == ANON

    async def scenario() -> dict[str, object]:
        application = AngeeGraphQLWSConsumer.as_asgi(schema=strawberry.Schema(query=Query))
        communicator = WebsocketCommunicator(
            application,
            "/graphql",
            subprotocols=["graphql-transport-ws"],
        )
        communicator.scope["user"] = AnonymousUser()
        connected, _subprotocol = await communicator.connect()
        assert connected
        await communicator.send_json_to({"type": "connection_init"})
        assert await communicator.receive_json_from() == {"type": "connection_ack"}
        await communicator.send_json_to(
            {
                "id": "1",
                "type": "subscribe",
                "payload": {"query": "{ actorActive }"},
            }
        )
        payload = await communicator.receive_json_from()
        assert await communicator.receive_json_from() == {
            "id": "1",
            "type": "complete",
        }
        await communicator.disconnect()
        return payload

    result = asyncio.run(scenario())

    assert result == {
        "id": "1",
        "type": "next",
        "payload": {"data": {"actorActive": True}},
    }
    assert current_actor() is None


@pytest.mark.django_db(transaction=True)
@override_settings(ANGEE_TIMELINE_KINDS=[])
def test_ws_queries_refresh_identity_eligibility_and_timeline_admission() -> None:
    """Separate operations on one native consumer never reuse HTTP request memos."""

    users = get_user_model()
    user = users.objects.create_user(
        username="websocket-identity", first_name="WebSocket", last_name="Reader", audience="member",
    )
    target = create_platform_admin("websocket-target", first_name="First", last_name="Label")
    with system_context(reason="test.websocket.timeline_subject"):
        scope = Scope.objects.create(name="WebSocket admission")
        record = FactoryDoc.objects.create(scope=scope, title="Scoped timeline")
        membership = RelationshipTuple(to_object_ref(scope), "direct_member", to_subject_ref(user))
        write_relationships([membership])

    @strawberry.type
    class Query(IAMQuery):
        @strawberry.field
        def session_label(self, info: strawberry.Info) -> str:
            return user_label(session_user(info))

        @strawberry_django.field
        def target_label(self, info: strawberry.Info) -> str | None:
            return user_display_label(target.pk, request=get_request(info))

        @strawberry_django.field
        def target_can_rename(self, info: strawberry.Info) -> bool:
            allowed = iam_schema._account_action_allowed(UserAccountAction.RENAME, info)
            return bool(users._base_manager.filter(pk=target.pk).annotate(allowed=allowed).values_list(
                "allowed", flat=True,
            ).get())

        @strawberry_django.field
        def record_admitted(self, info: strawberry.Info) -> bool:
            try:
                timeline_schema._timeline(info, record._meta.label, strawberry.ID(record.public_id))
            except ValidationError as error:
                assert error.code == "not_found"
                return False
            return True

    schema = GraphQLSchemas([SchemaAddon({"public": {"query": (Query,)}})]).build("public")

    def change_labels_and_policy() -> None:
        with system_context(reason="test.websocket.policy_changed"):
            users._base_manager.filter(pk=target.pk).update(first_name="Second")
            revoke_role(actor=target, role="angee/role:admin")
            grant_role(actor=user, role="angee/role:admin")
            delete_relationship(membership)

    async def scenario() -> list[dict[str, object]]:
        timeout = 10  # bounds a hang, not latency: a long-lived worker's full GC stops the loop over a second
        communicator = WebsocketCommunicator(
            AngeeGraphQLWSConsumer.as_asgi(schema=schema),
            "/graphql/public/",
            subprotocols=["graphql-transport-ws"],
        )
        communicator.scope["user"] = user
        connected, _subprotocol = await communicator.connect(timeout)
        assert connected
        try:
            await communicator.send_json_to({"type": "connection_init"})
            assert await communicator.receive_json_from(timeout) == {"type": "connection_ack"}
            results = []
            for operation in ("before", "after"):
                if operation == "after":
                    await sync_to_async(change_labels_and_policy)()
                await communicator.send_json_to({
                    "id": operation, "type": "subscribe",
                    "payload": {"query": """{
                        current_user { display_name } session_label
                        target_label target_can_rename record_admitted
                    }"""},
                })
                results.append(await communicator.receive_json_from(timeout))
                assert await communicator.receive_json_from(timeout) == {"id": operation, "type": "complete"}
            return results
        finally:
            await communicator.disconnect()

    assert asyncio.run(scenario()) == [
        {"id": operation, "type": "next", "payload": {"data": {
            "current_user": {"display_name": "WebSocket Reader"}, "session_label": "WebSocket Reader",
            "target_label": label, "target_can_rename": eligible, "record_admitted": admitted,
        }}}
        for operation, label, eligible, admitted in (
            ("before", "First Label", False, True), ("after", "Second Label", True, False),
        )
    ]
    assert current_actor() is None


def test_broadcast_deadline_limits_only_opted_in_effects(monkeypatch):
    layer = StalledLayer()
    monkeypatch.setattr(publishing, "change_channel_layer", lambda: layer)
    assert publishing.CHANNEL_LAYER_SOCKET_TIMEOUT_SECONDS == 15
    with bounded_effects(monotonic() + 0.1) as deadline:
        publishing.broadcast_group("bounded", {}, deadline=deadline)
        assert layer.cancelled.wait(2)
        assert deadline.failed == {"broadcast"}
        layer.cancelled.clear()
        publishing.broadcast_group("skipped", {}, deadline=deadline)
        assert not layer.cancelled.is_set()


@pytest.mark.django_db(transaction=True)
def test_deferred_broadcasts_do_not_wait_on_the_exiting_runner_loop(monkeypatch):
    sent = []

    class LocalLayer(InMemoryChannelLayer):
        async def group_send(self, group, message):
            sent.append((message["payload"]["id"], asyncio.get_running_loop()))
            await super().group_send(group, message)

    layer = LocalLayer()
    monkeypatch.setattr(publishing, "change_channel_layer", lambda: layer)
    monkeypatch.setattr(subscriptions, "change_channel_layer", lambda: layer)

    def deferred(pk):
        with publishing.defer_broadcasts():
            publish_change(Group(id=pk), action="create", update_fields=None)

    async def run():
        ready = asyncio.Event()
        async with contextlib.aclosing(subscriptions.subscribe(Group, ready=ready)) as stream:
            pending = asyncio.create_task(anext(stream))
            await asyncio.wait_for(ready.wait(), timeout=1)
            # A worker has no reason to share the subscriber's event loop.
            await asyncio.to_thread(deferred, 1)
            assert (await asyncio.wait_for(pending, timeout=1)).id == "1"
        await sync_to_async(publish_change)(Group(id=2), action="create", update_fields=None)
        await sync_to_async(deferred)(3)
        return asyncio.get_running_loop()

    publishing.connect_publishers(Group)
    try:
        runner = async_to_sync(run)()
        assert sent == [("1", runner), ("2", runner), ("3", publishing._transport.get())]
    finally:
        publishing.disconnect_publishers(Group)


@pytest.mark.django_db(transaction=True)
def test_deferred_broadcasts_only_send_committed_changes_after_exit(monkeypatch):
    sent = []

    def send(group, message):
        sent.append(message["id"])
        if len(sent) == 1:
            raise OSError("unavailable")

    monkeypatch.setattr(publishing, "broadcast_group", send)
    publishing.connect_publishers(Group)
    try:
        with pytest.raises(InterruptedError), publishing.defer_broadcasts():
            with transaction.atomic(), publishing.defer_broadcasts():
                for index in (1, 2, 3):
                    with transaction.atomic():
                        publish_change(Group(id=index), action="create", update_fields=None)
                        if index == 2:
                            transaction.set_rollback(True)
            assert sent == []
            raise InterruptedError
        assert sent == ["1", "3"]
    finally:
        publishing.disconnect_publishers(Group)


@pytest.mark.django_db(transaction=True)
def test_change_broadcast_keeps_its_registration_deadline_through_commit(monkeypatch):
    layer = PoolCountingLayer()
    monkeypatch.setattr(publishing, "change_channel_layer", lambda: layer)
    publishing.connect_publishers(Group)
    try:
        with transaction.atomic():
            with bounded_effects(monotonic() - 1) as deadline:
                publish_change(Group(id=1, name="skipped"), action="create", update_fields=None)
            publish_change(Group(id=2, name="ordinary"), action="create", update_fields=None)
            assert layer.sent == deadline.skipped == 0
        assert layer.sent == deadline.skipped == 1
    finally:
        publishing.disconnect_publishers(Group)
