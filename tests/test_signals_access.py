"""Tests for change publishers, audit stamping, and read gates."""

from __future__ import annotations

import datetime
import decimal
import importlib
import logging
import sys
import textwrap
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
import strawberry
import strawberry_django
from django.apps import AppConfig
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.checks.registry import registry
from django.db import connection, models, transaction
from django.db.models.signals import post_save
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils import timezone
from rebac import actor_context, anonymous_actor, system_context, to_object_ref, to_subject_ref
from strawberry import auto
from strawberry_django.fields.types import field_type_map

from angee.base import signals
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeModel
from angee.base.models.identity import public_id_for
from angee.base.models.timestamps import TimestampMixin
from angee.base.refs import RecordRef
from angee.base.serialization import json_safe
from angee.base.signals import send_created_batch
from angee.base.testing.packages import write_addon_distribution
from angee.graphql import access, publishing
from angee.graphql.access import ChangeReadGate
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.data.metadata import readable_model_field_names
from angee.graphql.events import ChangePayload, ChangeRelatedRecord
from angee.graphql.field_types import register_field_type
from angee.graphql.mixins import ChangeBroadcastMixin
from angee.graphql.schema import DEFAULT_SCHEMA_NAME, GraphQLSchemas
from angee.graphql.subscriptions import changes
from angee.graphql.testing import capture_broadcasts
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_platform_admin, create_user
from angee.storage.testing import PNG_BYTES, proxy_upload
from angee.storage.testing import drive as drive
from angee.storage.testing import image_drive as image_drive
from tests.mtidemo.models import MtiChild, MtiParent
from tests.tables import model_tables


@pytest.fixture(autouse=True)
def isolate_system_check_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep manual app-ready calls from registering checks beyond their test."""

    monkeypatch.setattr(registry, "registered_checks", set(registry.registered_checks))
    monkeypatch.setattr(registry, "deployment_checks", set(registry.deployment_checks))


def payload(**overrides: object) -> dict[str, object]:
    """Return a baseline change payload with optional overrides."""

    data: dict[str, object] = {
        "model": "auth.Group",
        "id": "1",
        "action": "update",
        "changed_fields": ["name"],
        "changed_values": {"name": "editors"},
    }
    data.update(overrides)
    return data


def _receiver_count(signal: Any, dispatch_uid: str) -> int:
    """Return receivers connected with ``dispatch_uid``."""

    return sum(1 for receiver in signal.receivers if receiver[0][0] == dispatch_uid)


@pytest.mark.django_db(transaction=True)
@isolate_apps()
def test_audit_mixin_stamps_from_rebac_actor_inside_save() -> None:
    """Audit fields are stamped by the model save chain, including partial saves."""

    GlobalUser = get_user_model()

    class User(models.Model):
        """Isolated registry reference to the installed user table."""

        id = models.BigAutoField(primary_key=True)

        class Meta:
            app_label = "iam"
            db_table = GlobalUser._meta.db_table
            managed = False

    class AuditStamped(TimestampMixin, AuditMixin, models.Model):
        """Concrete audit model used to test model-owned stamping."""

        id = models.CharField(max_length=32, primary_key=True)
        name = models.CharField(max_length=64)

        class Meta:
            """Django model options for the test model."""

            app_label = "auth"

    creator = GlobalUser.objects.create_user(username="audit-creator")
    editor = GlobalUser.objects.create_user(username="audit-editor")

    with model_tables((AuditStamped,)):
        with actor_context(creator):
            row = AuditStamped.objects.create(id="known", name="first")
        row.refresh_from_db()
        assert row.created_by_id == creator.pk
        assert row.updated_by_id == creator.pk
        previous_updated_at = timezone.now() - datetime.timedelta(days=1)
        AuditStamped.objects.filter(pk=row.pk).update(updated_at=previous_updated_at)
        row.refresh_from_db()

        with actor_context(editor):
            row.name = "second"
            row.save(update_fields={"name"})
        row.refresh_from_db()
        assert row.created_by_id == creator.pk
        assert row.updated_by_id == editor.pk
        assert row.updated_at > previous_updated_at


def test_connect_publishers_is_idempotent() -> None:
    """A model is connected to change publishers once."""

    publishing.connect_publishers(Group)
    publishing.connect_publishers(Group)

    assert _receiver_count(post_save, "angee-changes-auth.Group-save") == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("include_parents", [True, False])
@pytest.mark.parametrize("size", [1, 25])
def test_publisher_parent_views_are_explicit(
    monkeypatch: pytest.MonkeyPatch, include_parents: bool, size: int,
) -> None:
    """Child views mirror parent writes; native observers publish only the saved class."""
    with isolate_apps():
        class Parent(models.Model):
            name = models.CharField(max_length=50)

            class Meta:
                app_label = "change_views"

        class Child(Parent):
            class Meta:
                app_label = "change_views"

        assert readable_model_field_names(SimpleNamespace(
            model=Child,
            fields=(SimpleNamespace(readable=True, model_field_name="name"),),
        )) == frozenset({"name"})
        sent = []

        def observe(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
            sent.append((sender, payload))

        with model_tables((Parent, Child)):
            publishing.connect_publishers(Child, readable_fields=("name",), include_parents=include_parents)
            signals.change_published.connect(observe, weak=False, dispatch_uid="tests.publisher_parent_views")
            try:
                child = Child.objects.create(name="Before")
                assert len(sent) == 1 and sent[0][0] is Child
                sent.clear()
                parent = Parent.objects.get(pk=child.pk)
                parent.name = "After"
                parent.save(update_fields=("name",))
                if include_parents:
                    assert len(sent) == 1
                    assert sent[0][0] is Child
                    assert sent[0][1].changed_values == {"name": "After"}
                else:
                    assert sent == []
                sent.clear()
                missing = Parent.objects.create(name="No child")
                assert sent == []
                children = [Child.objects.create(name=f"Batched {index}") for index in range(size)]
                parents = [Parent.objects.get(pk=row.pk) for row in children] + [missing]
                sent.clear()
                with CaptureQueriesContext(connection) as captured:
                    send_created_batch(sender=Parent, instances=parents, using=connection.alias)
                assert len(captured) == int(include_parents)
                assert [(model, event.id, event.action, event.changed_values) for model, event in sent] == (
                    [(Child, str(row.pk), "update", None) for row in children]
                    if include_parents else []
                )
                assert [event.instance.name for _model, event in sent] == (
                    [row.name for row in children] if include_parents else []
                )
                sent.clear()
                with CaptureQueriesContext(connection) as captured:
                    send_created_batch(sender=Child, instances=children, using=connection.alias)
                assert len(captured) == 0
                assert [(model, event.id, event.action) for model, event in sent] == [
                    (Child, str(row.pk), "create") for row in children
                ]
            finally:
                signals.change_published.disconnect(dispatch_uid="tests.publisher_parent_views")
                publishing.disconnect_publishers(Child)


@pytest.mark.django_db(transaction=True)
def test_a_child_without_a_feed_publishes_on_its_ancestors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A write through an MTI child without a feed publishes as its nearest feed's row; its delete is the parent's."""
    monkeypatch.setattr(publishing.transaction, "on_commit", lambda callback, **kwargs: callback())
    publishing.connect_publishers(MtiParent, readable_fields=("title",))
    try:
        assert publishing.change_feed(MtiChild) is MtiParent
        with capture_broadcasts() as sent, system_context(reason="test child feed"):
            child = MtiChild.objects.create(title="Before")
            child.title = "After"
            child.save(update_fields=("title",))
            child_id = public_id_for(MtiParent, child.pk)
            child.delete()
        assert [(event["model"], event["id"], event["action"]) for event in sent] == [
            ("mtidemo.MtiParent", child_id, action) for action in ("create", "update", "delete")
        ]
        assert sent[1]["changed_values"] == {"title": "After"}
    finally:
        publishing.disconnect_publishers(MtiParent)


@pytest.fixture
def group_feed() -> Any:
    """Declare Django's auth group a transport feed for one test, with chosen readable fields."""

    declared: list[type[models.Model]] = []

    def declare(model: type[models.Model] = Group, readable_fields: Any = ()) -> None:
        publishing.connect_publishers(model, readable_fields=readable_fields)
        declared.append(model)

    yield declare
    for model in declared:
        publishing.disconnect_publishers(model)


def test_publish_uses_public_id_and_changed_values(
    monkeypatch: pytest.MonkeyPatch, group_feed: Any,
) -> None:
    """A feed's transport builds JSON-safe payloads with stable public IDs."""

    sent: list[tuple[type[models.Model], dict[str, Any]]] = []

    def broadcast(
        model: type[models.Model],
        event: dict[str, Any],
    ) -> None:
        """Capture a broadcast payload."""

        sent.append((model, event))

    monkeypatch.setattr(
        publishing.transaction,
        "on_commit",
        lambda callback, **kwargs: callback(),
    )
    group_feed(readable_fields=("name",))
    group = Group(id=7, name="editors")

    with capture_broadcasts(observer=broadcast):
        signals.publish_change(group, action="update", update_fields=("name",))

    assert len(sent) == 1
    occurrence_id = sent[0][1].pop("occurrence_id")
    assert isinstance(occurrence_id, str) and occurrence_id
    assert sent == [
        (
            Group,
            {
                "model": "auth.Group",
                "id": "7",
                "action": "update",
                "changed_fields": ["name"],
                "changed_values": {"name": "editors"},
            },
        )
    ]


def test_observation_without_a_feed_queues_no_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local observers see every owner write; only a declared feed reaches the channel layer."""

    payloads: list[signals.ModelChange] = []
    callbacks: list[Any] = []

    def receiver(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        payloads.append(payload)

    monkeypatch.setattr(publishing.transaction, "on_commit", lambda callback, **kwargs: callbacks.append(callback))
    signals.change_published.connect(receiver, sender=Group, dispatch_uid="tests.observation_without_a_feed")
    try:
        signals.publish_change(Group(id=7, name="local"), action="update", update_fields=("name",))
    finally:
        signals.change_published.disconnect(sender=Group, dispatch_uid="tests.observation_without_a_feed")

    assert [(payload.model, payload.id, payload.changed_values) for payload in payloads] == [
        ("auth.Group", "7", {"name": "local"}),
    ]
    assert callbacks == []


def test_readable_fields_provider_resolves_only_for_observable_partial_updates(
    monkeypatch: pytest.MonkeyPatch, group_feed: Any,
) -> None:
    """Suppressed and value-free events do not force readable-field metadata."""

    resolutions: list[str] = []
    callbacks: list[Any] = []

    def readable_fields() -> tuple[str, ...]:
        resolutions.append("resolved")
        return ("name",)

    class SilentGroup(ChangeBroadcastMixin, Group):
        class Meta:
            proxy = True
            app_label = "auth"

        def broadcasts_changes(self) -> bool:
            return False

    monkeypatch.setattr(publishing.transaction, "on_commit", lambda callback, **kwargs: callbacks.append(callback))
    group_feed(readable_fields=readable_fields)
    group_feed(SilentGroup, readable_fields=readable_fields)
    group = Group(id=7, name="editors")

    signals.publish_change(group, action="create", update_fields=None)
    signals.publish_change(group, action="update", update_fields=None)
    signals.publish_change(group, action="delete", update_fields=None)
    post_save.send(sender=Group, instance=group, raw=True, created=False, update_fields=("name",))
    with signals.mute_changes():
        signals.publish_change(group, action="update", update_fields=("name",))
    signals.publish_change(SilentGroup(id=8, name="hidden"), action="update", update_fields=("name",))

    assert resolutions == []
    assert len(callbacks) == 3

    signals.publish_change(group, action="update", update_fields=("name",))

    assert resolutions == ["resolved"]
    assert len(callbacks) == 4


def test_partial_update_payload_is_captured_before_commit(
    monkeypatch: pytest.MonkeyPatch, group_feed: Any,
) -> None:
    """The commit callback retains values captured when the write was observed."""

    callbacks: list[Any] = []
    monkeypatch.setattr(publishing.transaction, "on_commit", lambda callback, **kwargs: callbacks.append(callback))
    group_feed(readable_fields=lambda: ("name",))
    group = Group(id=9, name="before")

    with capture_broadcasts() as sent:
        signals.publish_change(group, action="update", update_fields=("name",))
        group.name = "after"
        assert sent == []
        callbacks[0]()

    assert sent[0]["changed_values"] == {"name": "before"}


def test_local_observer_changes_do_not_leak_into_transport_values(
    monkeypatch: pytest.MonkeyPatch, group_feed: Any,
) -> None:
    """Values are captured before local observers run, so their edits never reach the wire."""

    def rename(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        payload.instance.name = "renamed by an observer"

    monkeypatch.setattr(publishing.transaction, "on_commit", lambda callback, **kwargs: callback())
    group_feed(readable_fields=("name",))
    signals.change_published.connect(rename, sender=Group, dispatch_uid="tests.local_observer_rename")
    try:
        with capture_broadcasts() as sent:
            signals.publish_change(Group(id=9, name="written"), action="update", update_fields=("name",))
    finally:
        signals.change_published.disconnect(sender=Group, dispatch_uid="tests.local_observer_rename")

    assert sent[0]["changed_values"] == {"name": "written"}


@pytest.mark.django_db(transaction=True)
def test_commit_broadcast_failure_is_logged_without_escaping(
    caplog: pytest.LogCaptureFixture, group_feed: Any,
) -> None:
    """Django's robust callback can name and log a failed transport after commit."""

    def fail(model: Any, payload: Any) -> None:
        raise RuntimeError("Transport unavailable")

    group_feed()
    with capture_broadcasts(observer=fail), transaction.atomic():
        signals.publish_change(Group(id=9, name="committed"), action="update", update_fields=None)
    assert "Transport unavailable" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_local_commit_effects_precede_transport_for_one_occurrence(
    group_feed: Any,
) -> None:
    """A local observer and the transport share one occurrence; local commit effects run first."""

    order: list[tuple[str, str]] = []

    def receiver(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        assert sender is Group
        transaction.on_commit(lambda: order.append(("local", payload.occurrence_id)))

    group_feed(readable_fields=("name",))
    signals.change_published.connect(receiver, dispatch_uid="tests.local_commit_effects_precede_transport")
    try:
        with (
            capture_broadcasts(observer=lambda model, event: order.append(("transport", event["occurrence_id"]))),
            transaction.atomic(),
        ):
            signals.publish_change(Group(id=8, name="reviewers"), action="update", update_fields=("name",))
            assert order == []
    finally:
        signals.change_published.disconnect(dispatch_uid="tests.local_commit_effects_precede_transport")

    assert [stage for stage, _ in order] == ["local", "transport"]
    assert order[0][1] == order[1][1]


def test_publish_change_keeps_silent_rows_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local observers see silent rows; the feed's broadcast policy still gates transport."""

    class SilentRow(ChangeBroadcastMixin, models.Model):
        """Concrete row that opts out of generic change publication."""

        name = models.CharField(max_length=40)

        class Meta:
            app_label = "auth"

        def broadcasts_changes(self) -> bool:
            return False

    payloads: list[signals.ModelChange] = []

    def receiver(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        del sender, kwargs
        payloads.append(payload)

    monkeypatch.setattr(publishing.transaction, "on_commit", lambda callback, **kwargs: callback())
    publishing.connect_publishers(SilentRow)
    signals.change_published.connect(
        receiver,
        dispatch_uid="tests.publish_change_suppresses_non_broadcasting_rows",
    )
    try:
        with capture_broadcasts() as broadcasts:
            row = SilentRow(id=1, name="hidden")
            signals.publish_change(row, action="update", update_fields=("name",))
    finally:
        signals.change_published.disconnect(
            dispatch_uid="tests.publish_change_suppresses_non_broadcasting_rows",
        )
        publishing.disconnect_publishers(SilentRow)

    assert len(payloads) == 1
    assert payloads[0].instance == row
    assert broadcasts == []


@pytest.mark.django_db
def test_related_records_project_without_view_expansion() -> None:
    """Hook references reach the wire one-to-one; widening to inherited views is the hook's choice."""

    from tests.mtidemo.models import MtiParent

    class ConcernGroup(AngeeModel):
        name = models.CharField(max_length=40)

        class Meta:
            app_label = "auth"

        def change_related_records(self) -> tuple[RecordRef, ...]:
            return (RecordRef.from_model(MtiParent, 5),)

    class WireConcernGroup(AngeeModel):
        name = models.CharField(max_length=40)

        class Meta:
            app_label = "auth"

        def change_related_records(self) -> tuple[ChangeRelatedRecord, ...]:
            return (ChangeRelatedRecord(MtiParent._meta.label, "5"),)

    with CaptureQueriesContext(connection) as captured:
        payload = ChangePayload.from_instance(ConcernGroup(id=1, name="concern"), action="update", update_fields=None)
    assert payload.related_records == (ChangeRelatedRecord(MtiParent._meta.label, public_id_for(MtiParent, 5)),)
    assert captured.captured_queries == []
    with pytest.raises(TypeError, match="RecordRef"):
        ChangePayload.from_instance(WireConcernGroup(id=2, name="wire"), action="update", update_fields=None)


@pytest.mark.django_db(transaction=True)
def test_a_broken_feed_projection_fails_the_write(group_feed: Any) -> None:
    """A related-records hook that breaks its contract aborts the save that observed it."""

    class BrokenConcernGroup(AngeeModel):
        name = models.CharField(max_length=40)

        class Meta:
            app_label = "auth"

        def change_related_records(self) -> tuple[str, ...]:
            return ("not-a-record-ref",)

    group_feed(BrokenConcernGroup, readable_fields=("name",))
    with model_tables((BrokenConcernGroup,)), system_context(reason="tests.broken_feed"):
        with pytest.raises(TypeError, match="RecordRef"), transaction.atomic():
            BrokenConcernGroup.objects.create(name="broken-feed")
        assert not BrokenConcernGroup.objects.filter(name="broken-feed").exists()


def test_publish_change_robust_receivers_log_and_continue(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing receiver is logged and does not starve later receivers or adapters."""

    calls: list[str] = []

    def failing_receiver(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        del sender, payload, kwargs
        calls.append("failing")
        raise RuntimeError("receiver exploded")

    def later_receiver(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        del sender, payload, kwargs
        calls.append("later")

    def adapter(sender: type[models.Model], payload: signals.ModelChange, **kwargs: object) -> None:
        del sender, payload, kwargs
        calls.append("adapter")

    signals.change_published.connect(failing_receiver, dispatch_uid="tests.publish_change.failing")
    signals.change_published.connect(later_receiver, dispatch_uid="tests.publish_change.later")
    signals.change_observed.connect(adapter, dispatch_uid="tests.publish_change.adapter")
    try:
        with caplog.at_level(logging.ERROR, logger="angee.base.signals"):
            signals.publish_change(Group(id=10, name="ops"), action="update", update_fields=("name",))
    finally:
        signals.change_published.disconnect(dispatch_uid="tests.publish_change.failing")
        signals.change_published.disconnect(dispatch_uid="tests.publish_change.later")
        signals.change_observed.disconnect(dispatch_uid="tests.publish_change.adapter")

    assert calls == ["failing", "later", "adapter"]
    assert "change_published receiver" in caplog.text
    assert "receiver exploded" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_prebuilt_publishers_do_not_build_schemas_on_first_partial_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finalized named-schema aliases become eager fields before any model writes."""

    class ReadyPublished(models.Model):
        """Concrete model exposed as a changes-capable resource by a fake discovery."""

        name = models.CharField(max_length=40)
        code = models.CharField(max_length=40, default="initial")
        secret = models.CharField(max_length=40, default="hidden")

        class Meta:
            app_label = "auth"

    @strawberry.type
    class ReadyQuery:
        ready: bool = True

    @strawberry_django.type(ReadyPublished)
    class ReadyPublishedPublicType:
        id: auto
        name: auto = strawberry_django.field(name="display_name")

    @strawberry_django.type(ReadyPublished)
    class ReadyPublishedInternalType:
        id: auto
        code: auto = strawberry_django.field(name="reference_code")

    public_resource = hasura_model_resource(
        ReadyPublishedPublicType,
        model=ReadyPublished,
        name="ready_published_public",
        filterable=("id", "name"),
        sortable=("name",),
        aggregatable=("id",),
        public_id_field="id",
        insert=False,
        update=False,
        delete=False,
    )
    internal_resource = hasura_model_resource(
        ReadyPublishedInternalType,
        model=ReadyPublished,
        name="ready_published_internal",
        filterable=("id", "code"),
        sortable=("code",),
        aggregatable=("id",),
        public_id_field="id",
        insert=False,
        update=False,
        delete=False,
    )

    schemas = GraphQLSchemas(
        [
            SchemaAddon(
                {
                    "public": {
                        "subscription": (changes(ReadyPublished, field="readyPublishedChanged"),),
                        "types": (ReadyPublishedPublicType, *public_resource.types),
                        "query": (ReadyQuery, public_resource.query),
                    },
                    "internal": {
                        "types": (ReadyPublishedInternalType, *internal_resource.types),
                        "query": (internal_resource.query,),
                    },
                }
            )
        ]
    )

    with model_tables((ReadyPublished,)), capture_broadcasts() as payloads:
        projection = schemas.render_publishers()
        monkeypatch.setattr(schemas, "build", lambda *args: pytest.fail("write rebuilt schema"))
        monkeypatch.setattr(publishing.transaction, "on_commit", lambda callback, **kwargs: callback())
        publishing.disconnect_publishers(ReadyPublished)
        try:
            publishing.connect_change_publishers(projection)
            row = ReadyPublished.objects.create(name="ready")
            row.name = "updated"
            row.code = "second"
            row.secret = "still hidden"
            row.save(update_fields=("name", "code", "secret"))
        finally:
            publishing.disconnect_publishers(ReadyPublished)

        assert [payload["model"] for payload in payloads] == ["auth.ReadyPublished"] * 2
        assert [payload["action"] for payload in payloads] == ["create", "update"]
        assert payloads[0]["changed_values"] is None
        assert payloads[1]["changed_values"] == {"code": "second", "name": "updated"}
        assert tuple(sorted(schemas._builds)) == ("internal", "public")


def test_publisher_projection_waits_for_registered_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compose finalizes publisher resources after app-owned field registration."""

    class LateRegisteredDecimalField(models.DecimalField):
        """Value field whose GraphQL type is registered after publisher discovery."""

    class LateValuePublished(models.Model):
        """Change-published model carrying a late-registered value field."""

        name = models.CharField(max_length=40)
        amount = LateRegisteredDecimalField(max_digits=8, decimal_places=2)

        class Meta:
            app_label = "auth"

    @strawberry_django.type(LateValuePublished)
    class LateValuePublishedType:
        id: auto
        name: auto
        amount: auto

    @strawberry.type
    class LateValueQuery:
        placeholder: str = "ok"

    schemas = GraphQLSchemas(
        [
            SchemaAddon(
                {
                    "public": {
                        "query": (LateValueQuery,),
                        "subscription": (changes(LateValuePublished, field="lateValuePublishedChanged"),),
                        "types": (LateValuePublishedType,),
                    }
                }
            )
        ]
    )
    prior = field_type_map.pop(LateRegisteredDecimalField, None)
    publishing.disconnect_publishers(LateValuePublished)
    try:
        register_field_type(LateRegisteredDecimalField, decimal.Decimal)
        sdl = schemas.build(DEFAULT_SCHEMA_NAME).as_str()
        assert schemas.render_publishers() == {LateValuePublished._meta.label_lower: []}
    finally:
        publishing.disconnect_publishers(LateValuePublished)
        if prior is None:
            field_type_map.pop(LateRegisteredDecimalField, None)
        else:
            field_type_map[LateRegisteredDecimalField] = prior

    assert "amount: Decimal!" in sdl


def test_alias_imported_changes_declaration_connects_publisher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Publisher derivation follows changes() metadata, not source syntax."""

    class AliasPublished(models.Model):
        """Change-published model declared through an aliased changes import."""

        name = models.CharField(max_length=40)

        class Meta:
            app_label = "auth"

    module_name = "alias_graphql_app"
    package_dir = tmp_path / module_name
    package_dir.mkdir()
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (package_dir / "schema.py").write_text(
        textwrap.dedent(
            """
            from __future__ import annotations

            import strawberry
            from django.apps import apps

            from angee.graphql.subscriptions import changes as publish

            AliasPublished = apps.get_model("auth", "AliasPublished")

            @strawberry.type
            class Query:
                ready: bool = True

            schemas = {
                "public": {
                    "query": [Query],
                    "subscription": [publish(AliasPublished, field="aliasPublishedChanged")],
                },
            }
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module(module_name)
    addon = AppConfig(module_name, module)
    addon.path = str(package_dir)
    write_addon_distribution(package_dir , module_name, depends_on=())
    schemas = GraphQLSchemas((addon,))
    publishing.disconnect_publishers(AliasPublished)
    try:
        monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
        from angee.graphql.apps import GraphQLConfig

        GraphQLConfig("graphql", importlib.import_module("angee.graphql")).ready()
        assert schemas._builds == {}
        publishing.connect_change_publishers(schemas.render_publishers())
        assert _receiver_count(post_save, "angee-changes-auth.AliasPublished-save") == 1
        assert schemas.render_publishers() == {AliasPublished._meta.label_lower: []}
    finally:
        publishing.disconnect_publishers(AliasPublished)
        sys.modules.pop(f"{module_name}.schema", None)
        sys.modules.pop(module_name, None)


def test_bare_ready_defers_declarations_to_explicit_source_projection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Bare source hosts explicitly project only after all app ready callbacks."""

    class LateReadyPublished(models.Model):
        name = models.CharField(max_length=40)

        class Meta:
            app_label = "auth"

    module_name = "later_ready_graphql_app"
    package_dir = tmp_path / module_name
    package_dir.mkdir()
    (package_dir / "__init__.py").write_text("events = []\n", encoding="utf-8")
    (package_dir / "schema.py").write_text(
        textwrap.dedent(
            """
            import strawberry
            from django.apps import apps

            from angee.graphql.subscriptions import changes
            from . import events

            events.append("schema-import")
            LateReadyPublished = apps.get_model("auth", "LateReadyPublished")

            @strawberry.type
            class Query:
                ready: bool = True

            schemas = {
                "public": {
                    "query": [Query],
                    "subscription": [
                        changes(LateReadyPublished, field="lateReadyPublishedChanged")
                    ],
                },
            }
            """
        ),
        encoding="utf-8",
    )
    write_addon_distribution(package_dir , module_name, depends_on=())
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module(module_name)

    class LaterReadyConfig(AppConfig):
        def ready(self) -> None:
            module.events.append("addon-ready")

    addon = LaterReadyConfig(module_name, module)
    addon.path = str(package_dir)
    schemas = GraphQLSchemas((addon,))
    publishing.disconnect_publishers(LateReadyPublished)
    try:
        monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
        from angee.graphql.apps import GraphQLConfig

        GraphQLConfig("graphql", importlib.import_module("angee.graphql")).ready()

        assert module.events == []
        assert schemas._builds == {}
        addon.ready()
        assert module.events == ["addon-ready"]
        assert schemas.render_publishers() == {LateReadyPublished._meta.label_lower: []}
        assert module.events == ["addon-ready", "schema-import"]
        [resource] = schemas.resources("public")
        assert resource.roots.changes_name == "lateReadyPublishedChanged"
    finally:
        publishing.disconnect_publishers(LateReadyPublished)
        sys.modules.pop(f"{module_name}.schema", None)
        sys.modules.pop(module_name, None)


@pytest.mark.django_db
def test_change_payload_reads_fk_ids_without_fetching_relations() -> None:
    """Changed relation fields publish raw local ids without loading objects."""

    class EventParent(models.Model):
        """Parent model for relation payload tests."""

        name = models.CharField(max_length=64)

        class Meta:
            """Django model options for the test model."""

            app_label = "auth"

    class EventChild(models.Model):
        """Child model whose FK update should stay query-free."""

        parent = models.ForeignKey(EventParent, on_delete=models.CASCADE)

        class Meta:
            """Django model options for the test model."""

            app_label = "auth"

    child = EventChild(id=1, parent_id=42)

    with CaptureQueriesContext(connection) as captured:
        payload = ChangePayload.from_instance(
            child,
            action="update",
            update_fields=("parent",),
            readable_fields=("parent", "parent_id"),
        )

    assert len(captured) == 0
    assert payload.changed_fields == ("parent",)
    assert payload.changed_values == {"parent": 42}


def test_json_safe_normalizes_nested_values() -> None:
    """Change payload values are converted to JSON-safe primitives."""

    when = datetime.datetime(2026, 5, 31, 12, 0, 0)

    assert json_safe({"when": [when]}) == {"when": ["2026-05-31T12:00:00"]}


def test_change_read_gate_passes_non_rebac_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Models without a REBAC resource type stream unchanged."""

    monkeypatch.setattr(access, "model_resource_type", lambda model: "")

    gate = ChangeReadGate(Group, anonymous_actor())

    event = gate.filter(payload())

    assert event is not None
    assert event.action == "update"
    assert event.changed_fields == ["name"]


def test_change_read_gate_uses_payload_resource_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subscription gating uses the REBAC id while exposing the public id."""

    checked: list[str] = []

    monkeypatch.setattr(access, "model_resource_type", lambda model: "group")
    monkeypatch.setattr(access, "gated_read_fields", lambda model: frozenset())
    monkeypatch.setattr(access, "backend", lambda: object())

    def check(*args: object, **kwargs: object) -> SimpleNamespace:
        checked.append(kwargs["resource"].resource_id)
        return SimpleNamespace(allowed=True)

    monkeypatch.setattr(access, "check_field_access", check)

    gate = ChangeReadGate(Group, anonymous_actor())
    event = gate.filter(payload(id="public-id", resource_id="rebac-id"))

    assert event is not None
    assert event.id == "public-id"
    assert checked == ["rebac-id"]


def test_change_read_gate_drops_unreadable_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows the actor cannot read are hidden."""

    monkeypatch.setattr(access, "model_resource_type", lambda model: "group")
    monkeypatch.setattr(access, "backend", lambda: object())
    monkeypatch.setattr(
        access,
        "check_field_access",
        lambda *args, **kwargs: SimpleNamespace(allowed=False),
    )

    gate = ChangeReadGate(Group, anonymous_actor())

    assert gate.filter(payload()) is None


def test_change_read_gate_requires_a_live_readable_substitute_file(drive: Any, image_drive: Any) -> None:
    """A signed-in reader can see the changed drive, but its event is gated by the selected file."""

    file = proxy_upload(drive, PNG_BYTES)
    resource = to_object_ref(file)
    change = ChangePayload.from_instance(image_drive, action="update", update_fields=None)
    gated = replace(change, read_resource_type=resource.resource_type, read_resource_id=resource.resource_id)
    outsider = ChangeReadGate(type(image_drive), to_subject_ref(create_user("feed-outsider")))
    assert outsider.filter(change) is not None
    assert outsider.filter(gated) is None

    owner = ChangeReadGate(type(image_drive), to_subject_ref(drive.alice))
    event = owner.filter(gated)
    assert event is not None and event.id == change.id
    admin = ChangeReadGate(type(image_drive), to_subject_ref(create_platform_admin("feed-admin")))
    assert admin.filter(gated) is not None
    with system_context(reason="tests.feed.purge"):
        type(file)._base_manager.get(pk=file.pk).purge()
        assert not type(file)._base_manager.filter(pk=file.pk).exists()
    assert owner.filter(gated) is None
    assert admin.filter(gated) is None


def test_change_read_gate_redacts_denied_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Field-gated values are redacted when their field action denies."""

    monkeypatch.setattr(access, "model_resource_type", lambda model: "group")
    monkeypatch.setattr(access, "gated_read_fields", lambda model: frozenset({"secret"}))
    monkeypatch.setattr(access, "backend", lambda: object())
    actions: list[str] = []
    batches: list[tuple[frozenset[str], tuple[str, ...]]] = []

    def check(*args: object, **kwargs: object) -> SimpleNamespace:
        """Record the row check used by the subscription gate."""

        actions.append(kwargs["action"])
        return SimpleNamespace(allowed=True)

    def visible(**kwargs: Any) -> dict[str, frozenset[str]]:
        """Record the one field batch; the actor reads no gated field."""

        batches.append((kwargs["fields"], tuple(kwargs["resource_ids"])))
        return {name: frozenset() for name in kwargs["fields"]}

    monkeypatch.setattr(access, "check_field_access", check)
    monkeypatch.setattr(access, "visible_id_sets", visible)
    gate = ChangeReadGate(Group, anonymous_actor())

    event = gate.filter(
        payload(
            changed_fields=["name", "secret"],
            changed_values={"name": "editors", "secret": "hidden"},
        )
    )

    assert event is not None
    assert event.changed_fields == ["name"]
    assert event.changed_values == {"name": "editors"}
    assert actions == ["read"]
    assert batches == [(frozenset({"secret"}), ("1",))]


def test_change_read_gate_keeps_allowed_field_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Field-gated values remain in live payloads when the actor may read them."""

    monkeypatch.setattr(access, "model_resource_type", lambda model: "group")
    monkeypatch.setattr(access, "gated_read_fields", lambda model: frozenset({"secret"}))
    monkeypatch.setattr(access, "backend", lambda: object())
    actions: list[str] = []

    def check(*args: object, **kwargs: object) -> SimpleNamespace:
        """Record the row check used by the subscription gate."""

        actions.append(kwargs["action"])
        return SimpleNamespace(allowed=True)

    def visible(**kwargs: Any) -> dict[str, frozenset[str]]:
        """Every supplied row holds every gated field."""

        return {name: frozenset(kwargs["resource_ids"]) for name in kwargs["fields"]}

    monkeypatch.setattr(access, "check_field_access", check)
    monkeypatch.setattr(access, "visible_id_sets", visible)
    gate = ChangeReadGate(Group, anonymous_actor())

    event = gate.filter(
        payload(
            changed_fields=["name", "secret"],
            changed_values={"name": "editors", "secret": "visible"},
        )
    )

    assert event is not None
    assert event.changed_fields == ["name", "secret"]
    assert event.changed_values == {"name": "editors", "secret": "visible"}
    assert actions == ["read"]


def test_publisher_projection_validates_before_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed later entry never leaves earlier signal connections behind."""

    wired = []
    monkeypatch.setattr(publishing, "connect_publishers", lambda *args, **kwargs: wired.append(args))
    with pytest.raises(publishing.ImproperlyConfigured, match="model labels and field lists"):
        publishing.connect_change_publishers({"auth.group": ["name"], "auth.user": "username"})
    assert wired == []
