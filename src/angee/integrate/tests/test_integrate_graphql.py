"""Tests for the integrate console GraphQL resource and action surfaces.

The integrate console references iam types (``IntegrationType.credential`` /
``account`` / ``owner``), so these tests build one ``console`` schema folding the
GraphQL, IAM and integration addon parts — the same shape the composer
assembles at runtime — and run over the concrete iam + integrate test tables.

Harness note: source-addon tests use the concrete IAM user model, so ``owner:
ID`` carries the same sqid public id runtime projects pass. Webhook ``secret``
remains write-only: accepted by the Hasura input and absent from the output
projection.
"""

from __future__ import annotations

import importlib
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import httpx2
import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection, transaction
from django.db.models import QuerySet
from django.db.models.signals import post_save
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openai import DefaultHttpxClient, OpenAI
from rebac import PermissionDenied, actor_context, system_context

from angee.base.fields import create_only_selectors
from angee.base.models.identity import public_id_for
from angee.base.testing.tables import store_column
from angee.graphql import records as graphql_records
from angee.graphql.actions import ActionResult, action_guard
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.documents import result_data as _data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_platform_admin as _platform_admin
from angee.integrate.credentials import CredentialKind
from angee.integrate.errors import IntegrationError
from angee.integrate.events import EventKind
from angee.integrate.oauth.errors import ACCOUNT_SWITCH_REFUSED, OAuthFlowError
from angee.integrate.schema import integration_action_guard
from angee.integrate.states import StreamDirection, StreamKind, SyncFailure, SyncFailureKind, SyncFailureStatus
from angee.integrate.testing.records import current_stream, make_integration
from angee.integrate.testing.streams import failure_state
from angee.integrate.webhooks import WebhookDeliveryError
from angee.integrate_vcs.backend import LocalVCSBackend

Channel = apps.get_model("messaging", "Channel")
ConnectionBridge = apps.get_model("integrate_suite", "ConnectionBridge")
Credential = apps.get_model("integrate", "Credential")
ExternalAccount = apps.get_model("integrate", "ExternalAccount")
InferenceModel = apps.get_model("agents", "InferenceModel")
InferenceProvider = apps.get_model("agents", "InferenceProvider")
Integration = apps.get_model("integrate", "Integration")
NotionConnection = apps.get_model("knowledge_integrate_notion", "NotionConnection")
OAuthClient = apps.get_model("integrate", "OAuthClient")
RecordLink = apps.get_model("integrate", "RecordLink")
SyncStream = apps.get_model("integrate", "SyncStream")
VcsBridge = apps.get_model("integrate_vcs", "VcsBridge")
Vendor = apps.get_model("integrate", "Vendor")
WebhookSubscription = apps.get_model("integrate", "WebhookSubscription")

User = get_user_model()
iam_schema = importlib.import_module("angee.iam.schema")
integrate_schema = importlib.import_module("angee.integrate.schema")
integrate_vcs_schema = importlib.import_module("angee.integrate_vcs.schema")
_BRIDGE_SYNCED = str(EventKind.BRIDGE_SYNCED)
"""Raw stored value of one integration event kind (``str`` for clean typing)."""


def test_integration_node_resolves_nested_relations(
    db: None,
) -> None:
    """An integration's nested vendor/credential/owner/account relations resolve for an admin."""

    admin = _platform_admin("conn-node-admin")
    conn = make_integration("conn-node")
    console_schema = _schema()

    resolved = _data(
        execute_schema(
            console_schema,
            """
            query Integration($id: String!) {
              integrations_by_pk(id: $id) {
                lifecycle
                runtime_status
                vendor { slug }
                credential { display_name }
                owner { username }
                account { external_id }
              }
            }
            """,
            {"id": _public_id(conn)},
            user=admin
        )
    )["integrations_by_pk"]
    assert resolved == {
        "lifecycle": "CONNECTED",
        "runtime_status": "OK",
        "vendor": {"slug": "conn-node"},
        # ``make_integration`` builds the OAuth client with ``display_name=slug.title()``,
        # and an OAuth credential's label is its provider's display name (set on create by
        # ``CredentialManager._oauth_credential_name``).
        "credential": {"display_name": "Conn-Node"},
        "owner": {"username": "conn-node-owner"},
        "account": None,
    }


@pytest.mark.parametrize(
    "vendor_name,operator_name,label",
    [
        ("Friendly Vendor", "", "Friendly Vendor (connected)"),
        ("", "", "public-branding (connected)"),
        ("Friendly Vendor", "My connection", "My connection"),
    ],
)
def test_integration_branding_does_not_grant_vendor_read(
    db: None,
    vendor_name: str,
    operator_name: str,
    label: str,
) -> None:
    """An ordinary owner reads public labels while the Vendor catalogue stays refused."""

    integration = make_integration("public-branding", display_name=operator_name)
    owner = integration.owner
    with system_context(reason="test public vendor branding"):
        Vendor.objects.filter(pk=integration.vendor_id).update(display_name=vendor_name)
    with actor_context(owner):
        assert not Vendor.objects.filter(pk=integration.vendor_id).exists()
        with pytest.raises(Vendor.DoesNotExist):
            Vendor.objects.get(pk=integration.vendor_id)
        ordinary = Integration.objects.get(pk=integration.pk)
        assert ordinary.connection_vendor_slug() == "public-branding"
        with CaptureQueriesContext(connection) as repeated, override_settings(REBAC_ALLOW_SUDO=False):
            for _ in range(3):
                assert ordinary.display_label == label
                assert ordinary.connection_vendor_slug() == "public-branding"
                assert str(ordinary) == f"public-branding:{ordinary.public_id}"
        assert len(repeated) == 0
        assert str(ordinary) == f"public-branding:{ordinary.public_id}"
        projected = Integration.objects.annotate(**Integration.oauth_projection_expressions()).get(pk=integration.pk)
        with CaptureQueriesContext(connection) as captured:
            assert projected.display_label == label
            assert str(projected) == f"public-branding:{ordinary.public_id}"
        assert len(captured) == 0
    result = _data(
        execute_schema(
            _schema(),
            "query($id: String!) { integrations_by_pk(id: $id) { display_name } }",
            {"id": _public_id(integration)},
            user=owner,
        )
    )
    assert result["integrations_by_pk"] == {"display_name": label}


def test_sync_identity_labels_are_batched_for_narrow_selections(db: None) -> None:
    """Stream and replica labels use their own identity without deferred-row queries."""

    del db
    admin = _platform_admin("sync-label-admin")
    bridge = make_integration("sync-label", model=Channel)
    schema = _schema()
    query = """
        query Labels {
            sync_streams { display_name }
            record_links { display_name }
        }
    """
    with system_context(reason="test sync identity labels"):
        stream = current_stream(bridge, "contacts", "book", kind=StreamKind.RECORD_REPLICA)
        RecordLink.objects.observe(stream, "person:1")
    with CaptureQueriesContext(connection) as one:
        rows = _data(execute_schema(schema, query, user=admin))
    assert rows == {
        "sync_streams": [{"display_name": "contacts (book)"}],
        "record_links": [{"display_name": "person:1"}],
    }
    with system_context(reason="test additional sync labels"):
        for index in range(4):
            extra = current_stream(bridge, f"contacts-{index}", kind=StreamKind.RECORD_REPLICA)
            RecordLink.objects.observe(extra, f"person:{index + 2}")
    with CaptureQueriesContext(connection) as many:
        rows = _data(execute_schema(schema, query, user=admin))
    assert {row["display_name"] for row in rows["sync_streams"]} == {
        "contacts (book)",
        *(f"contacts-{index}" for index in range(4)),
    }
    assert {row["display_name"] for row in rows["record_links"]} == {f"person:{index}" for index in range(1, 6)}
    assert len(many) <= len(one) + 1


def test_sync_stream_filter_and_batched_integration_projection(db: None) -> None:
    """The owner foreign key filters by public id and batches its projection."""

    del db
    admin = _platform_admin("stream-relation-admin")
    bridge = make_integration("stream-relation", model=Channel)
    other = make_integration("stream-relation-other", model=Channel)
    with system_context(reason="test stream relation projection"):
        current_stream(bridge, "messages", "first")
        current_stream(other, "messages", "hidden")
    schema = _schema()
    query = """
        query StreamOwner($id: String!) {
            sync_streams(where: {integration: {_eq: $id}}, limit: 20) {
                partition
                integration { id display_name }
            }
        }
    """
    with CaptureQueriesContext(connection) as one:
        first = _data(execute_schema(schema, query, {"id": _public_id(bridge)}, user=admin))["sync_streams"]
    assert [row["partition"] for row in first] == ["first"]
    assert first[0]["integration"]["id"] == _public_id(bridge)

    with system_context(reason="test additional stream partitions"):
        for index in range(4):
            current_stream(bridge, "messages", f"partition-{index}")
    with CaptureQueriesContext(connection) as many:
        rows = _data(execute_schema(schema, query, {"id": _public_id(bridge)}, user=admin))["sync_streams"]
    assert len(rows) == 5
    assert all(row["integration"] == first[0]["integration"] for row in rows)
    assert len(many) <= len(one) + 1


@pytest.mark.parametrize(
    ("root", "bridge_filter", "group_field"),
    [
        ("sync_streams", "integration", "KEY"),
        ("record_links", "stream__integration", "STATUS"),
    ],
)
def test_sync_data_views_filter_by_bridge_and_scope_all_read_roots(
    db: None,
    root: str,
    bridge_filter: str,
    group_field: str,
) -> None:
    """Rows, aggregates and facet/group buckets preserve the Integration owner scope."""

    del db
    bridge = make_integration("stream-data-owner", model=Channel)
    other = make_integration("stream-data-other", model=Channel)
    with system_context(reason="test sync data-view graph"):
        owner, outsider = bridge.owner, other.owner
        for item in (bridge, other):
            stream = current_stream(item, "contacts", kind=StreamKind.RECORD_REPLICA)
            link = RecordLink.objects.observe(stream, "person:1")
            link.record_failure(kind=SyncFailureKind.SEMANTIC, code="invalid")
    schema = _schema()
    query = (
        """
        query ScopedSync($bridge: String!) {
          rows: ROOT(where: {BRIDGE_FILTER: {_eq: $bridge}}, limit: 20) { id }
          total: ROOT_aggregate(where: {BRIDGE_FILTER: {_eq: $bridge}}) { aggregate { count } }
          groups: ROOT_groups(
            where: {BRIDGE_FILTER: {_eq: $bridge}}, group_by: [{field: GROUP_FIELD}]
          ) { aggregate { count } }
          group_count: ROOT_groups_count(
            where: {BRIDGE_FILTER: {_eq: $bridge}}, group_by: [{field: GROUP_FIELD}]
          )
        }
    """.replace("ROOT", root)
        .replace("BRIDGE_FILTER", bridge_filter)
        .replace("GROUP_FIELD", group_field)
    )
    visible = _data(execute_schema(schema, query, {"bridge": _public_id(bridge)}, user=owner))
    assert len(visible["rows"]) == 1
    assert visible["total"]["aggregate"]["count"] == visible["group_count"] == 1
    assert visible["groups"] == [{"aggregate": {"count": 1}}]
    hidden = execute_schema(schema, query, {"bridge": _public_id(bridge)}, user=outsider)
    unknown = execute_schema(
        schema, query, {"bridge": public_id_for(Integration, bridge.pk + other.pk + 1_000_000)}, user=outsider
    )
    assert (
        _data(hidden)
        == _data(unknown)
        == {
            "rows": [],
            "total": {"aggregate": {"count": 0}},
            "groups": [],
            "group_count": 0,
        }
    )


def test_sync_counts_are_native_annotations_without_row_growth_queries(db: None) -> None:
    """Narrow simultaneous count selections neither multiply joins nor fetch per row."""

    del db
    bridge = make_integration("stream-counts", model=Channel)
    with system_context(reason="test stream count fixtures"):
        owner = bridge.owner
        stream = current_stream(bridge, "contacts", "one", kind=StreamKind.RECORD_REPLICA)
        for index in range(3):
            RecordLink.objects.observe(stream, f"person:{index}")
        for index in range(3):
            failure = stream.record_failure(kind=SyncFailureKind.SEMANTIC, code=f"invalid-{index}")
            if index == 1:
                failure.retry()
            elif index == 2:
                failure.resolve()
    schema = _schema()
    query = """
        query Counts($bridge: String!) {
          sync_streams(where: {integration: {_eq: $bridge}}, limit: 20, order_by: [{partition: asc}]) {
            open_failure_count link_count
          }
        }
    """
    variables = {"bridge": _public_id(bridge)}
    _data(execute_schema(schema, query, variables, user=owner))
    with CaptureQueriesContext(connection) as one:
        initial = _data(execute_schema(schema, query, variables, user=owner))["sync_streams"]
    assert initial == [{"open_failure_count": 2, "link_count": 3}]
    with system_context(reason="test extra zero-count streams"):
        for index in range(5):
            current_stream(bridge, "contacts", f"zero-{index}", kind=StreamKind.RECORD_REPLICA)
    with TestCase().assertNumQueries(len(one)):
        many = _data(execute_schema(schema, query, variables, user=owner))["sync_streams"]
    assert many == [*initial, *[{"open_failure_count": 0, "link_count": 0}] * 5]


def test_integration_stream_count_is_inherited_by_bridge_projection(db: None) -> None:
    """Saved-record tab visibility reads the same count on a parent and its child."""

    del db
    admin = _platform_admin("stream-tab-count-admin")
    bridge = make_integration("stream-tab-count", model=VcsBridge)
    empty = make_integration("stream-tab-empty", model=VcsBridge)
    with system_context(reason="test inherited stream count"):
        current_stream(bridge, "repository", "one")
        current_stream(bridge, "repository", "two")
    rows = _data(
        execute_schema(_schema(), "{ integrations { id stream_count } vcs_bridges { id stream_count } }", user=admin)
    )
    expected = {_public_id(bridge): 2, _public_id(empty): 0}
    for root in ("integrations", "vcs_bridges"):
        assert {row["id"]: row["stream_count"] for row in rows[root]} == expected


def test_record_link_target_uses_shared_public_reference(db: None) -> None:
    """The target projection carries resource identity and a public id, never a raw PK."""

    del db
    bridge = make_integration("link-target", model=Channel)
    with system_context(reason="test record link target"):
        owner = bridge.owner
        stream = current_stream(bridge, "contacts", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "bound", target=stream)
        empty = RecordLink.objects.observe(stream, "unbound")
    rows = _data(execute_schema(_schema(), "{ record_links { id model_label record_id } }", user=owner))["record_links"]
    assert {row["id"]: (row["model_label"], row["record_id"]) for row in rows} == {
        _public_id(link): ("integrate.SyncStream", _public_id(stream)),
        _public_id(empty): ("", ""),
    }


def test_record_sources_filter_by_readable_target_and_project_connector_url(db: None) -> None:
    """The Sources pane gets retained identities without a target-read oracle."""

    del db
    bridge = make_integration("record-sources", model=Channel)
    outsider_bridge = make_integration("record-sources-outsider", model=Channel)
    with system_context(reason="test record sources"):
        stream = current_stream(bridge, "messages", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "message:1", target=stream)
    query = """
      query Sources($model: String!, $id: String!) {
        record_links(where: {model_label: {_eq: $model}, record_id: {_eq: $id}}) {
          id external_key source_url stream { key integration { display_name } }
        }
      }
    """
    variables = {"model": "integrate.SyncStream", "id": _public_id(stream)}
    visible = _data(execute_schema(_schema(), query, variables, user=bridge.owner))["record_links"]
    assert visible == [{
        "id": _public_id(link),
        "external_key": "message:1",
        "source_url": None,
        "stream": {"key": "messages", "integration": {"display_name": bridge.record_display_label}},
    }]
    assert _data(execute_schema(_schema(), query, variables, user=outsider_bridge.owner))["record_links"] == []


def test_record_sources_count_aggregates_the_rows_readable_target_filter(db: None) -> None:
    """The Sources badge's count-only aggregate answers exactly the rows its pane would read."""

    del db
    bridge = make_integration("record-sources-count", model=Channel)
    outsider_bridge = make_integration("record-sources-count-outsider", model=Channel)
    with system_context(reason="test record sources count"):
        stream = current_stream(bridge, "messages", kind=StreamKind.RECORD_REPLICA)
        other = current_stream(bridge, "threads", kind=StreamKind.RECORD_REPLICA)
        for key in ("message:1", "message:2"):
            RecordLink.objects.observe(stream, key, target=stream)
        RecordLink.objects.observe(other, "thread:1", target=other)
    query = """
      query Sources($modelLabel: String!, $recordId: String!) {
        record_links(where: {model_label: {_eq: $modelLabel}, record_id: {_eq: $recordId}}) { id }
        record_links_aggregate(
          where: {model_label: {_eq: $modelLabel}, record_id: {_eq: $recordId}}
        ) { aggregate { count } }
      }
    """
    variables = {"modelLabel": "integrate.SyncStream", "recordId": _public_id(stream)}
    for user, expected in ((bridge.owner, 2), (outsider_bridge.owner, 0)):
        result = _data(execute_schema(_schema(), query, variables, user=user))
        assert len(result["record_links"]) == expected
        assert result["record_links_aggregate"] == {"aggregate": {"count": expected}}


@pytest.mark.parametrize(
    ("mutation", "model", "verb"),
    [
        ("resolveSyncFailure", SyncFailure, "resolve"),
        ("retrySyncFailure", SyncFailure, "retry"),
        ("resyncSyncStream", SyncStream, "request_resync"),
    ],
)
def test_sync_actions_dispatch_managers_and_refuse_non_admins(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    model: Any,
    verb: str,
) -> None:
    """Even the integration owner needs the admin role; admitted writes use manager verbs."""

    del db
    bridge = make_integration("sync-action", model=Channel)
    admin = _platform_admin("sync-action-admin")
    outsider = User.objects.create_user(username="sync-action-outsider")
    with system_context(reason="test sync action fixtures"):
        owner = bridge.owner
        stream = current_stream(bridge, "contacts", kind=StreamKind.RECORD_REPLICA)
        failure = stream.record_failure(kind=SyncFailureKind.SEMANTIC, code="invalid")
    target = stream if model is SyncStream else failure
    method_owner = type(model.objects) if model is SyncStream else SyncFailure
    original = getattr(method_owner, verb)
    calls: list[int | str] = []

    def tracked(instance: Any, *args: Any, **kwargs: Any) -> Any:
        row = args[0] if model is SyncStream else instance
        calls.append(row.pk)
        return original(instance, *args, **kwargs)

    monkeypatch.setattr(method_owner, verb, tracked)
    identifier = _public_id(target) if model is SyncStream else target.id
    schema = _schema()
    if model is SyncStream:
        query = "mutation Action($id: ID!) { ACTION(id: $id) { ok message } }"
        arguments = {"id": identifier}
    else:
        query = "mutation Action($stream: ID!, $slot: Int) { ACTION(stream: $stream, slot: $slot) { ok message } }"
        arguments = {"stream": target.stream_id, "slot": target.slot}
    query = query.replace("ACTION", mutation)
    for denied in (owner, outsider, AnonymousUser()):
        result = execute_schema(schema, query, arguments, user=denied)
        assert result.errors and result.errors[0].extensions["code"] == "PERMISSION_DENIED"
    assert calls == []
    before = timezone.now()
    assert _data(execute_schema(schema, query, arguments, user=admin))[mutation]["ok"]
    assert calls == [target.pk]
    with system_context(reason="test sync action outcome"):
        if model is SyncStream:
            target.refresh_from_db()
        else:
            target = failure_state(target)
        if verb == "request_resync":
            assert target.resync_required and target.generation == 1
        elif verb == "retry":
            assert target.status == SyncFailureStatus.RETRY and target.retry_at >= before
        else:
            assert target.status == SyncFailureStatus.RESOLVED and target.resolved_at >= before


def test_sync_data_view_metadata_exposes_read_only_group_and_facet_contract() -> None:
    """The existing Hasura owner supplies queries, grouping and facet axes without CRUD."""

    schema = _schema()
    resources = {item.model_label: item for item in schema.angee_resources}
    for label, root, axes in (
        (
            "SyncStream",
            "sync_streams",
            {"key", "partition", "kind", "direction", "snapshot", "authoritative", "phase", "state", "resync_required"},
        ),
        ("RecordLink", "record_links", {"status", "origin"}),
    ):
        metadata = resources[f"integrate.{label}"]
        assert metadata.roots.list_name == root
        assert metadata.roots.aggregate_name == f"{root}_aggregate"
        assert metadata.roots.group_name == f"{root}_groups"
        assert metadata.roots.create_name is metadata.roots.update_name is metadata.roots.delete_name is None
        assert set(metadata.query.axes) == axes
    sdl = schema.as_str()
    assert (
        "resolveSyncFailure(stream: ID!, link: ID = null, slot: Int = null, keep: ConflictKeep = null): ActionResult!"
        in sdl
    )
    assert "sync_run_id:" not in sdl
    assert "enum SyncFailureKind {" in sdl
    assert "enum StreamKind {" in sdl
    assert "retrySyncFailure(stream: ID!, link: ID = null, slot: Int = null): ActionResult!" in sdl
    assert "resyncSyncStream(id: ID!): ActionResult!" in sdl


def test_integration_capabilities_are_native_creatable_children(
    db: None,
) -> None:
    """Runtime capabilities expose only installed children with a real create ingress."""

    admin = _platform_admin("integration-capabilities-admin")
    rows = _data(
        execute_schema(
            _schema(),
            "query { integration_capabilities { resource label icon create_mode } }",
            user=admin
        )
    )["integration_capabilities"]
    modes = {row["resource"]: row["create_mode"] for row in rows}
    assert modes["integrate_vcs.VcsBridge"] == "FORM"
    assert "agents.InferenceProvider" not in modes
    assert "messaging.Channel" not in modes
    assert "posts.Feed" not in modes


def test_integration_concrete_target_keeps_parent_only_rows_unavailable(
    db: None,
) -> None:
    """Parent-only legacy rows remain visible without a guessed child target."""

    admin = _platform_admin("integration-target-admin")
    parent = make_integration("target-parent")
    child = make_integration("target-vcs", model=VcsBridge)
    rows = _data(
        execute_schema(
            _schema(),
            "query { integrations(limit: 20) { id concrete_target { state resource id } } }",
            user=admin
        )
    )["integrations"]
    targets = {row["id"]: row["concrete_target"] for row in rows}
    assert targets[_public_id(parent)] == {"state": "UNAVAILABLE", "resource": None, "id": None}
    assert targets[_public_id(child)] == {
        "state": "AVAILABLE",
        "resource": "integrate_vcs.VcsBridge",
        "id": _public_id(child),
    }


def test_concrete_target_fails_closed_for_unexposed_and_ambiguous_children(
    db: None,
) -> None:
    """Real hidden and sibling child rows never disclose an arbitrary target."""

    admin = _platform_admin("integration-target-closed-admin")
    hidden = make_integration("target-hidden", model=InferenceProvider, backend_class="manual")
    sibling_parent = make_integration("target-sibling", model=InferenceProvider, backend_class="manual")
    with system_context(reason="fixtures.load"):
        VcsBridge(integration_ptr_id=sibling_parent.pk, backend_class="local").save_base(raw=True, force_insert=True)
    rows = _data(
        execute_schema(
            _schema(),
            "query { integrations(limit: 20) { id concrete_target { state resource id } } }",
            user=admin
        )
    )["integrations"]
    targets = {row["id"]: row["concrete_target"] for row in rows}
    assert targets[_public_id(hidden)] == {"state": "UNAVAILABLE", "resource": None, "id": None}
    # One exposed and one hidden sibling collapses to UNAVAILABLE so the hidden
    # capability is not revealed and the exposed sibling is never chosen.
    assert targets[_public_id(sibling_parent)] == {"state": "UNAVAILABLE", "resource": None, "id": None}


def test_concrete_target_list_query_cost_is_bounded_by_child_types(
    db: None,
) -> None:
    """Adding parent rows does not add one concrete-child query per row."""

    admin = _platform_admin("integration-target-budget-admin")
    parent = make_integration("target-budget-parent")
    make_integration("target-budget-one", model=VcsBridge)
    hidden = make_integration("target-budget-hidden", model=InferenceProvider, backend_class="manual")
    schema = _schema()
    query = "query { integrations(limit: 20) { id concrete_target { state resource id } } }"
    with CaptureQueriesContext(connection) as one:
        first = _data(execute_schema(schema, query, user=admin))["integrations"]
    first_targets = {row["id"]: row["concrete_target"]["state"] for row in first}
    assert first_targets[_public_id(parent)] == "UNAVAILABLE"
    assert first_targets[_public_id(hidden)] == "UNAVAILABLE"
    assert "AVAILABLE" in first_targets.values()
    for index in range(4):
        make_integration(f"target-budget-more-{index}", model=VcsBridge)
    with CaptureQueriesContext(connection) as many:
        many_rows = _data(execute_schema(schema, query, user=admin))["integrations"]
    assert sum(row["concrete_target"]["state"] == "AVAILABLE" for row in many_rows) == 5
    assert len(many) <= len(one) + 1


def test_integration_groups_aggregate_runs_with_rebac_scope(
    db: None,
) -> None:
    """The integration aggregate root executes through the Angee aggregate queryset seam."""

    admin = _platform_admin("conn-groups-admin")
    integration = make_integration("conn-groups")
    vendor_id = str(integration.vendor.sqid)
    console_schema = _schema()
    resources = {item.model_label: item for item in console_schema.angee_resources}
    group_by_type = resources["integrate.Integration"].type_names.group_by_spec
    assert group_by_type is not None

    grouped = _data(
        execute_schema(
            console_schema,
            """
            query IntegrationGroups($groupBy: [GROUP_BY_SPEC!]!) {
              integrations_groups(group_by: $groupBy, limit: 10) {
                key { vendor_id vendor__display_name concrete_type_id concrete_type__model }
                aggregate { count }
              }
            }
            """.replace("GROUP_BY_SPEC", group_by_type),
            {
                "groupBy": [
                    {"field": "VENDOR"},
                    {"field": "VENDOR__DISPLAY_NAME"},
                    {"field": "CONCRETE_TYPE"},
                    {"field": "CONCRETE_TYPE__MODEL"},
                ],
            },
            user=admin
        )
    )["integrations_groups"]
    assert grouped == [
        {
            "key": {
                "vendor_id": vendor_id,
                "vendor__display_name": "Conn-Groups",
                "concrete_type_id": str(integration.concrete_type_id),
                "concrete_type__model": "integration",
            },
            "aggregate": {"count": 1},
        }
    ]


def test_console_resource_metadata_declares_integration_surface() -> None:
    """The composed console schema reports Integration's Hasura resource contract."""

    schemas = _schemas()
    console_schema = schemas.build("console")
    metadata = {item.model_label: item for item in console_schema.angee_resources}["integrate.Integration"]

    assert schemas.resources("console") == console_schema.angee_resources
    assert metadata.roots.list_name == "integrations"
    assert metadata.roots.detail_name == "integrations_by_pk"
    assert metadata.roots.aggregate_name == "integrations_aggregate"
    assert metadata.roots.group_name == "integrations_groups"
    assert metadata.roots.create_name is None
    assert metadata.roots.update_name == "update_integrations_by_pk"
    assert metadata.roots.delete_name is None
    assert metadata.roots.delete_preview_name is None
    mutation_fields = console_schema._schema.mutation_type.fields
    assert "delete_integrations_by_pk" not in mutation_fields
    assert "integrations_delete" not in mutation_fields
    assert {name for name, field in metadata.query.fields.items() if field.filter} == {
        "has_open_decisions",
        "waits_on_me",
        "display_name",
        "runtime_status",
        "lifecycle",
        "id",
        "concrete_type",
        "vendor",
        "updated_at",
    }
    assert {name for name, field in metadata.query.fields.items() if field.sort} == {
        "display_name",
        "runtime_status",
        "lifecycle",
        "created_at",
        "concrete_type",
        "vendor",
        "updated_at",
    }
    assert metadata.aggregate_fields == ("id",)
    assert set(metadata.query.axes) == {"runtime_status", "lifecycle", "vendor", "concrete_type"}
    assert {
        dimension.field: (dimension.server.input, dimension.server.key, dimension.kind)
        for dimension in metadata.query.axes.values()
    } == {
        "concrete_type": ("CONCRETE_TYPE", "concrete_type_id", "relation"),
        "vendor": ("VENDOR", "vendor_id", "relation"),
        "lifecycle": ("LIFECYCLE", "lifecycle", "column"),
        "runtime_status": ("RUNTIME_STATUS", "runtime_status", "column"),
    }
    assert metadata.default_measures[0].op == "count"
    assert metadata.aggregate_measures == ()
    assert metadata.capabilities == (
        "list", "detail", "aggregate", "groups", "update", "changes",
    )
    assert metadata.query.axes["vendor"].field == "vendor"
    assert metadata.query.fields["vendor"].relation.model == "integrate.Vendor"
    assert metadata.query.fields["vendor"].relation.identity_path == "vendor.id"
    assert metadata.query.axes["vendor"].server.label_key == "vendor__display_name"
    assert metadata.query.axes["concrete_type"].server.label_key == "concrete_type__model"
    assert metadata.query.identity.field == "id"
    assert not hasattr(metadata, "group_aliases")
    serialized = console_schema._schema.extensions["angee"]["resources"]
    integration = {item["modelLabel"]: item for item in serialized}["integrate.Integration"]
    assert integration["schemaName"] == "console"
    assert integration["query"]["identity"]["field"] == "id"
    assert integration["roots"]["list"] == "integrations"
    assert integration["roots"]["detail"] == "integrations_by_pk"
    assert integration["roots"]["aggregate"] == "integrations_aggregate"
    assert integration["roots"]["groups"] == "integrations_groups"
    assert integration["roots"]["groupsCount"] == "integrations_groups_count"
    assert integration["roots"]["create"] is None
    assert integration["roots"]["update"] == "update_integrations_by_pk"
    assert integration["roots"]["delete"] is None
    assert integration["roots"]["deletePreview"] is None
    assert integration["roots"]["changes"] == "integrationChanged"
    assert integration["capabilities"] == [
        "list",
        "detail",
        "aggregate",
        "groups",
        "update",
        "changes",
    ]
    assert list(integration["query"]["axes"]) == [
        "concrete_type",
        "vendor",
        "lifecycle",
        "runtime_status",
    ]
    assert {
        dimension["field"]: (
            dimension["server"]["input"],
            dimension["server"]["key"],
            dimension["kind"],
        )
        for dimension in integration["query"]["axes"].values()
    } == {
        "concrete_type": ("CONCRETE_TYPE", "concrete_type_id", "relation"),
        "vendor": ("VENDOR", "vendor_id", "relation"),
        "lifecycle": ("LIFECYCLE", "lifecycle", "column"),
        "runtime_status": ("RUNTIME_STATUS", "runtime_status", "column"),
    }
    assert integration["defaultMeasures"] == [{"op": "count", "field": None, "input": None}]
    assert integration["aggregateMeasures"] == []
    assert integration["query"]["fields"]["vendor"]["relation"] == {
        "model": "integrate.Vendor",
        "identityPath": "vendor.id",
        "labelPath": "vendor.display_name",
    }
    assert "groupAliases" not in integration
    assert integration["updateFields"] == ["vendor", "credential"]
    kind_field = {field["name"]: field for field in integration["fields"]}["kind"]
    assert kind_field["kind"] == "scalar"
    assert integration["query"]["fields"]["concrete_type"]["filter"] is not None
    assert integration["query"]["fields"]["concrete_type"]["sort"] is not None
    assert "concrete_type" in integration["query"]["axes"]
    assert kind_field["updatable"] is False
    lifecycle_field = {field["name"]: field for field in integration["fields"]}["lifecycle"]
    assert lifecycle_field["kind"] == "enum"
    assert lifecycle_field["widget"] == "select"
    assert lifecycle_field["readable"] is True
    assert integration["query"]["fields"]["lifecycle"]["filter"] is not None
    assert integration["query"]["fields"]["lifecycle"]["sort"] is not None
    assert "lifecycle" in integration["query"]["axes"]
    assert lifecycle_field["updatable"] is False
    runtime_status_field = {field["name"]: field for field in integration["fields"]}["runtime_status"]
    assert runtime_status_field["kind"] == "enum"
    assert runtime_status_field["readable"] is True
    assert integration["query"]["fields"]["runtime_status"]["filter"] is not None
    assert integration["query"]["fields"]["runtime_status"]["sort"] is not None
    assert "runtime_status" in integration["query"]["axes"]
    assert runtime_status_field["updatable"] is False


def test_resource_metadata_names_the_impl_columns_it_projects() -> None:
    """A resource names its readable ``ImplClassField`` columns; one without names none.

    The impl key a row stores is the fact a console contribution varies on per
    row, so the artifact names the column that carries it and the console never
    hardcodes a model's impl column.
    """

    schema = _schema()
    resources = {item.model_label: item for item in schema.angee_resources}
    assert resources["integrate.Integration"].impl_fields == ()
    assert resources["integrate_vcs.VcsBridge"].impl_fields == ("backend_class",)
    assert resources["integrate.Vendor"].impl_fields == ()

    wire = {item["modelLabel"]: item for item in schema._schema.extensions["angee"]["resources"]}
    assert wire["integrate.Integration"]["implFields"] == []
    assert wire["integrate.Vendor"]["implFields"] == []


def test_graphql_oauth_client_create_materializes_omitted_impl_defaults(
    db: None,
) -> None:
    """Preparation preserves omitted fields until the provider seeds its defaults."""

    admin = _platform_admin("oauth-create-defaults-admin")
    created = _data(
        execute_schema(
            _schema(),
            """
            mutation CreateClient($object: oauth_clients_insert_input!) {
              insert_oauth_clients_one(object: $object) { id }
            }
            """,
            {"object": {"slug": "create-defaults", "display_name": "Defaults", "provider_type": "GOOGLE"}},
            user=admin
        )
    )["insert_oauth_clients_one"]

    client = OAuthClient.objects.as_user(admin).get(sqid=created["id"])
    assert client.discovery_url == "https://accounts.google.com/.well-known/openid-configuration"
    assert client.authorize_endpoint == "https://accounts.google.com/o/oauth2/v2/auth"
    assert client.default_scopes == ["openid", "email", "profile"]


def test_impl_choices_are_admin_only(db: None) -> None:
    """Impl choice metadata is console data, so it is platform-admin gated."""

    console_schema = _schema()
    plain = User.objects.create_user(username="impl-choices-plain", email="plain@example.com")
    admin = _platform_admin("impl-choices-admin")
    query = """
        query {
          impl_choices(model: "integrate_vcs.VcsBridge", field: "backendClass") {
            key
          }
        }
    """

    assert execute_schema(console_schema, query, user=plain).errors is not None
    result = _data(execute_schema(console_schema, query, user=admin))["impl_choices"]
    assert {"key": "stub"} in result

    vcs_result = _data(
        execute_schema(
            console_schema,
            """
            query {
              impl_choices(model: "integrate_vcs.VcsBridge", field: "backendClass") {
                key
                config_schema
              }
            }
            """,
            user=admin
        )
    )["impl_choices"]
    assert {"key": "stub", "config_schema": None} in vcs_result
    local = next(choice for choice in vcs_result if choice["key"] == "local")
    assert local["config_schema"] == {
        "type": "object",
        "properties": {
            "local_root": {
                "type": "string",
                "omittable": True,
                "label": "Local Root",
                "description": "Path to the checkout root.",
                "defaultValue": "../..",
            },
            "local_name": {
                "type": "string",
                "omittable": True,
                "label": "Local Name",
                "description": "Repository name override.",
                "defaultValue": "",
            },
            "local_org": {
                "type": "string",
                "omittable": True,
                "label": "Local Org",
                "description": "Repository organization label.",
                "defaultValue": "local",
            },
            "local_default_branch": {
                "type": "string",
                "omittable": True,
                "label": "Local Default Branch",
                "description": "Default branch label.",
                "defaultValue": "main",
            },
        },
        "required": [],
    }


def test_vcs_bridge_child_creation_creates_parent_identity(db: None) -> None:
    """Creating an MTI child creates the Integration parent identity row."""

    user = User.objects.create_user(username="impl-factory-owner", email="impl-factory@example.com")
    with system_context(reason="test.integrate.vcs_child.seed"):
        oauth_client = OAuthClient.objects.create(
            slug="vcs-child",
            display_name="VCS Child",
            client_id="vcs-child-client",
        )
        credential = Credential.objects.upsert_for_user(
            user,
            oauth_client,
            CredentialKind.STATIC_TOKEN,
            {"api_key": "x"},
        )
        vendor = Vendor.objects.create(slug="vcs-child", display_name="VCS Child")
        assert VcsBridge._meta.get_field("backend_class").key_for("STUB") == "stub"
        bridge = VcsBridge.objects.create(
            vendor=vendor,
            credential=credential,
            owner=user,
            backend_class="stub",
            lifecycle="disconnected",
            webhook_secret="created-secret",
        )
        integration = Integration.objects.get(pk=bridge.pk)

        assert integration.concrete_type.model_class() is VcsBridge
        assert bridge.backend_class == "stub"
        assert str(integration.lifecycle) == "disconnected"
        assert bridge.pk == integration.pk
        assert bridge.owner_id == integration.owner_id
        assert bridge.vendor_id == integration.vendor_id
        assert bridge.credential_id == integration.credential_id
        assert str(bridge.webhook_secret) == "created-secret"


def test_vcs_bridge_create_maps_typed_config_errors_to_nested_field(
    db: None,
) -> None:
    """Concrete GraphQL creation enforces backend config at the model save boundary."""

    seed = make_integration("typed-config-seed", backend_class="stub", model=VcsBridge)
    result = execute_schema(
        _schema(),
        """
        mutation InvalidConfig($vendor: ID!, $owner: ID!) {
          insert_vcs_bridges_one(object: {
            vendor: $vendor,
            owner: $owner,
            backend_class: "local",
            config: {unknown_local_option: true}
          }) { id }
        }
        """,
        {"vendor": _public_id(seed.vendor.sqid), "owner": str(seed.owner.sqid)},
        user=_platform_admin("typed-config-admin")
    )

    assert result.errors is not None
    assert result.errors[0].extensions == {
        "code": "VALIDATION",
        "validationErrors": {"config.unknown_local_option": ["Extra inputs are not permitted"]},
        "formErrors": [],
    }


def test_integration_concrete_type_records_child_model(db: None) -> None:
    """A child save records the stable content type used by grouping."""

    bridge = make_integration("kind-backfill", backend_class="stub", model=VcsBridge)

    with system_context(reason="test.integrate.concrete_type"):
        parent = Integration.objects.get(pk=bridge.pk)
        assert parent.concrete_type.model_class() is VcsBridge
        parent.display_name = "Renamed"
        parent.save(update_fields=["display_name"])
        assert Integration.objects.get(pk=bridge.pk).concrete_type.model_class() is VcsBridge


def test_integration_update_is_admin_only(
    db: None,
) -> None:
    """The inventory retains its platform-admin-gated update surface."""

    plain = User.objects.create_user(username="conn-crud-plain", email="plain@example.com")
    admin = _platform_admin("conn-crud-admin")
    conn = make_integration("conn-crud")
    console_schema = _schema()

    integration_id = _public_id(conn)
    update_integration = """
        mutation UpdateIntegration($id: String!) {
          update_integrations_by_pk(pk_columns: {id: $id}, _set: {credential: null}) {
            credential { id }
            vendor { slug }
          }
        }
    """
    # The account binding follows the credential; it is not a settable field.
    account_patch = """
        mutation PatchAccount($id: String!) {
          update_integrations_by_pk(pk_columns: {id: $id}, _set: {account: null}) { id }
        }
    """
    assert execute_schema(console_schema, account_patch, {"id": _public_id(conn)}, user=admin).errors

    assert execute_schema(console_schema, update_integration, {"id": integration_id}, user=plain).errors is not None

    updated = _data(execute_schema(console_schema, update_integration, {"id": integration_id}, user=admin))[
        "update_integrations_by_pk"
    ]
    assert updated == {"credential": None, "vendor": {"slug": "conn-crud"}}


def test_attach_integration_credential_targets_owned_concrete_child(
    db: None,
) -> None:
    """Credential-first ingress preserves the concrete identity and rejects another owner."""

    bridge = make_integration("credential-target", backend_class="stub", model=VcsBridge)
    other = User.objects.create_user(username="credential-target-other", email="other@example.com")
    with system_context(reason="test.integrate.credential_target.seed"):
        replacement = Credential.objects.create_local_credential(
            bridge.owner,
            kind=CredentialKind.STATIC_TOKEN,
            name="replacement-token",
            material={"api_key": "replacement"},
        )
    mutation = """
        mutation Attach($resource: String!, $id: ID!, $credential: ID!) {
          attach_integration_credential(resource: $resource, id: $id, credential: $credential) {
            lifecycle
            credential { display_name }
          }
        }
    """
    variables = {
        "resource": "integrate_vcs.VcsBridge",
        "id": _public_id(bridge),
        "credential": _public_id(replacement),
    }

    denied = execute_schema(_schema(), mutation, variables, user=other)
    assert denied.errors is not None
    attached = _data(execute_schema(_schema(), mutation, variables, user=bridge.owner))["attach_integration_credential"]
    assert attached == {
        "lifecycle": "CONNECTED",
        "credential": {"display_name": "replacement-token"},
    }
    with system_context(reason="test.integrate.credential_target.verify"):
        assert VcsBridge.objects.get(pk=bridge.pk).credential_id == replacement.pk


def test_connect_integration_reuses_live_oauth_for_explicit_concrete_child(
    db: None,
) -> None:
    """OAuth ingress carries the authorized child resource and public id through attach.

    The integration stays connected as its account, whose live credential (the
    fixture's account-less credential, adopted by that account) is reused.
    """

    bridge = make_integration(
        "oauth-concrete-target",
        kind=CredentialKind.OAUTH,
        backend_class="stub",
        model=VcsBridge,
    )
    with system_context(reason="test.integrate.oauth_concrete_target.disconnect"):
        account = ExternalAccount.objects.link(bridge.credential.oauth_client, "concrete-account", owner=bridge.owner)
        credential = Credential.objects.upsert_for_user(
            bridge.owner, bridge.credential.oauth_client, CredentialKind.OAUTH, {"access_token": "token"},
            external_account=account,
        )
        VcsBridge.objects.filter(pk=bridge.pk).update(credential=None, account=account, lifecycle="disconnected")
    mutation = """
        mutation Connect($resource: String!, $id: ID!) {
          connect_integration(resource: $resource, id: $id) {
            attached
            integration { id lifecycle credential { display_name } }
            error_code
          }
        }
    """
    variables = {"resource": "integrate_vcs.VcsBridge", "id": _public_id(bridge)}

    result = _data(execute_schema(_schema(), mutation, variables, user=bridge.owner))["connect_integration"]
    assert result == {
        "attached": True,
        "integration": {
            "id": _public_id(bridge),
            "lifecycle": "CONNECTED",
            "credential": {"display_name": "Oauth-Concrete-Target"},
        },
        "error_code": None,
    }
    with system_context(reason="test.integrate.oauth_concrete_target.verify"):
        persisted = VcsBridge.objects.get(pk=bridge.pk)
        assert persisted.credential_id == credential.pk


def test_connection_admissions_project_ownership_without_loading_credentials(db: None) -> None:
    bridge = make_integration(
        "connect-admissions",
        kind=CredentialKind.OAUTH,
        backend_class="stub",
        model=VcsBridge,
    )
    admin = _platform_admin("connect-admissions-admin")
    with system_context(reason="test.integrate.connect_admissions"):
        VcsBridge.objects.filter(pk=bridge.pk).update(credential=None, lifecycle="disconnected")
    query = """
        query Admission($id: String!) {
          vcs_bridges_by_pk(id: $id) { can_connect can_resume can_retry_discovery }
        }
    """
    variables = {"id": _public_id(bridge)}
    assert _data(execute_schema(_schema(), query, variables, user=bridge.owner))["vcs_bridges_by_pk"] == {
        "can_connect": True,
        "can_resume": False,
        "can_retry_discovery": False,
    }
    assert _data(execute_schema(_schema(), query, variables, user=admin))["vcs_bridges_by_pk"] == {
        "can_connect": False,
        "can_resume": False,
        "can_retry_discovery": False,
    }
    with system_context(reason="test.integrate.resume_admissions"):
        VcsBridge.objects.filter(pk=bridge.pk).update(credential=bridge.credential, lifecycle="paused")
    owner_read = _data(execute_schema(_schema(), query, variables, user=bridge.owner))
    assert owner_read["vcs_bridges_by_pk"]["can_resume"] is False
    assert _data(execute_schema(_schema(), query, variables, user=admin))["vcs_bridges_by_pk"]["can_resume"] is True


def test_integration_lifecycle_action_mutations_pause_connect_and_disconnect(
    db: None,
) -> None:
    """Admin action mutations move Integration lifecycle through guarded transitions."""

    plain = User.objects.create_user(username="conn-action-plain", email="plain@example.com")
    admin = _platform_admin("conn-action-admin")
    conn = make_integration("conn-action")
    console_schema = _schema()
    integration_id = _public_id(conn)

    pause = """
        mutation Pause($id: ID!) {
          pause_integration(id: $id) { ok message }
        }
    """
    assert execute_schema(console_schema, pause, {"id": integration_id}, user=plain).errors is not None
    paused = _data(execute_schema(console_schema, pause, {"id": integration_id}, user=admin))["pause_integration"]
    assert paused == {"ok": True, "message": "Paused integration."}

    with system_context(reason="test.integrate.integration_actions.seed_error"):
        conn.refresh_from_db()
        conn.report_status("error", "token expired")

    connected = _data(
        execute_schema(
            console_schema,
            """
            mutation Connect($id: ID!) {
              mark_integration_connected(id: $id) { ok message }
            }
            """,
            {"id": integration_id},
            user=admin
        )
    )["mark_integration_connected"]
    assert connected == {"ok": True, "message": "Connected integration."}
    with system_context(reason="test.integrate.integration_actions.verify"):
        conn.refresh_from_db()
        assert str(conn.lifecycle) == "connected"
        assert str(conn.runtime_status) == "ok"
        assert conn.last_error == ""

    disconnected = _data(
        execute_schema(
            console_schema,
            """
            mutation Disconnect($id: ID!) {
              mark_integration_disconnected(id: $id) { ok message }
            }
            """,
            {"id": integration_id},
            user=admin
        )
    )["mark_integration_disconnected"]
    assert disconnected == {"ok": True, "message": "Disconnected integration."}
    with system_context(reason="test.integrate.integration_actions.verify_disconnect"):
        conn.refresh_from_db()
        assert str(conn.lifecycle) == "disconnected"


def test_webhook_crud_secret_write_only(
    db: None,
) -> None:
    """The webhook secret is a write-only input absent from the output type; delete is admin gated."""

    console_schema = _schema()
    console_sdl = console_schema.as_str()
    # ``secret`` is accepted on the input but never rendered on the output type.
    assert "secret" in _sdl_block(console_sdl, "input webhook_subscriptions_insert_input")
    assert "secret" not in _sdl_block(console_sdl, "type WebhookSubscriptionType")
    # The creator owns a new subscription; ownership is never a client-written column.
    assert "owner" not in _sdl_block(console_sdl, "input webhook_subscriptions_insert_input")
    # The create mutation is contributed to the console mutation root.
    assert "insert_webhook_subscriptions_one(" in _sdl_block(console_sdl, "type Mutation")

    plain = User.objects.create_user(username="webhook-plain", email="plain@example.com")
    admin = _platform_admin("webhook-admin")
    owner = User.objects.create_user(username="webhook-owner", email="owner@example.com")
    # ``createWebhookSubscription`` is admin gated.
    assert (
        execute_schema(
            console_schema,
            """
        mutation CreateWebhook {
          insert_webhook_subscriptions_one(
            object: {target_url: "https://hooks.example/x", secret: "s"}
          ) {
            target_url
          }
        }
        """,
            user=plain
        ).errors
        is not None
    )
    with system_context(reason="test.integrate.webhook_crud.create"):
        subscription = WebhookSubscription.objects.create(
            owner=owner,
            target_url="https://hooks.example.test/events",
            secret="top-secret",
            event_kinds=[_BRIDGE_SYNCED],
        )
    subscription_id = str(subscription.sqid)

    # The created row reads back without ever exposing the secret.
    read_back = _data(
        execute_schema(
            console_schema,
            """
            query Webhook($id: String!) {
              webhook_subscriptions_by_pk(id: $id) {
                target_url
                enabled
                event_kinds
                owner { username }
              }
            }
            """,
            {"id": subscription_id},
            user=admin
        )
    )["webhook_subscriptions_by_pk"]
    assert read_back == {
        "target_url": "https://hooks.example.test/events",
        "enabled": True,
        "event_kinds": [_BRIDGE_SYNCED],
        "owner": {"username": "webhook-owner"},
    }
    # Querying the absent ``secret`` field is a schema error, proving it is write-only.
    secret_query = execute_schema(
        console_schema,
        """
        query Webhook($id: String!) {
          webhook_subscriptions_by_pk(id: $id) { secret }
        }
        """,
        {"id": subscription_id},
        user=admin
    )
    assert secret_query.errors is not None
    assert "secret" in secret_query.errors[0].message

    delete_webhook = """
        mutation DeleteWebhook($id: String!) {
          delete_webhook_subscriptions_by_pk(id: $id) {
            id
          }
        }
    """

    assert execute_schema(console_schema, delete_webhook, {"id": subscription_id}, user=plain).errors is not None

    deleted = _data(execute_schema(console_schema, delete_webhook, {"id": subscription_id}, user=admin))[
        "delete_webhook_subscriptions_by_pk"
    ]
    assert deleted["id"] == subscription_id
    with system_context(reason="test.integrate.webhook_crud.after_delete"):
        assert not WebhookSubscription.objects.filter(pk=subscription.pk).exists()


def test_integration_action_mutations_are_admin_only(
    db: None,
) -> None:
    """sync/test/rotate action mutations are platform-admin gated."""

    console_schema = _schema()
    plain = User.objects.create_user(username="action-plain", email="action-plain@example.com")
    conn = make_integration("action-gate")
    conn_id = _public_id(conn)
    owner = User.objects.create_user(username="action-owner", email="action-owner@example.com")
    with system_context(reason="test.integrate.action_gate.seed"):
        subscription = WebhookSubscription.objects.create(
            owner=owner,
            target_url="https://hooks.example.test/events",
            secret="original-secret",
            event_kinds=[_BRIDGE_SYNCED],
        )
    sub_id = str(subscription.sqid)

    denied = [
        ("mutation($id: ID!){ sync_integration(id: $id){ ok } }", {"id": conn_id}),
        ("mutation($id: ID!){ test_connection(id: $id){ ok } }", {"id": conn_id}),
        ("mutation($id: ID!){ rotate_webhook_secret(id: $id){ ok } }", {"id": sub_id}),
    ]
    for query, variables in denied:
        assert execute_schema(console_schema, query, variables, user=plain).errors is not None


def test_test_connection_probes_the_credential_of_a_parent_integration(
    db: None,
) -> None:
    """A parent-only integration proves its credential; a detached one says so in band."""

    console_schema = _schema()
    admin = _platform_admin("probe-admin")
    conn = make_integration("probe-run")
    mutation = "mutation($id: ID!){ test_connection(id: $id){ ok message } }"

    result = _data(execute_schema(console_schema, mutation, {"id": _public_id(conn)}, user=admin))["test_connection"]
    assert result == {"ok": True, "message": "Credential is usable."}

    with system_context(reason="test integrate detach credential"):
        conn.credential = None
        conn.save(update_fields=["credential"])
    result = _data(execute_schema(console_schema, mutation, {"id": _public_id(conn)}, user=admin))["test_connection"]
    assert result == {"ok": False, "message": "No credential is attached."}


@pytest.mark.parametrize(
    "backend_class, base_url, attached, populated",
    [
        ("openai", "http://inference.internal:8080/v1", False, True),
        ("openai", "http://inference.internal:8080/v1", False, False),
        ("ollama", "https://models.example.test/ollama/v1", False, True),
        ("openai", "https://api.openai.com/v1", True, True),
    ],
)
def test_test_connection_reads_the_concrete_provider_without_syncing_models(
    db: None,
    monkeypatch: Any,
    backend_class: str,
    base_url: str,
    attached: bool,
    populated: bool,
) -> None:
    """Parent-addressed diagnostics exercise SDK auth/transport without catalogue writes."""

    admin = _platform_admin("provider-probe-admin")
    provider = make_integration(
        "provider-probe", model=InferenceProvider, backend_class=backend_class,
        base_url=base_url, **({} if attached else {"credential": None}),
    )
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx2.Response(
                200, json={"object": "list", "data": [{"id": "gpt-4.1", "object": "model"}] if populated else []},
            )
        assert request.url.path.endswith("/api/show")
        return httpx2.Response(200, json={})

    http_client = DefaultHttpxClient(transport=httpx2.MockTransport(handle))

    def client(**kwargs: Any) -> OpenAI:
        return OpenAI(**{**kwargs, "http_client": http_client, "max_retries": 0})

    monkeypatch.setattr("openai.OpenAI", client)
    monkeypatch.setattr("openai.DefaultHttpxClient", lambda **kwargs: http_client)
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-key-must-not-be-used")
    with http_client:
        result = _data(execute_schema(
            _schema(), "mutation($id: ID!){ test_connection(id: $id){ ok message } }",
            {"id": _public_id(provider)}, user=admin
        ))["test_connection"]

    assert result == {"ok": True, "message": "Inference provider is reachable."}
    assert str(requests[0].url) == f"{base_url}/models"
    assert requests[0].headers["Authorization"] == f"Bearer {'x' if attached else 'not-required'}"
    assert all(request.method == "GET" or request.url.path.endswith("/api/show") for request in requests)
    with system_context(reason="test read provider catalogue"):
        assert not InferenceModel.objects.filter(provider=provider).exists()


@pytest.mark.parametrize("failure", [401, 503, "connection"])
def test_test_connection_bounds_provider_transport_failures(
    db: None, monkeypatch: Any, failure: int | str,
) -> None:
    """A real SDK failure is unsuccessful and never puts vendor diagnostics in the payload."""

    admin = _platform_admin("provider-failure-admin")
    provider = make_integration(
        "provider-failure", model=InferenceProvider, backend_class="openai",
        base_url="http://inference.internal:8080/v1", credential=None,
    )

    def handle(request: httpx2.Request) -> httpx2.Response:
        if failure == "connection":
            raise httpx2.ConnectError("private transport diagnostic", request=request)
        return httpx2.Response(int(failure), json={"error": {"message": "private vendor diagnostic"}})

    with DefaultHttpxClient(transport=httpx2.MockTransport(handle)) as http_client:
        monkeypatch.setattr(
            "openai.OpenAI", lambda **kwargs: OpenAI(**kwargs, http_client=http_client, max_retries=0),
        )
        result = _data(execute_schema(
            _schema(), "mutation($id: ID!){ test_connection(id: $id){ ok message } }",
            {"id": _public_id(provider)}, user=admin
        ))["test_connection"]

    assert result == {"ok": False, "message": "Connection test failed."}


@pytest.mark.parametrize(
    "backend_class, expected_message",
    [("openai", "Connection test failed."), ("manual", "Manual inference has no connection to test.")],
)
def test_test_connection_does_not_claim_unsupported_provider_connectivity(
    db: None, monkeypatch: Any, backend_class: str, expected_message: str,
) -> None:
    """Hosted OpenAI still requires owned auth; manual's local empty list is no handshake."""

    admin = _platform_admin("provider-unavailable-admin")
    provider = make_integration(
        "provider-unavailable", model=InferenceProvider, backend_class=backend_class, credential=None,
    )
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-key-must-not-be-used")
    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: pytest.fail("SDK client must not be constructed"))
    result = _data(execute_schema(
        _schema(), "mutation($id: ID!){ test_connection(id: $id){ ok message } }",
        {"id": _public_id(provider)}, user=admin
    ))["test_connection"]

    assert result == {"ok": False, "message": expected_message}


def test_sync_integration_runs_for_an_admin(
    db: None,
) -> None:
    """An admin can queue an integration sync; with no bridges it is a no-op."""

    console_schema = _schema()
    admin = _platform_admin("sync-admin")
    conn = make_integration("sync-run")
    result = _data(
        execute_schema(
            console_schema,
            "mutation($id: ID!){ sync_integration(id: $id){ ok message } }",
            {"id": _public_id(conn)},
            user=admin
        )
    )["sync_integration"]
    # No bridge rows exist, so the queue request finds nothing to run and reports success.
    assert result["ok"] is True
    assert "bridge" in result["message"].lower()


def test_sync_integration_queues_bridge_for_an_admin(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manual integration sync records queued state and defers bridge work."""

    console_schema = _schema()
    admin = _platform_admin("sync-queue-admin")
    bridge = make_integration("sync-queue", backend_class="stub", model=VcsBridge)
    queued: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "angee.integrate.models.enqueue_task",
        lambda _task_name, *, kwargs, **_options: queued.append(kwargs),
    )

    result = _data(
        execute_schema(
            console_schema,
            "mutation($id: ID!){ sync_integration(id: $id){ ok message } }",
            {"id": _public_id(bridge)},
            user=admin
        )
    )["sync_integration"]

    assert result["ok"] is True
    assert result["message"] == "Queued 1 bridge sync(s)."
    assert [kwargs["pk"] for kwargs in queued] == [bridge.pk]
    bridge.refresh_from_db()
    assert bridge.sync_stage == VcsBridge.SyncStage.QUEUED
    assert bridge.sync_progress["queued_at"] == queued[0]["timestamp"]

    projected = _data(
        execute_schema(
            console_schema,
            """
            query BridgeSyncState($id: String!) {
              vcs_bridges_by_pk(id: $id) {
                sync_stage
                sync_error
                sync_progress
                last_sync_summary
                is_syncing
              }
            }
            """,
            {"id": _public_id(bridge)},
            user=admin
        )
    )["vcs_bridges_by_pk"]
    assert projected == {
        "sync_stage": "QUEUED",
        "sync_error": "",
        "sync_progress": bridge.sync_progress,
        "last_sync_summary": {},
        "is_syncing": False,
    }


def test_rotate_webhook_secret_changes_the_stored_secret(
    db: None,
) -> None:
    """Rotation returns a fresh secret once and persists it write-only."""

    console_schema = _schema()
    admin = _platform_admin("rotate-admin")
    owner = User.objects.create_user(username="rotate-owner", email="rotate-owner@example.com")
    with system_context(reason="test.integrate.rotate.seed"):
        subscription = WebhookSubscription.objects.create(
            owner=owner,
            target_url="https://hooks.example.test/events",
            secret="original-secret",
            event_kinds=[_BRIDGE_SYNCED],
        )
    sub_id = str(subscription.sqid)

    result = _data(
        execute_schema(
            console_schema,
            "mutation($id: ID!){ rotate_webhook_secret(id: $id){ ok secret } }",
            {"id": sub_id},
            user=admin
        )
    )["rotate_webhook_secret"]
    assert result["ok"] is True
    assert result["secret"] and result["secret"] != "original-secret"
    with system_context(reason="test.integrate.rotate.verify"):
        stored = WebhookSubscription.objects.get(pk=subscription.pk)
        assert str(stored.secret) == result["secret"]


def test_test_webhook_delivery_records_failure_status(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed test delivery records the HTTP status classified by the model owner."""

    console_schema = _schema()
    admin = _platform_admin("test-webhook-admin")
    owner = User.objects.create_user(username="test-webhook-owner", email="test-webhook-owner@example.com")
    with system_context(reason="test.integrate.webhook_test.seed"):
        subscription = WebhookSubscription.objects.create(
            owner=owner,
            target_url="https://hooks.example.test/events",
            secret="original-secret",
            event_kinds=[_BRIDGE_SYNCED],
        )

    def fail_delivery(self: WebhookSubscription, body: bytes) -> str:
        assert b'"type":"test"' in body
        raise WebhookDeliveryError(
            "service unavailable at https://hooks.example/?token=canary-secret",
            status="503",
        )

    monkeypatch.setattr(WebhookSubscription, "deliver", fail_delivery)

    result = _data(
        execute_schema(
            console_schema,
            "mutation($id: ID!){ test_webhook_delivery(id: $id){ ok message } }",
            {"id": str(subscription.sqid)},
            user=admin
        )
    )["test_webhook_delivery"]

    subscription.refresh_from_db()
    assert result == {"ok": False, "message": "Delivery failed: Webhook returned HTTP 503."}
    assert subscription.last_delivery_status == "503"
    assert subscription.last_error == "Webhook returned HTTP 503."
    assert subscription.consecutive_failures == 1
    assert "canary-secret" not in caplog.text


def test_update_vcs_bridge_lifecycle_accepts_the_lowercase_value(
    db: None,
) -> None:
    """A VCS bridge lifecycle patch accepts the lowercase model value and reads back the enum."""

    console_schema = _schema()
    admin = _platform_admin("lifecycle-admin")
    bridge = make_integration("lifecycle-set", model=VcsBridge, backend_class="stub")
    result = _data(
        execute_schema(
            console_schema,
            """
            mutation($id: String!) {
              update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {lifecycle: "disconnected"}) { lifecycle }
            }
            """,
            {"id": _public_id(bridge)},
            user=admin
        )
    )["update_vcs_bridges_by_pk"]
    assert result["lifecycle"] == "DISCONNECTED"
    with system_context(reason="test.integrate.lifecycle.verify"):
        bridge.refresh_from_db()
        assert str(bridge.lifecycle) == "disconnected"


def test_an_implementation_key_the_registry_no_longer_names_reads_null_in_a_list_and_a_record(db: None) -> None:
    """The column reads nullable: a retired key reads null with no error, a registered one its member as before."""

    del db
    admin = _platform_admin("retired-key-admin")
    retired = make_integration("retired-key", model=VcsBridge, backend_class="stub")
    kept = make_integration("kept-key", model=VcsBridge, backend_class="stub")
    store_column(VcsBridge, retired.pk, "backend_class", "retired")
    schema = _schema()

    listed = _data(execute_schema(schema, "{ vcs_bridges { id backend_class } }", user=admin))["vcs_bridges"]
    record = _data(
        execute_schema(
            schema,
            "query($id: String!) { vcs_bridges_by_pk(id: $id) { backend_class } }",
            {"id": _public_id(retired)},
            user=admin,
        )
    )["vcs_bridges_by_pk"]
    found = _data(
        execute_schema(schema, '{ vcs_bridges(where: {backend_class: {_eq: "retired"}}) { id } }', user=admin)
    )["vcs_bridges"]

    assert {row["id"]: row["backend_class"] for row in listed} == {_public_id(retired): None, _public_id(kept): "STUB"}
    assert record == {"backend_class": None}
    assert found == [{"id": _public_id(retired)}]
    assert "  backend_class: VcsBackendImpl\n" in schema.as_str()


def test_grouping_by_a_column_whose_key_is_retired_is_refused_publicly_in_words_naming_the_column(
    db: None, caplog: pytest.LogCaptureFixture,
) -> None:
    """The grouping library refuses such a group key; the answer names the column, is public and is not retried.

    The refusal is not logged: no logger records it, so neither the stored value nor the request's
    variables reach a log.
    """

    del db
    admin = _platform_admin("retired-key-grouper")
    bridge = make_integration("retired-key-groups", model=VcsBridge, backend_class="stub")
    make_integration("registered-key-groups", model=VcsBridge, backend_class="stub")
    store_column(VcsBridge, bridge.pk, "backend_class", "retired")
    literal = "{ vcs_bridges_groups(group_by: [{field: BACKEND_CLASS}]) { aggregate { count } } }"
    variable = """
        query($groupBy: [vcsBridgesgroupbyspec!]!) { vcs_bridges_groups(group_by: $groupBy) { aggregate { count } } }
    """

    for document, variables in ((literal, {}), (variable, {"groupBy": [{"field": "BACKEND_CLASS"}]})):
        with caplog.at_level(logging.DEBUG):
            caplog.clear()
            result = execute_schema(_schema(), document, variables, user=admin)
        assert caplog.records == []
        assert "retired" not in caplog.text and "BACKEND_CLASS" not in caplog.text
        assert result.data is None
        assert [(error.message, error.extensions) for error in result.errors or []] == [(
            "A record holds an implementation that is not registered, "
            "so this list cannot be grouped by backend class until that is resolved.",
            {"code": "BAD_USER_INPUT"},
        )]
    other = _data(execute_schema(
        _schema(), "{ vcs_bridges_groups(group_by: [{field: LIFECYCLE}]) { aggregate { count } } }", {}, user=admin,
    ))
    assert sum(group["aggregate"]["count"] for group in other["vcs_bridges_groups"]) >= 2


def test_editing_a_row_whose_implementation_key_is_retired_saves_and_keeps_the_key(db: None) -> None:
    """The generic update saves a rename and keeps the key the row holds; choosing an unregistered one is refused."""

    del db
    admin = _platform_admin("retired-key-editor")
    bridge = make_integration("retired-key-edit", model=VcsBridge, backend_class="stub")
    store_column(VcsBridge, bridge.pk, "backend_class", "retired")
    update = """
        mutation($id: String!, $set: vcs_bridges_set_input!) {
          update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: $set) { display_name backend_class }
        }
    """

    target = _public_id(bridge)
    renamed = _data(execute_schema(_schema(), update, {"id": target, "set": {"display_name": "Renamed"}}, user=admin))
    chosen = execute_schema(_schema(), update, {"id": target, "set": {"backend_class": "also-retired"}}, user=admin)

    assert renamed["update_vcs_bridges_by_pk"] == {"display_name": "Renamed", "backend_class": None}
    assert chosen.errors is not None and chosen.errors[0].extensions == {
        "code": "VALIDATION",
        "validationErrors": {"backend_class": ["Value 'also-retired' is not a valid choice."]},
        "formErrors": [],
    }
    stored = VcsBridge._base_manager.get(pk=bridge.pk)
    assert (stored.display_name, stored.backend_class) == ("Renamed", "retired")


def test_a_writer_repairs_a_bridge_s_retired_key_once_and_a_person_who_may_not_write_is_refused(db: None) -> None:
    """The update mutation carries the repair: the registered key saves for a writer, and only once."""

    del db
    admin = _platform_admin("retired-key-repairer")
    outsider = User.objects.create_user(username="retired-key-outsider", email="outsider@example.com")
    bridge = make_integration("retired-key-repair", model=VcsBridge, backend_class="stub")
    store_column(VcsBridge, bridge.pk, "backend_class", "retired")
    update = """
        mutation($id: String!, $set: vcs_bridges_set_input!) {
          update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: $set) { backend_class }
        }
    """
    target = {"id": _public_id(bridge), "set": {"backend_class": "stub"}}

    refused = execute_schema(_schema(), update, target, user=outsider)
    assert refused.errors is not None
    assert VcsBridge._base_manager.values_list("backend_class", flat=True).get(pk=bridge.pk) == "retired"
    repaired = _data(execute_schema(_schema(), update, target, user=admin))
    again = execute_schema(_schema(), update, {**target, "set": {"backend_class": "local"}}, user=admin)

    assert VcsBridge._base_manager.values_list("backend_class", flat=True).get(pk=bridge.pk) == "stub"
    assert repaired["update_vcs_bridges_by_pk"] == {"backend_class": "STUB"}
    assert again.errors is not None and again.errors[0].extensions["validationErrors"] == {
        "backend_class": ["Implementation selection is create-only."],
    }


def test_every_update_input_carries_its_model_s_create_only_selectors_and_the_metadata_names_them() -> None:
    """The resource layer derives it once: an update carries each create-only selector, published create-only
    only where the resource writes it, with the creatable and updatable the server enforces; a read-only
    exposure, as the public schema's directories, publishes ``False``."""

    from django.apps import apps

    labels = {model._meta.label for model in apps.get_models()}
    published: dict[str, dict[tuple[str, str], tuple[bool, bool]]] = {}
    schemas = GraphQLSchemas.from_discovery()
    for schema_name in ("console", "public"):
        schema = schemas.build(schema_name)
        published[schema_name] = {}
        for resource in schema._schema.extensions["angee"]["resources"]:
            if resource["modelLabel"] not in labels:
                continue  # a resource over a projection (``iam.Role``) names no model
            model = apps.get_model(resource["modelLabel"])
            selectors = create_only_selectors(model)
            for field in resource["fields"]:
                writes = field["creatable"] or field["updatable"]
                assert field["createOnly"] is (field["name"] in selectors and writes), (resource["modelLabel"], field)
                if field["createOnly"]:
                    published[schema_name][(resource["modelLabel"], field["name"])] = (
                        field["creatable"], field["updatable"],
                    )
                    if resource["roots"]["update"]:
                        set_input = schema._schema.get_type(f"{resource['roots']['list']}_set_input")
                        assert field["name"] in resource["updateFields"] and field["name"] in set_input.fields

    # (creatable, updatable) where the console writes a create-only selector.
    assert published["console"] == {
        ("agents.InferenceProvider", "backend_class"): (True, True),
        ("integrate_vcs.VcsBridge", "backend_class"): (True, True),
        ("knowledge_integrate_notion.NotionConnection", "backend_class"): (False, True),
        ("messaging.Channel", "backend_class"): (False, True),
        ("posts.Feed", "backend_class"): (False, True),
        ("posts.Feed", "feed_backend_class"): (True, True),
    }
    # The public schema only reads selectors (the directories' `backend_class`): none is create-only there.
    assert published["public"] == {}


_REPAIR_CHOICES = """
    query($record: ID!) { vcs_bridges_repair_choices(id: $record, field: "backend_class") { key defaults } }
"""


def test_a_writer_reads_what_each_implementation_sets_on_a_retired_bridge_and_is_refused_as_the_write_is(
    db: None,
) -> None:
    """The bridges' repair read: each choice's defaults are the config it carries over; a non-admin is refused."""

    del db
    admin = _platform_admin("repair-choices-admin")
    plain = User.objects.create_user(username="repair-choices-plain", email="repair-plain@example.com")
    bridge = make_integration("repair-choices", model=VcsBridge, backend_class="stub")
    store_column(VcsBridge, bridge.pk, "backend_class", "retired")
    with system_context(reason="test.repair.choices"):
        VcsBridge._base_manager.filter(pk=bridge.pk).update(config={"local_root": "/srv/team", "retired_option": True})
    record = {"record": _public_id(bridge)}

    choices = {choice["key"]: choice["defaults"] for choice in _data(
        execute_schema(_schema(), _REPAIR_CHOICES, record, user=admin))["vcs_bridges_repair_choices"]}
    assert choices["local"] == {"config": LocalVCSBackend.carried_config({"local_root": "/srv/team"})}
    assert choices["stub"] == {"config": {"local_root": "/srv/team", "retired_option": True}}

    assert execute_schema(_schema(), _REPAIR_CHOICES, record, user=plain).errors is not None
    unknown = execute_schema(_schema(), _REPAIR_CHOICES, {"record": "vcs_unknown"}, user=admin)
    assert unknown.errors is not None and "backend_class" not in str(unknown.errors[0].extensions)
    registered = make_integration("repair-choices-registered", model=VcsBridge, backend_class="local")
    refused = execute_schema(_schema(), _REPAIR_CHOICES, {"record": _public_id(registered)}, user=admin)
    assert refused.errors is not None and refused.errors[0].extensions["validationErrors"] == {
        "backend_class": ["Implementation selection is create-only."],
    }


@pytest.mark.parametrize(("app_label", "model_name", "root"), [
    ("integrate_vcs", "VcsBridge", "vcs_bridges"),
    ("agents", "InferenceProvider", "inference_providers"),
])
def test_an_administrator_only_resource_admits_its_insert_and_update_by_its_own_permission_classes(
    db: None, app_label: str, model_name: str, root: str,
) -> None:
    """The resource's ``write_permission_classes`` ask before its write backend: its owner may not write it."""

    from django.apps import apps

    del db
    row = make_integration(f"admits-{root}", model=apps.get_model(app_label, model_name))
    admin = _platform_admin(f"admits-{root}-admin")
    schema = GraphQLSchemas.from_discovery().build("console")
    update = f"""
        mutation($id: String!, $set: {root}_set_input!) {{
          update_{root}_by_pk(pk_columns: {{id: $id}}, _set: $set) {{ id }}
        }}
    """
    insert = f"""
        mutation($object: {root}_insert_input!) {{ insert_{root}_one(object: $object) {{ id }} }}
    """
    asked = {"id": _public_id(row), "set": {"name" if model_name == "InferenceProvider" else "display_name": "Renamed"}}

    by_owner = execute_schema(schema, update, asked, user=row.owner)
    inserted = execute_schema(schema, insert, {"object": {"vendor": _public_id(row.vendor)}}, user=row.owner)
    by_admin = execute_schema(schema, update, asked, user=admin)

    for refused in (by_owner, inserted):
        assert refused.errors is not None and refused.errors[0].message == "Platform admin permission required."
    assert by_admin.errors is None, by_admin.errors


# Every selector resource of the framework's hosts: the six with an update root and a repair read, then the
# three without (no update root, so no read in any schema).
_REPAIR_READS = (
    ("agents", "InferenceProvider", "backend_class", "inference_providers"),
    ("integrate_vcs", "VcsBridge", "backend_class", "vcs_bridges"),
    ("knowledge_integrate_notion", "NotionConnection", "backend_class", "notion_connections"),
    ("messaging", "Channel", "backend_class", "channels"),
    ("posts", "Feed", "backend_class", "feeds"),
    ("posts", "Feed", "feed_backend_class", "feeds"),
)
_NO_UPDATE_ROOT = (
    ("calendar", "CalendarSource", "calendar_sources"),
    ("parties", "Directory", "directories"),
    ("storage_integrate", "Mount", "mounts"),
)
_NOT_ADMITTED = ("PERMISSION_DENIED", "This actor may not choose an implementation.")
_ADMIN_REQUIRED = ("PERMISSION_DENIED", "Platform admin permission required.")
# The resources whose own write_permission_classes admit only administrators: asked before the update's resolver,
# so a non-administrator's update is refused in their words before the admission is asked.
_ADMINISTRATOR_WRITES = frozenset({"inference_providers", "vcs_bridges"})
# Who may choose the class when creating, through the console: its insert takes the selector, and the create's
# own gate (the resource's permission classes, or REBAC's create) admits administrators only; or the insert does
# not take it (a connect flow chooses it), or there is no insert root.
_CHOSEN_ON_CREATE = {
    ("inference_providers", "backend_class"): "administrators",
    ("vcs_bridges", "backend_class"): "administrators",
    ("notion_connections", "backend_class"): "not by the insert",
    ("channels", "backend_class"): "no insert root",
    ("feeds", "backend_class"): "not by the insert",
    ("feeds", "feed_backend_class"): "administrators",
}


def _admit_every_signed_in_user(user: Any) -> bool:
    """A test host's choices admission that admits everyone signed in, so the update's own gate decides."""

    return user is not None


def _outcome(result: Any) -> tuple[str, str] | str:
    """``"ok"``, or the first error's code and words."""

    if not result.errors:
        return "ok"
    return (result.errors[0].extensions or {}).get("code", ""), result.errors[0].message


@pytest.mark.parametrize(("app_label", "model_name", "selector", "root"), _REPAIR_READS)
@pytest.mark.parametrize("admission", ["iam", "open"])
def test_a_repair_read_answers_as_the_update_does_for_whom_the_create_flow_admits(
    db: None, settings: Any, app_label: str, model_name: str, selector: str, root: str, admission: str,
) -> None:
    """Four actors, each on its own retired row: the read, the repair update and an insert choosing the class.

    Where the create flow's admission admits the actor (IAM's administrators; every signed-in person under an
    open admission), the read answers exactly as the update does, in the update's words. Where it does not,
    both are refused: the read by the admission, and the update, which names the selector, by the same
    admission, or first by the resource's own administrator-only write permission classes. Write on the record
    grants no choice of class the create flow does not. The insert shows who may choose a class when creating.
    """

    from django.apps import apps
    from rebac import RelationshipTuple, to_object_ref, to_subject_ref, write_relationships

    del db
    if admission == "open":
        settings.ANGEE_IMPL_CHOICES_ADMISSION = f"{__name__}._admit_every_signed_in_user"
    model = apps.get_model(app_label, model_name)
    field = model._meta.get_field(selector)
    registered = field.registered_keys()[0]
    schema = GraphQLSchemas.from_discovery().build("console")
    read = f"query($id: ID!, $field: String!) {{ {root}_repair_choices(id: $id, field: $field) {{ key }} }}"
    update = f"""
        mutation($id: String!, $set: {root}_set_input!) {{
          update_{root}_by_pk(pk_columns: {{id: $id}}, _set: $set) {{ id }}
        }}
    """
    insert = f"mutation($object: {root}_insert_input!) {{ insert_{root}_one(object: $object) {{ id }} }}"
    insert_fields = schema._schema.get_type(f"{root}_insert_input")
    insert_fields = insert_fields.fields if insert_fields is not None else {}

    def chooses_on_create(row: Any, actor: Any) -> str:
        """Whether the console's insert lets ``actor`` choose the class: its create's gate, not the row's validation."""

        if f"insert_{root}_one" not in schema._schema.get_type("Mutation").fields:
            return "no insert root"
        if selector not in insert_fields:
            return "not by the insert"
        values = {selector: registered.upper()}
        if "vendor" in insert_fields:
            values["vendor"] = _public_id(row.vendor)
        result = execute_schema(schema, insert, {"object": values}, user=actor)
        return "refused" if result.errors and result.errors[0].extensions["code"] == "PERMISSION_DENIED" else "admitted"

    def side_by_side(actor_kind: str) -> tuple[Any, Any, str]:
        slug = f"agree-{root[:12]}-{selector[:4]}-{admission}-{actor_kind}".replace("_", "-")
        row = make_integration(slug, model=model)
        store_column(field.model, row.pk, field.column, "retired")
        actor = {
            "admin": lambda: _platform_admin(f"{slug}-admin"),
            "owner": lambda: row.owner,
            "reader": lambda: User.objects.create_user(username=f"{slug}-reader", email=f"{slug}-r@example.com"),
            "stranger": lambda: User.objects.create_user(username=f"{slug}-stranger", email=f"{slug}-s@example.com"),
        }[actor_kind]()
        if actor_kind == "reader":
            # Read on these rows derives from the nearest row declaring a reader: the row, or its parent.
            holders = [row, *(getattr(row, link.name) for link in model._meta.parents.values())]
            with system_context(reason="test.repair.agree.reader"):
                for holder in holders:
                    try:
                        write_relationships([RelationshipTuple(
                            resource=to_object_ref(holder), relation="reader", subject=to_subject_ref(actor),
                        )])
                        break
                    except ValueError:
                        continue
        target = _public_id(row)
        by_read = _outcome(execute_schema(schema, read, {"id": target, "field": selector}, user=actor))
        by_update = _outcome(execute_schema(
            schema, update, {"id": target, "set": {selector: registered.upper()}}, user=actor,
        ))
        return by_read, by_update, chooses_on_create(row, actor)

    on_create = _CHOSEN_ON_CREATE[(root, selector)]
    for actor_kind in ("admin", "owner", "reader", "stranger"):
        by_read, by_update, by_insert = side_by_side(actor_kind)
        if admission == "open" or actor_kind == "admin":
            assert by_read == by_update, (actor_kind, by_read, by_update)
        else:
            assert by_read == _NOT_ADMITTED, (actor_kind, by_read)
            assert by_update == (_ADMIN_REQUIRED if root in _ADMINISTRATOR_WRITES else _NOT_ADMITTED), (
                actor_kind, by_update,
            )
        if on_create == "administrators":
            assert by_insert == ("admitted" if actor_kind == "admin" else "refused"), (actor_kind, by_insert)
        else:
            assert by_insert == on_create, (actor_kind, by_insert)


@pytest.mark.parametrize("implementation", ["base", "integration"])
def test_authorize_update_called_alone_takes_no_row_lock_and_writes_nothing(db: None, implementation: str) -> None:
    """The update's own decision, which the repair read asks before anything is written: no lock, no write.

    Both implementations, the base backend's (feeds) and the integration's (VCS bridges). The statement
    capture finds a ``FOR UPDATE`` on PostgreSQL; on SQLite, which takes no row locks, the guard on
    ``select_for_update`` finds the same intent.
    """

    Feed = apps.get_model("posts", "Feed")

    from angee.graphql.data.hasura import AngeeHasuraWriteBackend
    from angee.graphql.testing.documents import graphql_request
    from angee.integrate.schema import IntegrationWriteBackend

    del db
    model, backend = {
        "base": (Feed, AngeeHasuraWriteBackend), "integration": (VcsBridge, IntegrationWriteBackend),
    }[implementation]
    row = make_integration(f"no-lock-{implementation}", model=model)
    info = SimpleNamespace(context=SimpleNamespace(request=graphql_request(row.owner)))
    locked = AssertionError("authorize_update asked for a row lock")
    with (
        actor_context(row.owner),
        patch.object(QuerySet, "select_for_update", autospec=True, side_effect=locked),
        CaptureQueriesContext(connection) as queries,
    ):
        assert backend(model).authorize_update(info, _public_id(row)).pk == row.pk

    statements = [query["sql"].upper() for query in queries.captured_queries]
    assert statements
    assert [sql for sql in statements if "FOR UPDATE" in sql or "FOR NO KEY UPDATE" in sql] == []
    assert [sql for sql in statements if sql.lstrip().startswith(("INSERT", "UPDATE", "DELETE"))] == []


_ADMISSIONS_ASKED: list[Any] = []


def _admit_and_count(user: Any) -> bool:
    """A test host's choices admission that admits everyone and records whom it was asked about."""

    _ADMISSIONS_ASKED.append(user)
    return True


def test_an_update_asks_the_choices_admission_only_when_it_names_a_create_only_selector(
    db: None, settings: Any,
) -> None:
    """The owner's ordinary update asks nothing more; the same owner's update naming the selector asks once."""

    del db
    settings.ANGEE_IMPL_CHOICES_ADMISSION = f"{__name__}._admit_and_count"
    channel = make_integration("asks-only-selector", model=Channel)
    store_column(Channel, channel.pk, "backend_class", "retired")
    schema = GraphQLSchemas.from_discovery().build("console")
    update = """
        mutation($id: String!, $set: channels_set_input!) {
          update_channels_by_pk(pk_columns: {id: $id}, _set: $set) { id }
        }
    """
    key = Channel._meta.get_field("backend_class").registered_keys()[0].upper()
    _ADMISSIONS_ASKED.clear()

    target = _public_id(channel)
    renamed = execute_schema(schema, update, {"id": target, "set": {"display_name": "Renamed"}}, user=channel.owner)
    assert _outcome(renamed) == "ok" and _ADMISSIONS_ASKED == []
    repaired = execute_schema(schema, update, {"id": target, "set": {"backend_class": key}}, user=channel.owner)
    assert _outcome(repaired) == "ok" and _ADMISSIONS_ASKED == [channel.owner]


@pytest.mark.parametrize(("app_label", "model_name", "root"), _NO_UPDATE_ROOT)
def test_a_selector_resource_without_an_update_root_has_no_repair_read_in_any_schema(
    app_label: str, model_name: str, root: str,
) -> None:
    """No update root, so no read: in no schema of the host, the public one included."""

    schemas = GraphQLSchemas.from_discovery()
    for name in sorted(schemas.names()):
        sdl = schemas.build(name).as_str()
        assert f"{root}_repair_choices" not in sdl, (name, root)
        assert f"update_{root}_by_pk" not in sdl, (name, root)


def test_the_six_repair_reads_are_the_console_s_and_its_metadata_names_each_beside_its_update() -> None:
    """The generated read is ``<res>_repair_choices(id: ID!, field: String!): [ImplChoice!]!`` in the console only."""

    schemas = GraphQLSchemas.from_discovery()
    console = schemas.build("console").as_str()
    for root in sorted({root for *_, root in _REPAIR_READS}):
        assert f"  {root}_repair_choices(id: ID!, field: String!): [ImplChoice!]!\n" in console
    assert "  impl_choices(model: String!, field: String!): [ImplChoice!]!\n" in console
    named = {
        resource.model_label: (resource.roots.repair_choices_name, resource.roots.update_name)
        for resource in schemas.resources("console") if resource.roots.repair_choices_name
    }
    assert named == {
        f"{app}.{model}": (f"{root}_repair_choices", f"update_{root}_by_pk") for app, model, _, root in _REPAIR_READS
    }
    for name in sorted(set(schemas.names()) - {"console"}):
        assert "_repair_choices" not in schemas.build(name).as_str(), name


def test_a_schema_that_would_expose_a_repair_read_without_its_update_root_fails_composition() -> None:
    """The bridges' query type taken without their mutation: composition refuses, naming the resource."""

    addon = SchemaAddon({"console": {
        **{key: tuple(integrate_vcs_schema.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS},
        "mutation": (),
    }})
    base = [
        SchemaAddon({"console": {key: tuple(module.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS}})
        for module in (iam_schema, integrate_schema)
    ]
    with pytest.raises(ImproperlyConfigured) as refused:
        GraphQLSchemas([*base, addon]).build("console")
    assert "integrate_vcs.VcsBridge" in str(refused.value) and "vcs_bridges_repair_choices" in str(refused.value)


def test_the_choices_admission_is_closed_without_its_hook_and_checked_as_an_optional_single_hook(
    db: None, settings: Any,
) -> None:
    """No hook set: nobody is admitted beyond a model's own policy, and the check finds nothing to refuse."""

    from angee.graphql.checks import check_impl_choices_admission

    del db
    admin = _platform_admin("admission-closed-admin")
    bridge = make_integration("admission-closed", model=VcsBridge)
    store_column(VcsBridge, bridge.pk, "backend_class", "retired")
    schema = GraphQLSchemas.from_discovery().build("console")
    choices = 'query { impl_choices(model: "integrate_vcs.VcsBridge", field: "backend_class") { key } }'

    assert _outcome(execute_schema(schema, choices, {}, user=admin)) == "ok"
    settings.ANGEE_IMPL_CHOICES_ADMISSION = ""
    assert check_impl_choices_admission() == []
    assert _outcome(execute_schema(schema, choices, {}, user=admin)) == _NOT_ADMITTED
    repair = execute_schema(schema, _REPAIR_CHOICES, {"record": _public_id(bridge)}, user=admin)
    assert _outcome(repair) == _NOT_ADMITTED
    settings.ANGEE_IMPL_CHOICES_ADMISSION = "angee.iam.permissions.no_such_check"
    assert [message.id for message in check_impl_choices_admission()] == ["angee.E033"]


@pytest.mark.parametrize("name", ["display_name", "lifecycle", "no_such_field"])
def test_a_repair_read_of_a_name_that_is_not_a_create_only_selector_is_a_plain_refusal(db: None, name: str) -> None:
    """A name the resource's update does not carry as a create-only selector refuses in the write's family."""

    del db
    admin = _platform_admin(f"no-repair-{name}".replace("_", "-"))
    bridge = make_integration(f"no-repair-{name}".replace("_", "-"), model=VcsBridge)
    store_column(VcsBridge, bridge.pk, "backend_class", "retired")
    result = execute_schema(GraphQLSchemas.from_discovery().build("console"), """
        query($id: ID!, $field: String!) { vcs_bridges_repair_choices(id: $id, field: $field) { key } }
    """, {"id": _public_id(bridge), "field": name}, user=admin)

    assert result.errors is not None and result.errors[0].extensions["code"] != "INTERNAL"
    assert result.errors[0].extensions["validationErrors"] == {name: [f"integrate_vcs.VcsBridge.{name} has no repair."]}


def test_the_read_offers_a_bridge_s_repair_exactly_when_the_update_allows_it(db: None) -> None:
    """The contract a form reads: the key reads null exactly while its record read and its update are allowed."""

    del db
    admin = _platform_admin("repair-agreement-admin")
    bridge = make_integration("repair-agreement", model=VcsBridge, backend_class="stub")
    store_column(VcsBridge, bridge.pk, "backend_class", "retired")
    read = "query($id: String!) { vcs_bridges_by_pk(id: $id) { backend_class } }"
    update = """
        mutation($id: String!, $set: vcs_bridges_set_input!) {
          update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: $set) { backend_class }
        }
    """
    target = {"id": _public_id(bridge)}

    def state(key: str) -> tuple[bool, bool, bool]:
        """(the key reads null, the record read answers, the update is allowed), the update rolled back."""

        stored = _data(execute_schema(_schema(), read, target, user=admin))["vcs_bridges_by_pk"]["backend_class"]
        offered = execute_schema(_schema(), _REPAIR_CHOICES, {"record": target["id"]}, user=admin).errors is None
        with transaction.atomic():
            allowed = execute_schema(_schema(), update, {**target, "set": {"backend_class": key}}, user=admin)
            transaction.set_rollback(True)
        return stored is None, offered, allowed.errors is None

    assert state("local") == (True, True, True)
    _data(execute_schema(_schema(), update, {**target, "set": {"backend_class": "local"}}, user=admin))
    assert state("stub") == (False, False, False)
    registered = make_integration("repair-agreement-registered", model=VcsBridge, backend_class="local")
    target = {"id": _public_id(registered)}
    assert state("stub") == (False, False, False)


def test_update_vcs_bridge_transfers_its_owner_and_keeps_the_patched_values(db: None) -> None:
    """An authored owner patch runs the transfer verb before the caller saves its other values."""

    admin = _platform_admin("owner-patch-admin")
    bridge = make_integration("owner-patch", model=VcsBridge, backend_class="stub")
    successor = User.objects.create_user(username="owner-patch-successor", email="successor@example.com")
    result = _data(
        execute_schema(
            _schema(),
            """
            mutation($id: String!, $owner: ID!) {
              update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {owner: $owner, display_name: "Handed over"}) {
                display_name
                owner { username }
              }
            }
            """,
            {"id": _public_id(bridge), "owner": str(successor.sqid)},
            user=admin
        )
    )["update_vcs_bridges_by_pk"]
    assert result == {"display_name": "Handed over", "owner": {"username": "owner-patch-successor"}}
    with system_context(reason="test.integrate.owner_patch.verify"):
        bridge.refresh_from_db()
    assert (bridge.owner_id, bridge.display_name) == (successor.pk, "Handed over")


def test_update_vcs_bridge_lifecycle_only_emits_one_state_save(db: None) -> None:
    """A guarded lifecycle patch saves in the transition hook, not again in the caller."""

    console_schema = _schema()
    admin = _platform_admin("lifecycle-save-admin")
    bridge = make_integration("lifecycle-save", model=VcsBridge, backend_class="stub")
    events: list[tuple[str, ...] | None] = []

    def capture_update_fields(sender: Any, instance: Any, update_fields: Any, **kwargs: Any) -> None:
        del sender, kwargs
        if instance.pk == bridge.pk:
            events.append(None if update_fields is None else tuple(sorted(update_fields)))

    post_save.connect(capture_update_fields, sender=VcsBridge, weak=False)
    try:
        result = _data(
            execute_schema(
                console_schema,
                """
                mutation($id: String!) {
                  update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {lifecycle: "paused"}) { lifecycle }
                }
                """,
                {"id": _public_id(bridge)},
                user=admin
            )
        )["update_vcs_bridges_by_pk"]
    finally:
        post_save.disconnect(capture_update_fields, sender=VcsBridge)

    assert result["lifecycle"] == "PAUSED"
    assert len(events) == 1
    assert events[0] is not None and "lifecycle" in events[0]


def test_update_vcs_bridge_lifecycle_accepts_the_graphql_enum_name(
    db: None,
) -> None:
    """A lifecycle patch can echo the read-side GraphQL enum name back to the server."""

    console_schema = _schema()
    admin = _platform_admin("lifecycle-enum-admin")
    bridge = make_integration("lifecycle-enum", model=VcsBridge, backend_class="stub")
    result = _data(
        execute_schema(
            console_schema,
            """
            mutation($id: String!) {
              update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {lifecycle: "PAUSED"}) { lifecycle }
            }
            """,
            {"id": _public_id(bridge)},
            user=admin
        )
    )["update_vcs_bridges_by_pk"]
    assert result["lifecycle"] == "PAUSED"
    with system_context(reason="test.integrate.lifecycle_enum.verify"):
        bridge.refresh_from_db()
        assert str(bridge.lifecycle) == "paused"


def test_native_vcs_writes_remain_admin_only_for_owner(db: None) -> None:
    """Capability ownership cannot bypass the console's admin create/update policy."""

    bridge = make_integration("native-vcs-owner", backend_class="stub", model=VcsBridge)
    with system_context(reason="test.integrate.vcs.owner"):
        owner = bridge.owner
    console = _schema()
    assert (
        execute_schema(
            console,
            """mutation($id: String!) {
          update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {display_name: "Denied"}) { id }
        }""",
            {"id": str(bridge.sqid)},
            user=owner
        ).errors
        is not None
    )
    assert (
        execute_schema(
            console,
            """mutation($vendor: ID!) {
          insert_vcs_bridges_one(object: {vendor: $vendor}) { id }
        }""",
            {"vendor": str(bridge.vendor.sqid)},
            user=owner
        ).errors
        is not None
    )
    with system_context(reason="test.integrate.vcs.owner.verify"):
        bridge.refresh_from_db()
        assert bridge.display_name != "Denied"
        assert VcsBridge.objects.filter(vendor=bridge.vendor).count() == 1


def test_create_vcs_bridge_creates_child_row(
    db: None,
) -> None:
    """VCS bridge create writes the child row directly."""

    console_schema = _schema()
    admin = _platform_admin("vcs-create-admin")
    seed = make_integration("vcs-create")
    result = _data(
        execute_schema(
            console_schema,
            """
            mutation CreateVcs($vendor: ID!, $owner: ID!) {
              insert_vcs_bridges_one(object: {
                  vendor: $vendor,
                  owner: $owner,
                  display_name: "Primary source host",
                  backend_class: "stub",
                  config: {stub_repos: []}
                }
              ) {
                display_name
                backend_class
                lifecycle
                config
              }
            }
            """,
            {
                "vendor": _public_id(seed.vendor.sqid),
                "owner": str(seed.owner.sqid),
            },
            user=admin
        )
    )["insert_vcs_bridges_one"]

    assert result == {
        "display_name": "Primary source host",
        "backend_class": "STUB",
        "lifecycle": "DISCONNECTED",
        "config": {"stub_repos": []},
    }


@pytest.mark.parametrize("name, expected_name", [("Renamed", "Renamed"), (None, "")])
def test_update_vcs_bridge_merges_typed_config(
    db: None,
    name: str | None,
    expected_name: str,
) -> None:
    """Unsent typed options survive patches; removing an option restores its default."""

    original = {
        "local_root": "../custom-checkout",
        "local_name": "Original",
        "local_org": "custom-org",
        "local_default_branch": "develop",
    }
    bridge = make_integration("vcs-config-patch", backend_class="local", model=VcsBridge, config=original)
    result = _data(
        execute_schema(
            _schema(),
            """
            mutation UpdateConfig($id: String!, $config: JSON!) {
              update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {config: $config}) { config }
            }
            """,
            {"id": _public_id(bridge.sqid), "config": {"local_name": name}},
            user=_platform_admin("vcs-config-patch-admin")
        )
    )["update_vcs_bridges_by_pk"]

    expected = {**original, "local_name": expected_name}
    assert result == {"config": expected}
    with system_context(reason="test.integrate.vcs_config_patch.verify"):
        bridge.refresh_from_db()
        assert bridge.config == expected


def test_update_vcs_bridge_rejects_unknown_config_key_after_merge(db: None) -> None:
    """Patch merging still runs the typed config's unknown-key validation on save."""

    bridge = make_integration(
        "vcs-config-patch-invalid",
        backend_class="local",
        model=VcsBridge,
        config={"local_org": "kept"},
    )
    original = dict(bridge.config)
    result = execute_schema(
        _schema(),
        """
        mutation InvalidConfig($id: String!) {
          update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {config: {unknown_local_option: true}}) { id }
        }
        """,
        {"id": _public_id(bridge.sqid)},
        user=_platform_admin("vcs-config-patch-invalid-admin")
    )

    assert result.errors is not None
    assert result.errors[0].extensions == {
        "code": "VALIDATION",
        "validationErrors": {"config.unknown_local_option": ["Extra inputs are not permitted"]},
        "formErrors": [],
    }
    with system_context(reason="test.integrate.vcs_config_patch_invalid.verify"):
        bridge.refresh_from_db()
        assert bridge.config == original


def test_update_vcs_bridge_rejects_backend_switch(
    db: None,
) -> None:
    """A saved child cannot reinterpret its private config under another backend."""

    console_schema = _schema()
    admin = _platform_admin("vcs-update-admin")
    bridge = make_integration("vcs-update", backend_class="stub", model=VcsBridge)
    result = execute_schema(
        console_schema,
        """
            mutation UpdateVcs($id: String!) {
              update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {display_name: "Mutated", backend_class: "local"}) {
                id
              }
            }
            """,
        {"id": _public_id(bridge.sqid)},
        user=admin
    )

    assert result.errors is not None
    assert result.errors[0].extensions["validationErrors"] == {
        "backend_class": ["Implementation selection is create-only."]
    }
    with system_context(reason="test.integrate.vcs_update_backend.verify"):
        bridge.refresh_from_db()
        assert bridge.display_name == ""
        assert bridge.backend_class == "stub"


def test_model_save_rejects_backend_switch_and_scopes_partial_config_validation(
    db: None,
) -> None:
    """The model boundary guards direct writers without blocking unrelated legacy-row updates."""

    bridge = make_integration("vcs-model-impl-guard", backend_class="stub", model=VcsBridge)
    with system_context(reason="test.integrate.vcs_model_impl_guard.load"):
        loaded = VcsBridge.objects.get(pk=bridge.pk)
        loaded.backend_class = "local"
        with pytest.raises(ValidationError, match="Implementation selection is create-only"):
            loaded.save()
        with pytest.raises(ValidationError, match="Implementation selection is create-only"):
            VcsBridge.objects.update_or_create(pk=bridge.pk, defaults={"backend_class": "local"})

        reconstructed = VcsBridge(pk=bridge.pk, backend_class="local")
        with pytest.raises(ValidationError, match="Implementation selection is create-only"):
            reconstructed.save()

        unpersisted = VcsBridge.objects.get(pk=bridge.pk)
        unpersisted.backend_class = "local"
        unpersisted.display_name = "Only this field"
        unpersisted.save(update_fields={"display_name", "updated_at"})
        with pytest.raises(ValidationError, match="Implementation selection is create-only"):
            unpersisted.save()

        deferred_assignment = VcsBridge.objects.only("id").get(pk=bridge.pk)
        deferred_assignment.backend_class = "local"
        with pytest.raises(ValidationError, match="Implementation selection is create-only"):
            deferred_assignment.save(update_fields={"backend_class", "updated_at"})

        VcsBridge.objects.filter(pk=bridge.pk).update(
            backend_class="local",
            config={"unknown_legacy_key": True},
        )
        legacy = VcsBridge.objects.get(pk=bridge.pk)
        legacy.display_name = "Still writable"
        legacy.save(update_fields={"display_name", "updated_at"})
        legacy.config = {"unknown_legacy_key": False}
        with pytest.raises(ValidationError, match="config.unknown_legacy_key"):
            legacy.save(update_fields={"config", "updated_at"})

        deferred = VcsBridge.objects.only("display_name").get(pk=bridge.pk)
        deferred.display_name = "Deferred write"
        deferred.save(update_fields={"display_name", "updated_at"})
        assert deferred.backend_class == "local"
        deferred.backend_class = "github"
        with pytest.raises(ValidationError, match="Implementation selection is create-only"):
            deferred.save(update_fields={"backend_class", "updated_at"})

        refreshed = VcsBridge.objects.get(pk=bridge.pk)
        refreshed.backend_class = "github"
        refreshed.refresh_from_db(fields={"backend_class"})
        assert refreshed.backend_class == "local"
        refreshed.backend_class = "github"
        with pytest.raises(ValidationError, match="Implementation selection is create-only"):
            refreshed.save()


def test_non_create_only_impl_field_remains_editable(db: None) -> None:
    """The integration invariant does not freeze unrelated implementation selectors."""

    provider_field = OAuthClient._meta.get_field("provider_type")
    first, second, *_rest = provider_field.registered_keys()
    with system_context(reason="test.integrate.mutable_impl_field"):
        client = OAuthClient.objects.create(
            slug="mutable-provider-type",
            display_name="Mutable provider type",
            provider_type=first,
        )
        client.provider_type = second
        client.save(update_fields={"provider_type", "updated_at"})
        client.refresh_from_db()
    assert client.provider_type == second


def test_update_vcs_bridge_rejects_unknown_backend_class(
    db: None,
) -> None:
    """VCS backend updates validate through the VCS backend registry."""

    console_schema = _schema()
    admin = _platform_admin("vcs-update-invalid-backend-admin")
    bridge = make_integration("vcs-update-invalid-backend", backend_class="stub", model=VcsBridge)
    result = execute_schema(
        console_schema,
        """
        mutation UpdateVcs($id: String!) {
          update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {backend_class: "none"}) {
            id
          }
        }
        """,
        {"id": _public_id(bridge.sqid)},
        user=admin
    )

    assert result.errors is not None
    assert result.errors[0].extensions["code"] == "VALIDATION"
    assert set(result.errors[0].extensions["validationErrors"]) == {"backend_class"}
    assert result.errors[0].extensions["formErrors"] == []
    with system_context(reason="test.integrate.vcs_update_invalid_backend.verify"):
        bridge.refresh_from_db()
        assert bridge.backend_class == "stub"


def test_update_vcs_bridge_rejects_parent_impl_class(
    db: None,
) -> None:
    """The VCS patch exposes backend_class, not the parent impl_class."""

    console_schema = _schema()
    admin = _platform_admin("vcs-update-parent-impl-admin")
    bridge = make_integration("vcs-update-parent-impl", backend_class="stub", model=VcsBridge)
    result = execute_schema(
        console_schema,
        """
        mutation UpdateVcs($id: String!) {
          update_vcs_bridges_by_pk(pk_columns: {id: $id}, _set: {impl_class: "none"}) {
            id
          }
        }
        """,
        {"id": _public_id(bridge.sqid)},
        user=admin
    )

    assert result.errors is not None
    assert "impl_class" in result.errors[0].message


def _schema() -> Any:
    """Build the merged console schema for these tests."""

    return _schemas().build("console")


def _schemas() -> GraphQLSchemas:
    """Return the owner of the merged integration console schema."""

    addons = [
        SchemaAddon({"console": {key: tuple(module.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS}})
        for module in (graphql_records, iam_schema, integrate_schema, integrate_vcs_schema)
    ]
    return GraphQLSchemas(addons)


def _public_id(value: Any) -> str:
    """Return the public id mutations resolve for ``value``."""

    return str(getattr(value, "sqid", value))


def _sdl_block(sdl: str, header: str) -> str:
    """Return one SDL block by its header prefix."""

    start = sdl.index(header)
    body = sdl.index("{", start)
    end = sdl.index("\n}", body)
    return sdl[start:end]


@pytest.mark.parametrize("keep", ["remote", "local"])
def test_conflict_action_forwards_explicit_choice_to_owner(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
    keep: str,
) -> None:
    admin = _platform_admin(f"conflict-choice-{keep}-admin")
    bridge = make_integration(f"conflict-choice-{keep}", model=Channel)
    with system_context(reason="test explicit conflict action"):
        stream = current_stream(bridge, "contacts", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "one")
        failure = link.record_failure(kind=SyncFailureKind.CONFLICT, code="both_changed")
    calls: list[tuple[str, str]] = []

    def resolve(row: Any, *, keep: str) -> Any:
        calls.append((row.pk, keep))
        return row

    monkeypatch.setattr(SyncFailure, "resolve_conflict", resolve)
    query = """mutation Resolve($stream: ID!, $link: ID, $slot: Int, $keep: ConflictKeep) {
      resolveSyncFailure(stream: $stream, link: $link, slot: $slot, keep: $keep) { ok }
    }"""
    result = _data(
        execute_schema(
            _schema(),
            query,
            {"stream": failure.stream_id, "link": failure.link_id, "slot": failure.slot, "keep": keep.upper()},
            user=admin
        )
    )
    assert result["resolveSyncFailure"]["ok"]
    assert calls == [(failure.pk, keep)]
    invalid = execute_schema(
        _schema(),
        query,
        {"stream": failure.stream_id, "link": failure.link_id, "slot": failure.slot, "keep": "TYPO"},
        user=admin
    )
    assert invalid.errors and "ConflictKeep" in invalid.errors[0].message
    assert len(calls) == 1
    missing = _data(
        execute_schema(
            _schema(), query, {"stream": failure.stream_id, "link": failure.link_id, "slot": failure.slot}, user=admin
        )
    )
    assert not missing["resolveSyncFailure"]["ok"]
    assert len(calls) == 1


def test_owner_credential_patch_refuses_foreign_credentials_as_not_found(db: None) -> None:
    integration = make_integration("credential-patch-owner")
    foreign = make_integration("credential-patch-foreign").credential
    with system_context(reason="test own replacement credential"):
        own = Credential.objects.create_local_credential(
            integration.owner,
            kind="static_token",
            name="Replacement",
            material={"api_key": "fake"},
        )
    schema = _schema()

    def patch(credential: Any) -> Any:
        return execute_schema(
            schema,
            f'''mutation {{
          update_integrations_by_pk(pk_columns: {{id: "{_public_id(integration)}"}},
            _set: {{credential: "{_public_id(credential)}"}}) {{ id }}
        }}''',
            user=integration.owner
        )

    denied = patch(foreign)
    assert denied.errors and "not found" in denied.errors[0].message.lower()
    with system_context(reason="test refused patch is atomic"):
        integration.refresh_from_db()
        assert integration.credential_id != foreign.pk
    assert _data(patch(own))["update_integrations_by_pk"]["id"] == _public_id(integration)
    with system_context(reason="test attached own credential"):
        integration.refresh_from_db()
        assert integration.credential_id == own.pk


def test_parent_typed_integration_uses_the_concrete_selector_for_admissions(db: None) -> None:
    bridge = make_integration("parent-admission", model=VcsBridge, backend_class="stub")
    with system_context(reason="test parent admission needs consent"):
        VcsBridge.objects.filter(pk=bridge.pk).update(credential=None, lifecycle="disconnected")
    result = _data(
        execute_schema(
            _schema(),
            f'''query {{
      integrations_by_pk(id: "{_public_id(bridge)}") {{ can_connect can_resume can_retry_discovery }}
    }}''',
            user=bridge.owner
        )
    )["integrations_by_pk"]
    assert result == {"can_connect": True, "can_resume": False, "can_retry_discovery": False}


@pytest.mark.parametrize("actor_kind", ["owner", "admin"])
def test_connection_admission_query_count_does_not_grow_with_rows(db: None, actor_kind: str) -> None:
    first = make_integration("batched-admission-0", model=VcsBridge, backend_class="stub", lifecycle="paused")
    actor = first.owner if actor_kind == "owner" else _platform_admin("batched-admission-admin")
    schema = _schema()
    query = "{ integrations { display_name can_connect can_resume can_retry_discovery } }"
    _data(execute_schema(schema, query, user=actor))  # Warm Django's model/content-type metadata.
    with CaptureQueriesContext(connection) as single_queries:
        rows = _data(execute_schema(schema, query, user=actor))["integrations"]
    assert len(rows) == 1 and rows[0]["can_resume"] == (actor_kind == "admin")
    for index in range(1, 6):
        make_integration(
            f"batched-admission-{index}",
            model=VcsBridge,
            backend_class="stub",
            owner=first.owner,
            lifecycle="paused",
        )
    with CaptureQueriesContext(connection) as many_queries:
        rows = _data(execute_schema(schema, query, user=actor))["integrations"]
    assert len(rows) == 6 and all(row["can_resume"] == (actor_kind == "admin") for row in rows)
    assert {row["display_name"] for row in rows} == {f"Batched-Admission-{index} (paused)" for index in range(6)}
    assert len(many_queries) <= len(single_queries) + 1


def test_connect_completion_returns_account_switch_as_a_typed_result(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration = make_integration("account-switch-result")
    monkeypatch.setattr(
        integrate_schema.flow,
        "remembered_oauth_client",
        lambda *args: integration.credential.oauth_client,
    )

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise integrate_schema.OAuthFlowError("account_switch_refused", 409)

    monkeypatch.setattr(integrate_schema._connect, "complete_account_connect", refuse)
    result = _data(
        execute_schema(
            _schema(),
            """mutation {
      connect_account_complete(code: "code", state: "state", redirect_uri: "https://app.example/callback") {
        error error_code account { id }
      }
    }""",
            user=integration.owner
        )
    )["connect_account_complete"]
    assert result == {
        "error": "This integration is connected to another account; add a new integration for this one.",
        "error_code": "account_switch_refused",
        "account": None,
    }


@pytest.mark.parametrize(
    ("invalid", "field"),
    [
        ({"kind": ""}, "kind"),
        ({"kind": "oauth"}, "kind"),
        ({"name": ""}, "name"),
        ({"private_key": ""}, "private_key"),
    ],
)
def test_credential_creation_reports_field_errors_and_accepts_corrected_retry(
    db: None,
    invalid: dict[str, str],
    field: str,
) -> None:
    admin = _platform_admin("credential-validation-admin")
    schema = _schema()
    query = """
        mutation CreateCredential($data: CredentialInput!) {
            create_credential(data: $data) { id display_name }
        }
    """
    valid = {"name": "validation-retry", "kind": "ssh_key", "private_key": "synthetic-private-key"}
    failure = execute_schema(schema, query, {"data": {**valid, **invalid}}, user=admin)
    assert failure.errors is not None
    assert len(failure.errors) == 1
    extensions = failure.errors[0].extensions
    assert extensions["code"] == "VALIDATION"
    assert set(extensions["validationErrors"]) == {field}
    assert extensions["formErrors"] == []
    assert valid["private_key"] not in failure.errors[0].message
    with system_context(reason="test refused credential creation"):
        assert not Credential.objects.filter(user=admin).exists()

    created = _data(execute_schema(schema, query, {"data": valid}, user=admin))["create_credential"]
    assert created["display_name"] == valid["name"]
    with system_context(reason="test corrected credential creation"):
        assert Credential.objects.filter(user=admin).count() == 1
        credential = Credential.objects.get(user=admin)
        assert str(credential.sqid) == created["id"]
        assert credential.reveal() == {"private_key": valid["private_key"]}


_PENDING_REFUSAL = "Connection discovery must finish before syncing."


@pytest.mark.parametrize(
    ("action", "kind", "keep", "expected"),
    [
        # Dismissing a failure changes local state only, so discovery does not hold it back.
        ("resolveSyncFailure", SyncFailureKind.SEMANTIC, None, {"ok": True, "message": "Failure resolved."}),
        ("retrySyncFailure", SyncFailureKind.SEMANTIC, None, {"ok": False, "message": _PENDING_REFUSAL}),
        ("resolveSyncFailure", SyncFailureKind.CONFLICT, "REMOTE", {"ok": False, "message": _PENDING_REFUSAL}),
    ],
    ids=["resolve", "retry", "conflict"],
)
@pytest.mark.django_db(transaction=True)  # Conflict resolution reads the remote outside a transaction.
def test_an_integration_refusal_reaches_the_operator_in_band(
    action: str, kind: SyncFailureKind, keep: str | None, expected: dict[str, Any],
) -> None:
    admin = _platform_admin(f"in-band-{action}-{kind}")
    bridge = make_integration(f"in-band-{action.lower()}-{kind}", model=ConnectionBridge)
    with system_context(reason="test an operator action while discovery is pending"):
        assert bridge.finish_discovery(credential_pk=bridge.credential_id, generation=bridge.discovery_generation)
        stream = current_stream(
            bridge, "contacts", kind=StreamKind.RECORD_REPLICA, direction=StreamDirection.BIDIRECTIONAL,
        )
        link = RecordLink.objects.observe(stream, "one")
        failure = link.record_failure(kind=kind, code="refused")
        # A secret re-entered since: discovery is pending again.
        bridge.await_discovery()
    arguments = "stream: $stream, link: $link, slot: $slot" + (", keep: $keep" if keep else "")
    variables = "$stream: ID!, $link: ID, $slot: Int" + (", $keep: ConflictKeep" if keep else "")
    query = f"mutation Act({variables}) {{ {action}({arguments}) {{ ok message }} }}"
    values = {"stream": failure.stream_id, "link": failure.link_id, "slot": failure.slot}
    result = _data(execute_schema(_schema(), query, {**values, **({"keep": keep} if keep else {})}, user=admin))
    assert result[action] == expected
    with system_context(reason="test a refused action changed nothing"):
        assert bool(RecordLink.objects.get(pk=link.pk).failures(open_only=True)) == (not expected["ok"])


def test_integrates_actions_show_an_integration_refusal_and_log_a_permanent_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    @integration_action_guard("Could not act.")
    def act(error: Exception) -> ActionResult:
        raise error

    switch = OAuthFlowError(ACCOUNT_SWITCH_REFUSED, 409)
    with caplog.at_level(logging.WARNING, logger="angee.integrate.schema"):
        assert act(IntegrationError("Try later.", transient=True)) == ActionResult(ok=False, message="Try later.")
        assert act(IntegrationError("The resource is unavailable.")) == ActionResult(
            ok=False, message="The resource is unavailable.",
        )
        assert act(switch) == ActionResult(ok=False, message=switch.public_message, code=ACCOUNT_SWITCH_REFUSED)
    # A permanent refusal needs the operator, so it is logged; a transient one is retried.
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "GraphQL action act refused: The resource is unavailable."),
        ("WARNING", f"GraphQL action act refused: {switch.public_message}"),
    ]


def test_the_shared_action_guard_leaves_an_integration_error_to_its_caller() -> None:
    @action_guard("Could not act.")
    def act() -> ActionResult:
        raise IntegrationError("The resource is unavailable.")

    with pytest.raises(IntegrationError):
        act()


@pytest.mark.django_db
@pytest.mark.parametrize("caller", ("anonymous", "member"))
def test_integration_insert_refuses_before_the_capability_is_validated(
    caller: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller the integration create gate refuses gets the save's own refusal; no validator runs."""

    with system_context(reason="test.integration_insert.vendor"):
        Vendor.objects.create(slug="notion", display_name="Notion")
    user = AnonymousUser() if caller == "anonymous" else User.objects.create_user(username="integration-member")
    spy = Mock(side_effect=ValidationError("Not a label.", code="invalid"))
    monkeypatch.setattr(NotionConnection._meta.get_field("display_name"), "validators", [spy])
    backend = integrate_schema.IntegrationWriteBackend(NotionConnection, public_id_fields=("credential", "owner"))

    with actor_context(user):
        with pytest.raises(PermissionDenied) as refused:
            backend.create(SimpleNamespace(), {"display_name": "Refused"})
        with pytest.raises(PermissionDenied) as saved:
            NotionConnection.objects.build(display_name="Refused").save()

    assert str(refused.value) == str(saved.value)
    spy.assert_not_called()
    assert not NotionConnection._base_manager.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("caller", ("anonymous", "member"))
def test_integration_insert_refuses_an_unknown_key_as_it_refuses_a_known_one(caller: str) -> None:
    """A caller the create gate refuses learns nothing of which implementation keys exist."""

    with system_context(reason="test.integration_insert.vendor"):
        Vendor.objects.create(slug="notion", display_name="Notion")
    user = AnonymousUser() if caller == "anonymous" else User.objects.create_user(username="integration-key-member")
    backend = integrate_schema.IntegrationWriteBackend(NotionConnection, public_id_fields=("credential", "owner"))

    with actor_context(user):
        with pytest.raises(PermissionDenied) as unknown:
            backend.create(SimpleNamespace(), {"display_name": "Refused", "backend_class": "no-such-backend"})
        with pytest.raises(PermissionDenied) as known:
            backend.create(SimpleNamespace(), {"display_name": "Refused", "backend_class": "notion"})

    assert str(unknown.value) == str(known.value)
    assert not NotionConnection._base_manager.exists()


@pytest.mark.django_db
def test_an_unknown_implementation_key_is_refused_on_its_field() -> None:
    """A caller who may create learns the unknown key from its field, as a direct save does."""

    with system_context(reason="test.integration_insert.vendor"):
        vendor = Vendor.objects.create(slug="notion", display_name="Notion")
    admin = _platform_admin("integration-key-admin")
    backend = integrate_schema.IntegrationWriteBackend(NotionConnection, public_id_fields=("credential", "owner"))

    with actor_context(admin), pytest.raises(ValidationError) as validated:
        backend.create(SimpleNamespace(), {"display_name": "Typo", "backend_class": "no-such-backend"})
    with system_context(reason="test.integration_insert.direct"), pytest.raises(ValidationError) as written:
        NotionConnection(display_name="Direct", backend_class="no-such-backend", vendor=vendor).save()

    refusal = {"backend_class": ["Value 'no-such-backend' is not a valid choice."]}
    assert validated.value.message_dict == refusal
    assert written.value.message_dict == refusal
    assert not NotionConnection._base_manager.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("caller", ("anonymous", "member", "admin"))
def test_a_missing_seeded_default_answers_only_once_the_create_is_decided(caller: str) -> None:
    """Without the seeded vendor a refused caller gets the refusal; only an admitted one gets the load guidance."""

    user = {
        "anonymous": lambda: AnonymousUser(),
        "member": lambda: User.objects.create_user(username="seedless-member"),
        "admin": lambda: _platform_admin("seedless-admin"),
    }[caller]()
    backend = integrate_schema.IntegrationWriteBackend(NotionConnection, public_id_fields=("credential", "owner"))

    with actor_context(user):
        if caller == "admin":
            with pytest.raises(ImproperlyConfigured, match="resources load"):
                backend.create(SimpleNamespace(), {"display_name": "Seedless", "backend_class": "notion"})
        else:
            with pytest.raises(PermissionDenied) as known:
                backend.create(SimpleNamespace(), {"display_name": "Seedless", "backend_class": "notion"})
            with pytest.raises(PermissionDenied) as unknown:
                backend.create(SimpleNamespace(), {"display_name": "Seedless", "backend_class": "no-such-backend"})
            assert str(known.value) == str(unknown.value)

    assert not NotionConnection._base_manager.exists()
