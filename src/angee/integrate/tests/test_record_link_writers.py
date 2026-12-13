"""Native RecordLink writers own their audited scopes after caller admission."""

from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import transaction
from rebac import actor_context, system_context
from tests.mtidemo.models import MtiChild, MtiParent

from angee.base.models.rules import system_write_reason
from angee.iam.testing import create_user
from angee.integrate.states import LinkStatus, StreamKind, SyncFailureKind
from angee.integrate.testing.records import current_stream, make_integration

RecordLink = apps.get_model("integrate", "RecordLink")
Channel = apps.get_model("messaging", "Channel")


@pytest.fixture
def source(db):
    with system_context(reason="tests.bridge.setup"):
        bridge = make_integration("writer-scope", model=Channel)
        stream = current_stream(bridge, "contacts", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "person:1")
        target = MtiChild.objects.create(title="Target")
    return SimpleNamespace(link=link, target=target, owner=bridge.owner)


@pytest.mark.parametrize("reason", ("tests.bridge.apply", "integrate.stream.sync_failures"))
@pytest.mark.parametrize("pinned", (False, True))
def test_bind_target_pins_its_writer_without_lending_it_to_the_bridge(source, reason, pinned):
    link = source.link
    if pinned:
        link.sudo(reason=reason)
    with system_context(reason=reason), transaction.atomic():
        before = link.history.count()
        RecordLink.objects.bind_target(link, source.target)
        assert link.history.count() == before
        assert system_write_reason(link) == reason
        with pytest.raises(PermissionDenied, match="audited system scope"):
            link.save(update_fields=["source_payload"])
    stored = RecordLink._base_manager.get(pk=link.pk)
    assert stored.target_content_type.model_class() is MtiParent
    assert stored.target_object_id == str(source.target.pk)


@pytest.mark.parametrize("reason", ("tests.bridge.apply", "integrate.stream.sync_failures"))
@pytest.mark.parametrize("pinned", (False, True))
def test_revalidate_pins_its_writer_and_retains_the_application_base(source, reason, pinned):
    link = source.link
    application = RecordLink.objects.promote(
        link, source_payload={"name": "Source"}, source_hash="remote", mapped_payload={},
    )
    RecordLink.objects.tombstone(link)
    if pinned:
        link.sudo(reason=reason)
    with system_context(reason=reason), transaction.atomic():
        before = link.history.count()
        verified = RecordLink.objects.revalidate(link, target=source.target)
        assert verified.status == link.status == LinkStatus.CURRENT
        assert verified.applied_base_id == application.history_id
        assert verified.source_payload == {"name": "Source"}
        assert verified.history.count() == before + 1
        assert system_write_reason(verified) == reason
        RecordLink.objects.revalidate(link, target=source.target)
        assert verified.history.count() == before + 1
        with pytest.raises(PermissionDenied, match="audited system scope"):
            verified.save(update_fields=["source_payload"])
    stored = RecordLink._base_manager.get(pk=link.pk)
    assert stored.target_content_type.model_class() is MtiParent
    assert stored.target_object_id == str(source.target.pk)


@pytest.mark.parametrize("reason", ("tests.bridge.apply", "integrate.stream.sync_failures"))
@pytest.mark.parametrize("outbox", (False, True))
def test_failure_writer_records_from_foreign_scopes(source, reason, outbox):
    link = source.link.sudo(reason=reason)
    with system_context(reason=reason):
        failure = link.record_failure(kind=SyncFailureKind.SEMANTIC, code="invalid", outbox=outbox)
        assert system_write_reason(link) == reason
        assert failure.code == "invalid"
        assert link.status == LinkStatus.FAILED
        with pytest.raises(PermissionDenied, match="audited system scope"):
            link.save(update_fields=["source_payload"])
    stored = RecordLink._base_manager.get(pk=link.pk)
    assert stored.status == LinkStatus.FAILED
    assert stored.failures(open_only=True)[0].code == "invalid"


def test_failure_hook_replaces_a_sticky_reader_scope(source):
    link = source.link
    with system_context(reason="tests.bridge.apply"):
        link.record_failure(kind=SyncFailureKind.SEMANTIC, code="invalid")
        locked = RecordLink.objects.get(pk=link.pk).sudo(reason="integrate.stream.sync_failures")
        locked.inbound[0]["attempts"] = 2
        link.on_sync_state_saved(locked)
        assert system_write_reason(locked) == "integrate.stream.sync_failures"
    assert RecordLink._base_manager.get(pk=link.pk).inbound[0]["attempts"] == 2


@pytest.mark.parametrize("operation", ("bind_target", "revalidate"))
def test_binding_writers_refuse_actor_admission(source, operation):
    with (
        actor_context(source.owner), transaction.atomic(),
        pytest.raises(PermissionDenied, match="trusted application"),
    ):
        getattr(RecordLink.objects, operation)(source.link, target=source.target)
    stored = RecordLink._base_manager.get(pk=source.link.pk)
    assert stored.target_object_id is None
    assert stored.status == LinkStatus.OBSERVED


@pytest.mark.parametrize("allowed", (False, True))
def test_failure_writer_preserves_actor_write_admission(source, allowed):
    actor = source.owner if allowed else create_user("outsider")
    locked = RecordLink._base_manager.get(pk=source.link.pk).with_actor(actor)
    with actor_context(actor):
        if allowed:
            source.link.on_sync_state_saved(locked)
        else:
            with pytest.raises(PermissionDenied):
                source.link.on_sync_state_saved(locked)


@pytest.mark.parametrize("reason", ("tests.bridge.apply", "integrate.stream.sync_failures"))
@pytest.mark.parametrize("manager", ("objects", "_base_manager"))
def test_foreign_scopes_cannot_write_source_evidence_directly(source, reason, manager):
    with system_context(reason=reason), pytest.raises(PermissionDenied, match="audited system scope"):
        getattr(RecordLink, manager).filter(pk=source.link.pk).update(source_payload={"forged": True})
    assert RecordLink._base_manager.get(pk=source.link.pk).source_payload == {}


def test_pin_and_unpin_use_their_native_writer_under_a_foreign_scope(source):
    with system_context(reason="tests.bridge.apply"):
        source.link.pin()
        assert RecordLink.objects.get(pk=source.link.pk).pinned
        source.link.unpin()
        assert not RecordLink.objects.get(pk=source.link.pk).pinned


def test_a_receipt_substantiates_its_own_target_and_its_bound_aggregate_children(source):
    """A record applied to several rows asserts each through the one receipt; other links lend nothing."""

    def key(link):
        stored = RecordLink._base_manager.get(pk=link.pk)
        return (stored.target_content_type_id, stored.target_object_id)

    with system_context(reason="tests.bridge.apply"), transaction.atomic():
        stream = source.link.stream
        bound = MtiChild.objects.create(title="Bound child")
        foreign = MtiChild.objects.create(title="Another record's child")
        child = RecordLink.objects.observe(stream, "person:1:account", parent=source.link)
        RecordLink.objects.observe(stream, "person:1:unbound", parent=source.link)
        other = RecordLink.objects.observe(stream, "person:2")
        other_child = RecordLink.objects.observe(stream, "person:2:account", parent=other)
        RecordLink.objects.bind_target(source.link, source.target)
        RecordLink.objects.bind_target(child, bound)
        RecordLink.objects.bind_target(other_child, foreign)
    receipt = RecordLink._base_manager.get(pk=source.link.pk)
    assert receipt.statement_target_keys() == {key(source.link), key(child)}
    receipt.target_object_id = None
    assert receipt.statement_target_keys() == {key(child)}
    assert RecordLink._base_manager.get(pk=other.pk).statement_target_keys() == {key(other_child)}
