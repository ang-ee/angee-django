"""Notion transport and native stream-to-Knowledge outcomes, without external calls."""

from __future__ import annotations

import base64
import json
from contextvars import Context
from datetime import datetime, timedelta
from urllib import parse
from uuid import UUID

import httpx2
import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from import_export.fields import Field
from rebac import actor_context, system_context

from angee.base.testing.permissions import grant_test_relation
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.integrate.credentials import CredentialKind
from angee.integrate.discovery import ConnectionDiscovery
from angee.integrate.errors import IntegrationError
from angee.integrate.http import JSON_MAX_BYTES
from angee.integrate.mappings import FieldMapping, MappingProjection
from angee.integrate.oauth.client import OAuthClientProtocol
from angee.integrate.states import LinkStatus, StreamState, SyncFailureKind
from angee.integrate.streams import advance_stream, open_stream, read_stream_keys, sync_bridge
from angee.integrate.testing.http import mock_transport, request_fields
from angee.integrate.testing.records import make_integration
from angee.knowledge.schema import schemas as knowledge_schemas
from angee.knowledge_integrate_notion.backend import NotionBackend, NotionResponseError
from angee.knowledge_integrate_notion.schema import schemas

pytestmark = pytest.mark.django_db(transaction=True)

Credential = apps.get_model("integrate", "Credential")
ExternalAccount = apps.get_model("integrate", "ExternalAccount")
Link = apps.get_model("knowledge", "Link")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
NotionConnection = apps.get_model("knowledge_integrate_notion", "NotionConnection")
OAuthClient = apps.get_model("integrate", "OAuthClient")
Page = apps.get_model("knowledge", "Page")


def node(number, title, *, parent=None, source=False):
    identity = str(UUID(int=number))
    result = {
        "object": "data_source" if source else "page",
        "id": identity,
        "last_edited_time": "2026-10-26T12:00:00Z",
        "parent": {"type": "workspace", "workspace": True} if parent is None else parent,
        "properties": {"Custom title": {"type": "title", "title": [{"plain_text": title}]}},
    }
    if source:
        result["title"] = [{"plain_text": title}]
    return result


WORKSPACE = str(UUID(int=7001))
"""The workspace the fixture's token ``x`` belongs to."""


def bot_user(workspace):
    """GET /v1/users/me: the token's bot user, whose ``bot`` names its workspace."""
    return {
        "object": "user", "id": str(UUID(int=7000)), "name": "Example integration", "type": "bot",
        "bot": {
            "owner": {"type": "workspace", "workspace": True},
            "workspace_id": workspace, "workspace_name": "Example workspace",
            "workspace_limits": {"max_file_upload_size_in_bytes": 5_368_709_120},
        },
    }


class NotionAPI:
    """A paginated provider fixture; the real transport boundary and driver stay in use."""

    def __init__(self):
        self.nodes = {}
        self.bodies = {}
        self.search = []
        self.sources = {}
        self.requests = []
        self.listings = []
        self.refusals = {}
        # The bot user each token reads at users/me; content reads use the fixture's token ``x``.
        self.me = {"x": bot_user(WORKSPACE)}

    def add(self, value, body="", *, searchable=True):
        self.nodes[value["id"]] = value
        self.bodies[value["id"]] = body
        if searchable:
            self.search.append(value["id"])
        return value["id"]

    def __call__(self, request):
        assert not connection.in_atomic_block, "Provider calls must precede the apply transaction"
        token = request.headers["Authorization"].removeprefix("Bearer ")
        path = str(request.url).removeprefix("https://api.notion.com/v1/")
        self.requests.append((request.method, path))
        if path == "users/me":
            return httpx2.Response(200, json=self.me[token])
        assert token == "x"
        if path in self.refusals:
            refusal = self.refusals[path]
            if isinstance(refusal, Exception):
                raise refusal
            return refusal
        if path == "search" or path.endswith("/query"):
            payload = json.loads(request.content)
            self.listings.append((path, payload))
            keys = self.search if path == "search" else self.sources[path.split("/")[1]]
            if "filter" in payload:
                assert path != "search" and payload["filter"]["timestamp"] == "last_edited_time"
                since = datetime.fromisoformat(payload["filter"]["last_edited_time"]["on_or_after"])
                keys = [key for key in keys if datetime.fromisoformat(self.nodes[key]["last_edited_time"]) >= since]
            order = payload.get("sort", next(iter(payload.get("sorts", [])), None))
            if order is not None:
                assert order["timestamp"] == "last_edited_time"
                keys = sorted(keys, key=lambda key: datetime.fromisoformat(self.nodes[key]["last_edited_time"]),
                              reverse=order["direction"] == "descending")
            start, size = int(payload.get("start_cursor", 0)), payload["page_size"]
            end = start + size
            return httpx2.Response(
                200,
                json={
                    "results": [self.nodes[key] for key in keys[start:end]],
                    "has_more": end < len(keys),
                    "next_cursor": str(end) if end < len(keys) else None,
                },
            )
        key = path.split("/")[1]
        if path.endswith("/markdown"):
            if key not in self.bodies:
                return httpx2.Response(404)
            return httpx2.Response(
                200,
                json={
                    "object": "page_markdown",
                    "id": key,
                    "markdown": self.bodies[key],
                    "truncated": False,
                    "unknown_block_ids": [],
                },
            )
        return httpx2.Response(200, json=self.nodes[key])


@pytest.fixture
def api():
    """Answer Notion's requests at integrate's network seam, so the shared request and its refusals run."""
    provider = NotionAPI()
    with mock_transport(provider):
        yield provider


def discovered(connection):
    """Settle the discovery a new connection awaits, as the worker's fenced apply does after its probe."""
    assert connection.finish_discovery(
        credential_pk=connection.credential_id, generation=connection.discovery_generation,
        discovery=ConnectionDiscovery(data={"workspace_id": WORKSPACE}),
    )
    return connection


def rediscover(connection, api, token, workspace):
    """Re-enter the connection's token as one of ``workspace`` and run the worker's discovery."""
    api.me[token] = bot_user(workspace) if workspace else {**bot_user(WORKSPACE), "bot": {}}
    connection.credential.replace_material({"api_key": token})
    connection.refresh_from_db()
    assert connection.discovery_pending
    outcome = connection.run_discovery(
        credential_pk=connection.credential_id, generation=connection.discovery_generation,
    )
    connection.refresh_from_db()
    return outcome


def replica(connection):
    """The connection's stream positions and record links, as a refused rediscovery must leave them."""
    stream = connection.sync_streams.get()
    return stream.cursor, sorted(stream.links.values_list("pk", "external_key", "source_hash", "target_object_id"))


@pytest.fixture
def bridge(db):
    with system_context(reason="fixtures.load"):
        # The stream driver refuses a page while discovery is pending, as admission does.
        yield discovered(make_integration("notion-test", model=NotionConnection))


def targets(bridge):
    return {
        link.external_key: Page.objects.select_related("markdown").get(pk=link.target_object_id)
        for link in bridge.sync_streams.get().links.filter(target_object_id__isnull=False)
    }


def test_rollback_stamps_the_declared_mapping_in_record_evidence(bridge, api):
    """Rollback preserves progress without labelling older output with a newer mapping."""
    api.add(node(10, "Rollback page"), "Body")
    backend = NotionBackend(integration=bridge)
    stream = open_stream(bridge, "pages", "", backend)
    stream.mapping_version = backend.mapping_version + 1
    stream.save(update_fields=["mapping_version"])
    reopened = open_stream(bridge, "pages", "", backend)
    assert (reopened.pk, reopened.cursor) == (stream.pk, stream.cursor)
    assert advance_stream(reopened, backend).count == 1
    assert reopened.links.get().mapping_version == backend.mapping_version


def test_import_replay_database_rows_and_late_parents(bridge, api):
    parent = node(20, "Parent")
    repeated = "Repeated" * 80
    source_body = '# Body\n\n<span color="red">[[Parent]]</span>'
    child_id = api.add(node(10, repeated, parent={"type": "page_id", "page_id": parent["id"]}), source_body)
    parent_id = api.add(parent, "Root")
    other_id = api.add(node(30, repeated), "Another")
    database_id = api.add(node(40, "Tasks", source=True))
    hidden_id = api.add(
        node(50, "Unindexed", parent={"type": "data_source_id", "data_source_id": database_id}),
        "Database page",
        searchable=False,
    )
    api.sources[database_id] = [hidden_id]
    bridge.config = {"sync_page_bound": 2}
    bridge.save(update_fields=["config"])

    assert sync_bridge(bridge) >= 5
    rows = targets(bridge)
    assert len(rows) == 5
    assert rows[child_id].parent_id == rows[parent_id].pk
    assert rows[hidden_id].parent_id == rows[database_id].pk
    assert rows[database_id].kind == "folder"
    assert rows[child_id].markdown.body == "# Body\n\n[[Parent]]"
    child_link = bridge.sync_streams.get().links.get(external_key=child_id)
    assert child_link.source_payload["content"]["markdown"] == source_body
    assert rows[child_id].title != rows[other_id].title
    assert len(rows[other_id].title) <= Page._meta.get_field("title").max_length
    assert rows[hidden_id].markdown.word_count == 2
    assert bridge.vault.owner_id == bridge.owner_id
    before = {key: (row.pk, row.updated_at, row.parent_id) for key, row in rows.items()}

    api.requests.clear()
    assert sync_bridge(bridge) == 0
    assert not any(path.endswith("/markdown") for _, path in api.requests)
    assert {key: (row.pk, row.updated_at, row.parent_id) for key, row in targets(bridge).items()} == before
    assert bridge.sync_streams.get().cursor == {"watermark": "2026-10-26T12:00:00+00:00"}


def test_remote_update_uses_body_history_and_local_edits_become_conflicts(bridge, api):
    key = api.add(node(1, "Original"), "First")
    sync_bridge(bridge)
    original = targets(bridge)[key]
    api.nodes[key]["properties"]["Custom title"]["title"][0]["plain_text"] = "Renamed"
    api.bodies[key] = "Second"
    api.nodes[key]["last_edited_time"] = "2026-10-26T13:00:00Z"
    assert sync_bridge(bridge) == 1
    updated = targets(bridge)[key]
    assert updated.pk == original.pk
    assert (updated.title, updated.markdown.body) == ("Renamed", "Second")
    assert MarkdownPage.history.filter(id=updated.pk, body="First").exists()
    with actor_context(bridge.owner):
        MarkdownPage.objects.write_body(updated, "Local edit")
    api.bodies[key] = "Remote edit"
    api.nodes[key]["last_edited_time"] = "2026-10-26T14:00:00Z"
    sync_bridge(bridge)
    assert targets(bridge)[key].markdown.body == "Local edit"
    link = bridge.sync_streams.get().links.get(external_key=key)
    failure = next(failure for failure in link.failures(open_only=True) if failure.kind == SyncFailureKind.CONFLICT)
    failure.resolve_conflict(keep="remote")
    assert targets(bridge)[key].markdown.body == "Remote edit"
    assert not bridge.sync_streams.get().links.get(external_key=key).failures(open_only=True)


def test_link_rewriting_resolves_forward_references_and_remaps_saved_option(bridge, api):
    first_id, second_id = str(UUID(int=1)), str(UUID(int=2))
    first_body = f'[Next **page**](https://notion.so/{second_id})'
    api.add(node(1, "First"), first_body)
    api.add(node(2, "Second # [page]"), f'<mention-page url="https://notion.so/{first_id}">Back</mention-page>')
    bridge.config = {"sync_page_bound": 1}
    bridge.save(update_fields=["config"])
    sync_bridge(bridge)
    rows = targets(bridge)
    identities = {key: row.pk for key, row in rows.items()}
    assert rows[first_id].markdown.body == f'[Next **page**](<{rows[second_id].wikilink_url}>)'
    assert rows[second_id].markdown.body == f'[Back](<{rows[first_id].wikilink_url}>)'
    assert Link.objects.get(source_page=rows[first_id]).target_page_id == rows[second_id].pk
    assert sync_bridge(bridge) == 0

    bridge.rewrite_page_links = False
    bridge.save(update_fields=["rewrite_page_links"])
    assert sync_bridge(bridge) == 2
    assert targets(bridge)[first_id].markdown.body == first_body
    assert sync_bridge(bridge) == 0
    bridge.rewrite_page_links = True
    bridge.save(update_fields=["rewrite_page_links"])
    assert sync_bridge(bridge) == 2
    assert {key: row.pk for key, row in targets(bridge).items()} == identities
    assert sync_bridge(bridge) == 0


def test_late_target_and_rename_refresh_links_without_overwriting_local_edits(bridge, api):
    remote_target = str(UUID(int=2))
    original = f'[Later](https://notion.so/{remote_target})'
    source = api.add(node(1, "Source"), original)
    sync_bridge(bridge)
    assert targets(bridge)[source].markdown.body == original
    api.add(node(2, "Target"), "Body")
    sync_bridge(bridge)
    assert "wikilink:Target" in targets(bridge)[source].markdown.body
    api.nodes[remote_target]["properties"]["Custom title"]["title"][0]["plain_text"] = "Renamed"
    sync_bridge(bridge)
    assert "wikilink:Renamed" in targets(bridge)[source].markdown.body
    assert sync_bridge(bridge) == 0

    with actor_context(bridge.owner):
        MarkdownPage.objects.write_body(targets(bridge)[source], "Local edit")
    bridge.rewrite_page_links = False
    bridge.save(update_fields=["rewrite_page_links"])
    sync_bridge(bridge)
    assert targets(bridge)[source].markdown.body == "Local edit"
    link = bridge.sync_streams.get().links.get(external_key=source)
    assert any(failure.kind == SyncFailureKind.CONFLICT for failure in link.failures(open_only=True))


@pytest.mark.parametrize(("truncated", "markdown", "code"), [
    (True, "partial", "notion_incomplete_markdown"),
    (False, "<custom-block/>", "notion_unsupported_markup"),
])
def test_incomplete_content_is_quarantined_without_overwriting_good_body(bridge, api, truncated, markdown, code):
    key = api.add(node(1, "Complete"), "Keep this")
    sync_bridge(bridge)
    api.nodes[key]["last_edited_time"] = "2026-10-26T13:00:00Z"
    api.refusals[f"pages/{key}/markdown"] = httpx2.Response(
        200,
        json={
            "object": "page_markdown",
            "id": key,
            "markdown": markdown,
            "truncated": truncated,
            "unknown_block_ids": [str(UUID(int=9))] if truncated else [],
        },
    )
    api.add(node(2, "Healthy"), "Arrives")
    sync_bridge(bridge)
    assert targets(bridge)[key].markdown.body == "Keep this"
    assert Page.objects.filter(vault=bridge.vault, title="Healthy").exists()
    link = bridge.sync_streams.get().links.get(external_key=key)
    failure = link.failures(open_only=True)[0]
    assert failure.code == code
    assert failure.source_label == "Complete"
    assert failure.source_url == f"https://www.notion.so/{UUID(key).hex}"
    assert failure.message
    assert bridge.open_failure_count == 1


def test_rate_limit_preserves_cursor_and_honors_retry_after(bridge, api):
    key = api.add(node(1, "Page"), "Body")
    backend = NotionBackend(bridge)
    definition = tuple(backend.streams())[0]
    stream = open_stream(bridge, definition.key, definition.partition, backend, definition=definition)
    api.refusals[f"pages/{key}/markdown"] = httpx2.Response(429, headers={"Retry-After": "12"})
    with pytest.raises(NotionResponseError) as error:
        advance_stream(stream, backend)
    assert error.value.retry_after == timedelta(seconds=12)
    stream.refresh_from_db()
    assert stream.cursor == {}
    assert not stream.links.exists()
    api.refusals.clear()
    assert sync_bridge(bridge) == 1


@pytest.mark.parametrize("refusal", [
    pytest.param(httpx2.Response(429, headers={"Retry-After": "1"}), id="rate-limit"),
    pytest.param(httpx2.ReadTimeout("slow"), id="transport-failure-is-notions-transient-refusal"),
])
def test_a_transient_refusal_after_progress_commits_completed_pages(bridge, api, refusal):
    first = api.add(node(1, "First"), "Imported once")
    second = api.add(node(2, "Second"), "After retry")
    backend = NotionBackend(bridge)
    definition = tuple(backend.streams())[0]
    stream = open_stream(bridge, definition.key, definition.partition, backend, definition=definition)
    api.refusals[f"pages/{second}/markdown"] = refusal
    assert advance_stream(stream, backend).count == 1
    stream.refresh_from_db()
    assert len(stream.cursor["pending"]) == 1
    with pytest.raises(NotionResponseError):
        advance_stream(stream, backend)
    api.refusals.clear()
    assert sync_bridge(bridge) == 1
    assert api.requests.count(("GET", f"pages/{first}/markdown")) == 1
    assert len(targets(bridge)) == 2


@pytest.mark.parametrize(("answer", "transient", "message"), [
    pytest.param(httpx2.Response(503), True, "Notion is temporarily unavailable (HTTP 503).", id="outage"),
    pytest.param(httpx2.Response(429), True, "Notion is rate limiting requests (HTTP 429).", id="rate-limit"),
    pytest.param(httpx2.Response(409), False, "Notion refused the request (HTTP 409).", id="other-status"),
    pytest.param(httpx2.ReadTimeout("slow"), True, "Notion did not answer.", id="transport-failure"),
    pytest.param(
        httpx2.Response(200, text="not json"), False, "Notion returned an unreadable response.", id="unreadable",
    ),
    pytest.param(
        httpx2.Response(200, content=b" " * (JSON_MAX_BYTES + 1)), False, "Notion returned an oversized response.",
        id="oversized-listing-is-permanent",
    ),
])
def test_a_refused_listing_fails_the_page_in_notions_own_words(bridge, api, answer, transient, message):
    """The listing is the stream's own request: its refusal is Notion's error, classified by integrate's rule."""
    api.add(node(1, "Page"), "Body")
    api.refusals["search"] = answer
    backend = NotionBackend(bridge)
    definition = tuple(backend.streams())[0]
    stream = open_stream(bridge, definition.key, definition.partition, backend, definition=definition)
    with pytest.raises(IntegrationError) as refused:
        advance_stream(stream, backend)
    assert (refused.value.transient, str(refused.value)) == (transient, message)


@pytest.mark.parametrize(("answer", "code"), [
    pytest.param(httpx2.Response(200, content=b" " * (JSON_MAX_BYTES + 1)), "notion_page_oversized", id="oversized"),
    pytest.param(httpx2.Response(200, text="not json"), "notion_page_unreadable", id="unreadable"),
])
def test_a_page_whose_content_cannot_be_read_is_that_pages_refusal_and_its_neighbours_continue(
    bridge, api, answer, code,
):
    """One record's oversized or unreadable answer is quarantined as its own refusal; the stream still completes."""
    key = api.add(node(1, "Huge"), "Body")
    api.add(node(2, "Healthy"), "Arrives")
    api.refusals[f"pages/{key}/markdown"] = answer
    sync_bridge(bridge)
    assert Page.objects.filter(vault=bridge.vault, title="Healthy").exists()
    stream = bridge.sync_streams.get()
    assert stream.cursor == {"watermark": "2026-10-26T12:00:00+00:00"}
    assert stream.links.get(external_key=key).failures(open_only=True)[0].code == code


@pytest.mark.parametrize("status", [403, 404])
def test_unavailable_page_does_not_block_neighbors_or_erase_prior_content(bridge, api, status):
    key = api.add(node(1, "Private"), "Keep this")
    sync_bridge(bridge)
    api.nodes[key]["last_edited_time"] = "2026-10-26T13:00:00Z"
    api.refusals[f"pages/{key}/markdown"] = httpx2.Response(status)
    api.add(node(2, "Healthy"), "Arrives")
    sync_bridge(bridge)
    assert targets(bridge)[key].markdown.body == "Keep this"
    assert len(targets(bridge)) == 2
    link = bridge.sync_streams.get().links.get(external_key=key)
    assert link.failures(open_only=True)[0].code == "notion_page_unavailable"
    api.refusals.clear()
    api.bodies[key] = "Available again"
    sync_bridge(bridge)
    assert targets(bridge)[key].markdown.body == "Available again"


def test_unavailable_database_does_not_block_later_databases(bridge, api):
    missing = api.add(node(1, "Lost access", source=True))
    healthy = api.add(node(2, "Available", source=True))
    child = api.add(node(3, "Row"), "Imported", searchable=False)
    api.sources[healthy] = [child]
    api.refusals[f"data_sources/{missing}/query"] = httpx2.Response(404)
    sync_bridge(bridge)
    assert targets(bridge)[child].markdown.body == "Imported"
    link = bridge.sync_streams.get().links.get(external_key=missing)
    assert link.failures(open_only=True)[0].code == "notion_page_unavailable"


def test_disappearing_search_results_do_not_delete_imports(bridge, api):
    key = api.add(node(1, "Retained"), "Still here")
    sync_bridge(bridge)
    api.search.clear()
    assert sync_bridge(bridge) == 0
    assert targets(bridge)[key].markdown.body == "Still here"


def test_known_databases_keep_syncing_when_search_omits_them(bridge, api):
    source = api.add(node(1, "Database", source=True))
    api.sources[source] = []
    sync_bridge(bridge)
    api.search.clear()
    child = api.add(
        node(2, "Unindexed row", parent={"type": "data_source_id", "data_source_id": source}),
        "Found through the known database",
        searchable=False,
    )
    api.sources[source] = [child]
    assert sync_bridge(bridge) == 1
    assert targets(bridge)[child].parent_id == targets(bridge)[source].pk


def test_remote_trash_retains_knowledge_and_can_be_restored(bridge, api):
    key = api.add(node(1, "Retained"), "Keep this")
    sync_bridge(bridge)
    before = targets(bridge)[key]
    api.nodes[key]["in_trash"] = True
    assert sync_bridge(bridge) == 1
    link = bridge.sync_streams.get().links.get(external_key=key)
    assert link.applied_base.source_hash == ""
    assert link.applied_base.tombstoned_at is not None
    assert targets(bridge)[key].markdown.body == "Keep this"
    assert targets(bridge)[key].updated_at == before.updated_at
    assert sync_bridge(bridge) == 0
    api.nodes[key]["in_trash"] = False
    api.bodies[key] = "Restored"
    assert sync_bridge(bridge) == 1
    assert targets(bridge)[key].pk == before.pk
    assert targets(bridge)[key].markdown.body == "Restored"


def test_deadline_keeps_pending_records_even_after_final_listing(bridge, api):
    for number in range(1, 4):
        api.add(node(number, f"Page {number}"), f"Body {number}")
    backend = NotionBackend(bridge)
    definition = tuple(backend.streams())[0]
    stream = open_stream(bridge, definition.key, definition.partition, backend, definition=definition)
    first = advance_stream(stream, backend, deadline=0)
    assert first.count == 1
    assert len(first.stream.cursor["pending"]) == 2
    assert sync_bridge(bridge) == 2
    assert len(targets(bridge)) == 3


def test_vault_is_private_and_a_transferred_connection_cannot_write_it(bridge, api):
    author = {"object": "user", "id": str(UUID(int=99))}
    value = {**node(1, "Private"), "created_by": author, "last_edited_by": author}
    key = api.add(value, "Private content")
    sync_bridge(bridge)
    link = bridge.sync_streams.get().links.get(external_key=key)
    assert link.source_payload["node"]["created_by"]["id"] == author["id"]
    assert link.source_payload["node"]["last_edited_by"]["id"] == author["id"]
    assert targets(bridge)[key].created_by_id == bridge.owner_id
    outsider = create_user("outsider")
    with actor_context(outsider):
        assert not Page.objects.with_actor(outsider).filter(vault_id=bridge.vault_id).exists()
    bridge.owner = outsider
    bridge.save(update_fields=["owner"])
    with pytest.raises((PermissionDenied, ObjectDoesNotExist)):
        sync_bridge(bridge)


def test_console_sync_status_tracks_baseline_across_batches(bridge, api):
    api.add(node(1, "First"), "Body")
    rejected = api.add(node(2, "Unsupported"), "<custom-block/>")
    api.add(node(3, "Later"), "Body")
    backend = NotionBackend(integration=bridge)
    stream = open_stream(bridge, "pages", "", backend)
    schema = addon_schema(schemas, "console", knowledge_schemas)
    document = """
        query SyncStatus($id: String!) {
          notion_connections_by_pk(id: $id) {
            sync_status sync_stage sync_activity sync_observed_count sync_record_count
            open_failure_count scheduled_sync_at last_sync_items
          }
        }
    """

    def status():
        result = execute_schema(schema, document, {"id": str(bridge.sqid)}, user=bridge.owner)
        assert result.errors is None
        return result.data["notion_connections_by_pk"]

    assert status()["sync_record_count"] == 0
    now = timezone.now()
    with bridge.sync_lock():
        assert bridge.mark_sync_started(now=now)
        assert status()["sync_status"] == "IMPORTING"
        assert status()["sync_activity"] is None
        first = advance_stream(stream, backend, page_bound=2)
        assert not first.exhausted
        bridge.report_progress("syncing", message="Fetched the first page")
        active = status()
        assert active["sync_activity"] == "Fetched the first page"
        assert active["scheduled_sync_at"] is None
        bridge.record_sync(first.count, now=now)

    waiting = status()
    assert waiting == {
        "sync_status": "WAITING_TO_RESUME_IMPORT",
        "sync_stage": "COMPLETED",
        "sync_activity": None,
        "sync_observed_count": 2,
        "sync_record_count": 1,
        "open_failure_count": 1,
        "scheduled_sync_at": bridge.next_sync_at.isoformat(),
        "last_sync_items": 1,
    }

    with bridge.sync_lock():
        assert bridge.mark_sync_started(now=now + timedelta(minutes=5))
        assert status()["sync_activity"] is None
        landed = sync_bridge(bridge)
        bridge.record_sync(landed, now=now + timedelta(minutes=5))

    done = status()
    assert done["sync_status"] == "COMPLETE_WITH_ISSUES"
    assert done["sync_observed_count"] == 3
    assert done["sync_record_count"] == 2
    assert done["open_failure_count"] == 1
    assert done["last_sync_items"] == 1
    assert first.stream.links.filter(external_key=rejected).exists()


def test_sync_action_requires_write_access(monkeypatch):
    with system_context(reason="test.notion.action.setup"):
        connection = make_integration("notion-action", model=NotionConnection)
    schema = addon_schema(schemas, "console", knowledge_schemas)
    queued = []

    def request_sync(row):
        queued.append(row)
        return True

    monkeypatch.setattr(NotionConnection, "request_sync", request_sync)
    mutation = "mutation Sync($id: ID!) { sync_notion_connection(id: $id) { ok } }"
    variables = {"id": str(connection.sqid)}
    for user in (AnonymousUser(), create_user("notion-outsider")):
        result = execute_schema(schema, mutation, variables, user=user)
        assert result.errors or not result.data["sync_notion_connection"]["ok"]
        assert not queued
    result = execute_schema(schema, mutation, variables, user=connection.owner)
    assert result.errors is None
    assert result.data["sync_notion_connection"]["ok"]
    assert [row.pk for row in queued] == [connection.pk]


def test_rewrite_converts_original_markup_once(bridge, api):
    destination = api.add(node(2, "Destination"), "Target")
    source = api.add(node(1, "Source"),
        f'<unknown url="https://example.com" alt="a &lt;b&gt; c"/> '
        f'<page url="https://notion.so/{destination}">Target</page>')
    sync_bridge(bridge)
    assert bridge.sync_streams.get().cursor == {"watermark": "2026-10-26T12:00:00+00:00"}
    assert "a <b> c" in targets(bridge)[source].markdown.body


@pytest.mark.parametrize("token_request_format", ["form", "json"])
def test_notion_oauth_exchange_uses_basic_auth_and_token_response_identity(token_request_format):
    """Notion's preset authorizes per user, authenticates with HTTP Basic and labels the account from the token."""
    with system_context(reason="test.notion.oauth.client"):
        client = OAuthClient.objects.create(
            slug="notion", display_name="Notion", provider_type="notion",
            client_id="notion-client", client_secret="notion-secret", token_request_format=token_request_format,
        )
    callback = "https://app.example/integrate/oauth/callback"
    protocol = OAuthClientProtocol(client)
    query = parse.parse_qs(parse.urlsplit(protocol.authorize_url(
        state="state-token", redirect_uri=callback, scopes=client.default_scope_values, code_challenge="challenge",
    )).query)
    assert client.configuration_state == "ready"
    assert (client.token_endpoint_auth_method, client.token_identity_keys) == (
        "client_secret_basic", ["bot_id", "workspace_id", "workspace_name", "owner"],
    )
    assert query["owner"] == ["user"]
    assert "scope" not in query and "code_challenge" not in query

    token = {
        "access_token": "notion-access", "token_type": "bearer", "bot_id": "bot-1", "workspace_id": "ws-1",
        "workspace_name": "Acme", "workspace_icon": None,
        "owner": {"type": "user", "user": {"id": "user-1", "avatar_url": None, "person": {"email": "a@example.com"}}},
    }
    with mock_transport(lambda request: httpx2.Response(200, json=token)) as requests:
        assert protocol.exchange_code(code="auth-code", redirect_uri=callback) == {"access_token": "notion-access"}
    [request] = requests
    assert str(request.url) == "https://api.notion.com/v1/oauth/token"
    assert request.headers["authorization"] == "Basic " + base64.b64encode(b"notion-client:notion-secret").decode()
    fields = request_fields(request)
    assert "client_secret" not in fields
    assert {"grant_type": "authorization_code", "code": "auth-code", "redirect_uri": callback}.items() <= fields.items()
    claims = protocol.token_response_claims
    assert set(claims) == {"bot_id", "workspace_id", "workspace_name", "owner"}
    assert client.external_id_from_claims(claims) == "bot-1"
    assert client.email_from_claims(claims) == "a@example.com"
    assert client.display_name_from_claims(claims, "a@example.com") == "Acme"


def test_connect_resolves_the_vendor_registration_and_oauth_credentials_sync(api):
    """Connect uses the `notion` registration; its OAuth grant reaches Notion as the same bearer token."""
    with system_context(reason="test.notion.oauth.connect"):
        connection = discovered(make_integration(
            "notion", model=NotionConnection, kind=CredentialKind.OAUTH, material={"access_token": "x"},
        ))
        assert connection.connection_oauth_slug() == "notion"
        assert connection.is_oauth_connectable()
        key = api.add(node(1, "Shared page"), "Body")
        assert sync_bridge(connection) == 1
        assert targets(connection)[key].markdown.body == "Body"


def test_discovery_reads_the_workspace_its_token_belongs_to(bridge, api):
    discovery = NotionBackend(bridge).discover_connection(bridge.credential)
    assert discovery.data == {"workspace_id": WORKSPACE} and discovery.credential is None
    assert api.requests == [("GET", "users/me")]
    assert bridge.subscription_state["workspace_id"] == WORKSPACE


@pytest.mark.parametrize("workspace", [WORKSPACE, str(UUID(int=7002))])
def test_a_reentered_token_must_belong_to_the_connection_workspace(bridge, api, workspace):
    api.add(node(1, "Shared page"), "Body")
    assert sync_bridge(bridge) == 1
    before = replica(bridge)
    outcome = rediscover(bridge, api, "re-entered", workspace)
    assert replica(bridge) == before
    assert bridge.subscription_state["workspace_id"] == WORKSPACE
    if workspace == WORKSPACE:
        assert outcome == {"ok": True, "reason": "applied"} and bridge.discovery_ready
        return
    assert outcome == {"ok": False, "reason": "discovery-failed"} and not bridge.discovery_ready
    assert bridge.last_error == "This connection belongs to another Notion workspace; create a separate connection."
    with pytest.raises(IntegrationError, match="discovery must finish"):
        bridge.request_sync()


def test_a_connection_discovered_before_it_kept_a_workspace_records_one(bridge, api):
    type(bridge)._base_manager.filter(pk=bridge.pk).update(subscription_state={})
    bridge.refresh_from_db()
    other = str(UUID(int=7002))
    assert rediscover(bridge, api, "re-entered", other) == {"ok": True, "reason": "applied"}
    assert bridge.subscription_state["workspace_id"] == other and bridge.discovery_ready


def test_a_token_that_names_no_workspace_is_refused_not_matched(bridge, api):
    assert rediscover(bridge, api, "re-entered", None) == {"ok": False, "reason": "discovery-failed"}
    assert bridge.last_error == (
        "Notion did not say which workspace this token belongs to; "
        "reconnect Notion or attach an internal integration's API token."
    )
    assert bridge.subscription_state["workspace_id"] == WORKSPACE and not bridge.discovery_ready


def test_an_oauth_connection_keeps_the_workspace_its_grant_was_authorized_for(api):
    """A connection made before discovery kept a workspace is checked against its account's token answer."""
    with system_context(reason="test.notion.oauth.workspace"):
        connection = discovered(make_integration(
            "notion-grant", model=NotionConnection, kind=CredentialKind.OAUTH, material={"access_token": "x"},
        ))
        account = ExternalAccount.objects.link(
            connection.credential.oauth_client, "bot-1", owner=connection.owner,
            identity_claims={"bot_id": "bot-1", "workspace_id": WORKSPACE},
        )
        connection.attach_connection(Credential.objects.upsert_for_user(
            connection.owner, connection.credential.oauth_client, CredentialKind.OAUTH, {"access_token": "x"},
            external_account=account,
        ))
        type(connection)._base_manager.filter(pk=connection.pk).update(subscription_state={})
        connection.refresh_from_db()
        token = Credential.objects.create_local_credential(
            connection.owner, kind=CredentialKind.STATIC_TOKEN, name="Another workspace", material={"api_key": "other"},
        )
        api.me["other"] = bot_user(str(UUID(int=7002)))
        connection.attach_connection(token)
        assert connection.account_id == account.pk and connection.discovery_pending
        outcome = connection.run_discovery(
            credential_pk=connection.credential_id, generation=connection.discovery_generation,
        )
        connection.refresh_from_db()
    assert outcome == {"ok": False, "reason": "discovery-failed"}
    assert connection.last_error == "This connection belongs to another Notion workspace; create a separate connection."


def test_an_apply_without_a_workspace_is_the_no_workspace_refusal(bridge):
    bridge.await_discovery()
    with pytest.raises(IntegrationError, match="did not say which workspace"):
        bridge.finish_discovery(
            credential_pk=bridge.credential_id, generation=bridge.discovery_generation, discovery=ConnectionDiscovery(),
        )


class NotionFixtureMapping(FieldMapping):
    """Land test observations through Knowledge's native page factory."""

    key = "notion_fixture"
    prepared: list[list[tuple[str | None, str | None]]] = []
    target_model = "knowledge.Page"
    required_fields = frozenset({"title"})
    fields = {
        "title": Field(attribute="title", column_name="title"),
        "parent": Field(attribute="parent", column_name="parent"),
        "value": Field(attribute="value", column_name="value"),
    }

    def project(self, row, *, integration, external_key, config):
        del external_key, config
        parent = None
        if row.get("parent"):
            link = apps.get_model("integrate", "RecordLink").objects.filter(
                stream__integration_id=integration.pk, stream__key="mapped:0010",
                external_key=row["parent"][0], status=LinkStatus.CURRENT,
            ).first()
            if link is not None:
                parent = link.target_object_id
        return MappingProjection({**row, "parent": parent}, dependency_digest=parent or "")

    def prepare_records(self, stream, records):
        assert connection.in_atomic_block
        self.prepared.append([
            (link.external_key if link else None, values.get("title") if values else None)
            for link, values in records
        ])

    def apply_record(self, values, *, link, owner, config):
        del config
        title = f"Mapped {values['title']}"
        target = link.target
        if target is None:
            vault = link.stream.integration.concrete_capability().vault
            target = Page.objects.create_in(vault, title=title)
        if target.title != title or str(target.parent_id or "") != (values["parent"] or ""):
            parent = Page.objects.get(pk=values["parent"]) if values["parent"] else None
            if target.parent_id != (parent.pk if parent else None):
                target.reparent(parent)
            target.title = title
            target.save(update_fields=["title", "updated_at"])
        return target


@pytest.fixture
def source_binding(bridge, api, settings):
    NotionFixtureMapping.prepared.clear()
    settings.ANGEE_FIELD_MAPPING_CLASSES = {"notion_fixture": f"{__name__}.NotionFixtureMapping"}
    data_source = node(80, "Mapped data source", source=True)
    data_source["properties"] = {
        "Title": {"id": "title", "type": "title"},
        "Parent": {"id": "prnt", "type": "relation"},
        "New title": {"id": "other", "type": "rich_text"},
        "Value": {"id": "%3Fab", "type": "email"},
        "Unbound": {"id": "private", "type": "email"},
    }
    source = api.add(data_source, searchable=False)
    api.sources[source] = []
    binding = {
        "data_source_id": source,
        "mapping": "notion_fixture",
        "field_map": {"title": "title", "parent": "prnt"},
        "sequence": 10,
    }

    def save(*mappings):
        bridge.config = {"mappings": list(mappings), "sync_page_bound": 1}
        bridge.save(update_fields=["config"])

    save(binding)
    return binding, save


def add_mapped_row(api, binding, number, title, *, parent=None, properties=None, searchable=False):
    source = binding["data_source_id"]
    value = node(number, title, parent={"type": "data_source_id", "data_source_id": source})
    value["properties"]["Custom title"]["id"] = "title"
    value["properties"]["Parent"] = {
        "id": "prnt", "type": "relation", "relation": [{"id": parent}] if parent is not None else [],
    }
    value["properties"].update(properties or {})
    key = api.add(value, "Knowledge content", searchable=searchable)
    api.sources[source].append(key)
    return key


def selected_stream(bridge, binding):
    return bridge.sync_streams.current_for_bridge(bridge, "mapped:0010").get(partition=binding["data_source_id"])


def reconcile_due(stream):
    """Age a completed inventory so a deletion test exercises the next scheduled sweep."""
    stream.last_reconciled_at = timezone.now() - stream.reconcile_interval
    stream.save(update_fields=["last_reconciled_at"])


def test_a_part_of_a_mapped_row_opens_the_row_page(bridge, api, source_binding):
    binding, _save = source_binding
    row_id = add_mapped_row(api, binding, 83, "Row")
    sync_bridge(bridge)
    mapped = selected_stream(bridge, binding)
    row = mapped.links.get(external_key=row_id)
    part = apps.get_model("integrate", "RecordLink").objects.observe(mapped, f"{row_id}:part", parent=row)

    assert part.root_link == row and row.root_link == row
    assert part.source_url == row.source_url == f"https://www.notion.so/{UUID(row_id).hex}"
    assert part.source_label == row.source_label == "Row"


def test_mapping_import_reuses_identity_and_resolves_forward_reference(bridge, api, source_binding):
    binding, save = source_binding
    parent_id = str(UUID(int=82))
    child_id = add_mapped_row(
        api, binding, 81, "Child", parent=parent_id, searchable=True,
        properties={"Unbound": {"id": "private", "type": "email", "email": "private@example.net"}},
    )
    assert add_mapped_row(api, binding, 82, "Parent") == parent_id
    api.refusals[f"pages/{child_id}/markdown"] = httpx2.Response(403)
    assert sync_bridge(bridge) == 3

    mapped = selected_stream(bridge, binding)
    child = mapped.links.get(external_key=child_id)
    parent = mapped.links.get(external_key=parent_id)
    assert child.target.parent_id == parent.target.pk
    assert child.source_payload["values"] == {"title": "Child", "prnt": [parent_id]}
    assert "node" not in child.source_payload and "private@example.net" not in json.dumps(child.source_payload)
    assert child.source_label == "Child"
    assert child.source_url == f"https://www.notion.so/{UUID(child_id).hex}"
    assert api.requests.count(("POST", f"data_sources/{binding['data_source_id']}/query")) == 2
    assert ("GET", f"pages/{parent_id}/markdown") not in api.requests

    knowledge = bridge.sync_streams.current_for_bridge(bridge, "pages").get()
    assert knowledge.mapping_version == NotionBackend.mapping_version
    assert knowledge.links.get(external_key=child_id).status == LinkStatus.FAILED
    target_pk = child.target.pk

    title = api.nodes[child_id]["properties"].pop("Custom title")
    api.nodes[child_id]["properties"]["Renamed column"] = title
    assert sync_bridge(bridge) == 0

    save({**binding, "field_map": {**binding["field_map"], "title": "other"}})
    api.nodes[child_id]["properties"]["New title"] = {
        "id": "other", "type": "rich_text", "rich_text": [{"plain_text": "Replayed"}],
    }
    sync_bridge(bridge)
    replay = selected_stream(bridge, binding)
    assert replay.generation == mapped.generation + 1
    child.refresh_from_db()
    assert child.target.pk == target_pk
    assert child.target.title == "Mapped Replayed"
    assert child.source_label == "Child"


@pytest.mark.parametrize("upgrade", (False, True))
def test_mapped_delta_uses_timestamp_filter_sort_and_keeps_legacy_payload(bridge, api, source_binding, upgrade):
    binding, _save = source_binding
    key = add_mapped_row(api, binding, 81, "Unchanged")
    sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    link = stream.links.get(external_key=key)
    assert "inventory_started_at" not in link.source_payload
    legacy = {**link.source_payload, "inventory_started_at": "2020-01-01T00:00:00Z"}
    link.source_payload = legacy
    link.save(update_fields=["source_payload"])
    if upgrade:
        stream.cursor, stream.reconcile_interval, stream.last_reconciled_at = {}, None, None
        stream.save(update_fields=["cursor", "reconcile_interval", "last_reconciled_at"])
        with CaptureQueriesContext(connection) as queries:
            assert sync_bridge(bridge) == 0
        assert not any(
            'UPDATE "integrate_recordlink"' in row["sql"] and '"source_payload" =' in row["sql"] for row in queries
        )
        stream.refresh_from_db()
        assert stream.reconcile_interval == timedelta(days=1) and stream.generation == 1
    before = link.history.count()
    api.listings.clear()
    with CaptureQueriesContext(connection) as queries:
        assert sync_bridge(bridge) == 0
    payload = next(payload for path, payload in api.listings if path.endswith("/query"))
    assert payload["filter"] == {
        "timestamp": "last_edited_time", "last_edited_time": {"on_or_after": "2026-10-26T12:00:00+00:00"},
    }
    assert payload["sorts"] == [{"timestamp": "last_edited_time", "direction": "ascending"}]
    assert not any(
        'UPDATE "integrate_recordlink"' in row["sql"] and '"source_payload" =' in row["sql"] for row in queries
    )
    link.refresh_from_db()
    assert link.source_payload == legacy and link.history.count() == before
    api.nodes[key]["properties"]["Custom title"]["title"] = [{"plain_text": "Changed"}]
    assert sync_bridge(bridge) == 1
    link.refresh_from_db()
    assert "inventory_started_at" not in link.source_payload
    assert link.source_payload["values"]["title"] == "Changed"


def test_delta_overlap_reads_edits_earlier_in_the_boundary_minute_across_pages(bridge, api, source_binding):
    binding, _save = source_binding
    early = add_mapped_row(api, binding, 81, "Early")
    boundary = add_mapped_row(api, binding, 82, "Boundary")
    older = add_mapped_row(api, binding, 83, "Old")
    api.nodes[early]["last_edited_time"] = "2026-10-26T11:59:00Z"
    api.nodes[older]["last_edited_time"] = "2026-10-26T11:58:00Z"
    api.nodes[boundary]["last_edited_time"] = "2026-10-26T12:00:40Z"
    sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    old_seen = stream.links.get(external_key=older).last_seen_at
    api.nodes[early]["last_edited_time"] = "2026-10-26T12:00:05Z"
    api.nodes[early]["properties"]["Custom title"]["title"] = [{"plain_text": "Edited"}]
    # A second edit with exactly the same timestamp is included too.
    api.nodes[boundary]["properties"]["Custom title"]["title"] = [{"plain_text": "Also edited"}]
    api.listings.clear()
    assert sync_bridge(bridge) == 2
    queries = [payload for path, payload in api.listings if path.endswith("/query")]
    assert len(queries) == 2 and queries[1]["start_cursor"] == "1"
    assert all(payload["filter"]["last_edited_time"] == {"on_or_after": "2026-10-26T12:00:00+00:00"}
               for payload in queries)
    assert stream.links.get(external_key=early).target.title == "Mapped Edited"
    assert stream.links.get(external_key=boundary).target.title == "Mapped Also edited"
    assert stream.links.get(external_key=older).last_seen_at == old_seen


def test_reconcile_interval_defers_absence_and_never_marks_present_rows_missing(
    bridge, api, source_binding, monkeypatch,
):
    binding, _save = source_binding
    gone = add_mapped_row(api, binding, 81, "Removed")
    present = add_mapped_row(api, binding, 82, "Present")
    api.nodes[present]["last_edited_time"] = "2026-10-26T11:59:00Z"
    sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    assert stream.reconcile_interval == timedelta(days=1)
    assert stream.last_reconciled_at is not None
    due = stream.last_reconciled_at + stream.reconcile_interval
    api.sources[binding["data_source_id"]] = [present]
    monkeypatch.setattr(timezone, "now", lambda: due - timedelta(seconds=1))
    api.listings.clear()
    sync_bridge(bridge)
    assert stream.links.get(external_key=gone).absence_count == 0
    assert all("filter" in payload for path, payload in api.listings if path.endswith("/query"))

    monkeypatch.setattr(timezone, "now", lambda: due)
    api.listings.clear()
    sync_bridge(bridge)
    assert all("filter" not in payload for path, payload in api.listings if path.endswith("/query"))
    assert stream.links.get(external_key=gone).status == LinkStatus.UNAVAILABLE
    assert stream.links.get(external_key=present).absence_count == 0
    sync_bridge(bridge)
    assert stream.links.get(external_key=gone).absence_count == 1
    monkeypatch.setattr(timezone, "now", lambda: due + timedelta(days=1))
    sync_bridge(bridge)
    assert stream.links.get(external_key=gone).status == LinkStatus.TOMBSTONE
    assert stream.links.get(external_key=present).status == LinkStatus.CURRENT
    assert stream.links.get(external_key=present).absence_count == 0


def test_pages_delta_stops_search_at_boundary_and_filters_known_data_sources(bridge, api):
    source = api.add(node(70, "Database", source=True))
    api.sources[source] = []
    for number in range(1, 16):
        key = api.add(node(number, f"Old {number}"), "Body")
        api.nodes[key]["last_edited_time"] = "2026-10-26T10:00:00Z"
    latest = api.add(node(90, "Latest"), "Latest body")
    api.nodes[latest]["last_edited_time"] = "2026-10-26T12:01:40Z"
    sync_bridge(bridge)
    stream = bridge.sync_streams.get()
    missed = api.add(node(99, "Shared old page"), "Discovered at reconciliation")
    api.nodes[missed]["last_edited_time"] = "2026-10-26T09:00:00Z"
    api.listings.clear()
    assert sync_bridge(bridge) == 0
    searches = [payload for path, payload in api.listings if path == "search"]
    assert len(searches) == 1 and searches[0]["sort"]["direction"] == "descending"
    query = next(payload for path, payload in api.listings if path.endswith("/query"))
    assert query["filter"]["last_edited_time"] == {"on_or_after": "2026-10-26T12:01:00+00:00"}
    assert not stream.links.filter(external_key=missed).exists()
    reconcile_due(stream)
    api.listings.clear()
    sync_bridge(bridge)
    assert stream.links.filter(external_key=missed).exists()
    assert all("filter" not in payload for path, payload in api.listings if path.endswith("/query"))


def test_inventory_becoming_due_during_a_delta_waits_for_the_next_pass(bridge, api, source_binding, monkeypatch):
    binding, _save = source_binding
    add_mapped_row(api, binding, 81, "Present")
    sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    reconciled = stream.last_reconciled_at
    due = reconciled + stream.reconcile_interval
    monkeypatch.setattr(timezone, "now", lambda: due - timedelta(seconds=1))
    api.listings.clear()
    result = advance_stream(stream, bridge.capability_impl, page_bound=1)
    assert not result.exhausted and result.stream.cursor["inventory"] is False
    monkeypatch.setattr(timezone, "now", lambda: due + timedelta(seconds=1))
    sync_bridge(bridge)
    stream.refresh_from_db()
    assert stream.last_reconciled_at == reconciled and stream.reconcile_state == {}
    queries = [payload for path, payload in api.listings if path.endswith("/query")]
    assert queries and all("filter" in payload for payload in queries)
    api.listings.clear()
    sync_bridge(bridge)
    stream.refresh_from_db()
    assert stream.last_reconciled_at == due + timedelta(seconds=1)
    queries = [payload for path, payload in api.listings if path.endswith("/query")]
    assert queries and all("filter" not in payload for payload in queries)


def test_zero_reconcile_interval_runs_one_inventory_per_pass(bridge, api, source_binding):
    binding, _save = source_binding
    gone = add_mapped_row(api, binding, 81, "Removed")
    present = add_mapped_row(api, binding, 82, "Present")
    sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    stream.reconcile_interval = timedelta(0)
    stream.save(update_fields=["reconcile_interval"])
    api.sources[binding["data_source_id"]] = [present]
    for count in (1, 2):
        api.listings.clear()
        sync_bridge(bridge)
        assert stream.links.get(external_key=gone).absence_count == count
        assert stream.links.get(external_key=present).absence_count == 0
        queries = [payload for path, payload in api.listings if path.endswith("/query")]
        assert len(queries) == 1 and "filter" not in queries[0]


def test_mapping_null_missing_and_paginated_values(bridge, api, source_binding):
    binding, save = source_binding
    binding = {**binding, "field_map": {**binding["field_map"], "value": "%3Fab"}}
    save(binding)
    property_id = binding["field_map"]["value"]
    null = add_mapped_row(api, binding, 81, "Null", properties={
        "Value": {"id": property_id, "type": "email", "email": None},
    })
    missing = add_mapped_row(api, binding, 82, "Missing")
    long = add_mapped_row(api, binding, 83, "Long", properties={
        "Value": {"id": property_id, "type": "relation", "has_more": True, "relation": []},
    })
    path = f"pages/{long}/properties/{property_id}"
    for after, following, number in ((None, "next", 451), ("next", None, 452)):
        suffix = f"&start_cursor={after}" if after else ""
        api.refusals[f"{path}?page_size=100{suffix}"] = httpx2.Response(200, json={
            "has_more": following is not None, "next_cursor": following,
            "property_item": {"id": property_id, "type": "relation"},
            "results": [{"id": property_id, "type": "relation", "relation": {"id": str(UUID(int=number))}}],
        })
    sync_bridge(bridge)
    links = selected_stream(bridge, binding).links
    assert links.get(external_key=null).mapped_payload["value"] is None
    assert links.get(external_key=missing).status == LinkStatus.FAILED
    assert links.get(external_key=long).mapped_payload["value"] == [str(UUID(int=451)), str(UUID(int=452))]


def test_mapping_disable_remove_and_reenable_retains_links(bridge, api, source_binding):
    binding, save = source_binding
    key = add_mapped_row(api, binding, 81, "Mapped row")
    sync_bridge(bridge)
    active = selected_stream(bridge, binding)
    link = active.links.get()
    target_pk = link.target.pk
    path = f"data_sources/{binding['data_source_id']}/query"

    save({**binding, "enabled": False})
    api.requests.clear()
    assert sync_bridge(bridge) == 1
    stopped = selected_stream(bridge, binding)
    assert stopped.snapshot and stopped.reconcile_interval is None and stopped.state == StreamState.CLOSED
    assert stopped.generation == active.generation + 1
    assert read_stream_keys(NotionBackend(bridge), stopped, [key])[0].tombstone
    assert all(path not in request[1] and key not in request[1] for request in api.requests)
    link.refresh_from_db()
    assert link.status == LinkStatus.TOMBSTONE and link.target.pk == target_pk

    save()
    assert sync_bridge(bridge) == 0
    assert selected_stream(bridge, binding).generation == stopped.generation

    save(binding)
    assert sync_bridge(bridge) == 1
    link.refresh_from_db()
    assert link.status == LinkStatus.CURRENT and link.target.pk == target_pk
    assert selected_stream(bridge, binding).generation == stopped.generation + 1

    save()
    assert sync_bridge(bridge) == 1
    link.refresh_from_db()
    assert link.status == LinkStatus.TOMBSTONE and link.target.pk == target_pk


def test_denied_or_partial_mapped_inventory_cannot_withdraw(bridge, api, source_binding):
    binding, _save = source_binding
    key = add_mapped_row(api, binding, 81, "Retained")
    neighbor = add_mapped_row(api, binding, 82, "Still listed")
    sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    link = stream.links.get(external_key=key)
    endpoint = f"data_sources/{binding['data_source_id']}/query"
    for refused in (
        httpx2.Response(403),
        httpx2.Response(404),
        httpx2.Response(200, json={
            "results": [api.nodes[neighbor]], "has_more": False, "next_cursor": None,
            "request_status": {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"},
        }),
    ):
        api.refusals[endpoint] = refused
        with pytest.raises(IntegrationError):
            sync_bridge(bridge)
    link.refresh_from_db()
    assert link.status == LinkStatus.CURRENT and link.absence_count == 0

    exact_path = f"pages/{key}"
    for status in (403, 404):
        api.refusals[exact_path] = httpx2.Response(status)
        observation, = read_stream_keys(NotionBackend(bridge), stream, [key])
        assert observation.failure is not None and not observation.tombstone
    del api.refusals[exact_path]
    api.nodes[key]["parent"] = {"type": "data_source_id", "data_source_id": str(UUID(int=100))}
    observation, = read_stream_keys(NotionBackend(bridge), stream, [key])
    assert observation.tombstone and observation.failure is None

    del api.refusals[endpoint]
    api.sources[binding["data_source_id"]] = [neighbor]
    reconcile_due(stream)
    sync_bridge(bridge)
    link.refresh_from_db()
    assert link.status == LinkStatus.UNAVAILABLE
    reconcile_due(stream)
    sync_bridge(bridge)
    link.refresh_from_db()
    assert link.status == LinkStatus.TOMBSTONE and link.target is not None
    assert link.source_label == "Retained"


def test_notion_configuration_validates_mapping_and_uses_native_form_spec(bridge, source_binding):
    binding, save = source_binding
    with pytest.raises(ValidationError, match="at most one mapping"):
        save(binding, binding)
    with pytest.raises(ValidationError, match="Unknown field mapping"):
        save({**binding, "mapping": "unknown"})
    with pytest.raises(ValidationError, match="Required mapping fields"):
        save({**binding, "field_map": {}})
    with pytest.raises(ValidationError, match="UUID"):
        save({**binding, "data_source_id": "not a uuid"})
    item = NotionBackend.config_form_spec()["properties"]["mappings"]["items"]
    assert item["properties"]["data_source_id"]["type"] == "string"
    assert item["properties"]["field_map"]["widget"] == "json"
    assert item["properties"]["translator_config"]["widget"] == "json"


def test_empty_mapping_inventory_requires_exact_identity_confirmation(bridge, api, source_binding):
    binding, _save = source_binding
    moved = add_mapped_row(api, binding, 81, "Moved")
    inaccessible = add_mapped_row(api, binding, 82, "Access removed")
    contradictory = add_mapped_row(api, binding, 83, "Still reports source membership")
    sync_bridge(bridge)
    api.sources[binding["data_source_id"]] = []
    api.nodes[moved]["parent"] = {"type": "page_id", "page_id": str(UUID(int=200))}
    api.refusals[f"pages/{inaccessible}"] = httpx2.Response(404)
    reconcile_due(selected_stream(bridge, binding))
    assert sync_bridge(bridge) == 1
    links = selected_stream(bridge, binding).links
    assert links.get(external_key=moved).status == LinkStatus.TOMBSTONE
    assert links.get(external_key=inaccessible).status == LinkStatus.FAILED
    conflict = links.get(external_key=contradictory).failures(open_only=True)[0]
    assert conflict.code == "notion_inconsistent_inventory"


def test_mapping_schema_preflight_refuses_unknown_property_before_listing(bridge, api, source_binding):
    binding, save = source_binding
    add_mapped_row(api, binding, 81, "Row")
    save({**binding, "field_map": {**binding["field_map"], "parent": "invalid"}})
    with pytest.raises(IntegrationError, match="missing mapped properties for parent"):
        sync_bridge(bridge)
    assert not selected_stream(bridge, binding).links.exists()
    assert ("POST", f"data_sources/{binding['data_source_id']}/query") not in api.requests


def test_mapping_save_refuses_changed_identity_without_breaking_next_sync(bridge, api, source_binding):
    binding, save = source_binding
    add_mapped_row(api, binding, 81, "First")
    sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    with pytest.raises(ValidationError, match="cannot change its order or target"):
        save({**binding, "sequence": 20})
    bridge.refresh_from_db()
    assert bridge.config["mappings"][0]["sequence"] == 10
    add_mapped_row(api, binding, 82, "Second")
    assert sync_bridge(bridge) == 1
    assert selected_stream(bridge, binding).pk == stream.pk


def test_disabled_mapping_preserves_link_hold_and_resumes_withdrawal(bridge, api, source_binding):
    binding, save = source_binding
    key = add_mapped_row(api, binding, 81, "Held")
    sync_bridge(bridge)
    link = selected_stream(bridge, binding).links.get(external_key=key)
    link.pin()
    save({**binding, "enabled": False})
    with pytest.raises(IntegrationError, match="Unpin or resolve held links"):
        sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    assert stream.state == StreamState.OPEN and stream.cursor == {}
    link.refresh_from_db()
    assert link.pinned and link.status == LinkStatus.CURRENT
    link.unpin()
    assert sync_bridge(bridge) == 1
    link.refresh_from_db()
    assert link.status == LinkStatus.TOMBSTONE and link.target is not None


def test_failed_mapped_identity_withdraws_only_when_exact_read_confirms_move(bridge, api, source_binding):
    binding, _save = source_binding
    moved = add_mapped_row(api, binding, 81, "Moved")
    denied = add_mapped_row(api, binding, 82, "Denied")
    neighbor = add_mapped_row(api, binding, 83, "Neighbor")
    sync_bridge(bridge)
    for key in (moved, denied):
        del api.nodes[key]["properties"]["Parent"]
    sync_bridge(bridge)
    stream = selected_stream(bridge, binding)
    assert stream.links.filter(status=LinkStatus.FAILED).count() == 2
    api.sources[binding["data_source_id"]] = [neighbor]
    api.nodes[moved]["parent"] = {"type": "page_id", "page_id": str(UUID(int=200))}
    api.refusals[f"pages/{denied}"] = httpx2.Response(404)
    reconcile_due(stream)
    sync_bridge(bridge)
    assert stream.links.get(external_key=moved).status == LinkStatus.TOMBSTONE
    denied_link = stream.links.get(external_key=denied)
    assert denied_link.status == LinkStatus.FAILED and denied_link.target is not None
    assert {"notion_page_unavailable"} & {failure.code for failure in denied_link.failures(open_only=True)}


def test_body_mapping_reuses_unchanged_export_without_retaining_a_second_copy(bridge, api, source_binding):
    binding, save = source_binding
    binding = {**binding, "field_map": {**binding["field_map"], "value": "$body"}}
    save(binding)
    key = add_mapped_row(api, binding, 81, "Body")
    assert sync_bridge(bridge) == 1
    link = selected_stream(bridge, binding).links.get(external_key=key)
    assert link.source_payload["values"]["$body"] == "Knowledge content"
    assert "content" not in link.source_payload
    assert sync_bridge(bridge) == 0
    assert api.requests.count(("GET", f"pages/{key}/markdown")) == 1


def test_mapped_page_prepares_applications_and_withdrawals_through_mapper(bridge, api, source_binding):
    binding, save = source_binding
    first = add_mapped_row(api, binding, 81, "First")
    second = add_mapped_row(api, binding, 82, "Second")
    skip = add_mapped_row(api, binding, 83, "Missing")
    del api.nodes[skip]["properties"]["Parent"]
    bridge.config["sync_page_bound"] = 10
    bridge.save(update_fields=["config"])
    sync_bridge(bridge)
    assert NotionFixtureMapping.prepared[0] == [(None, "First"), (None, "Second")]

    api.sources[binding["data_source_id"]] = [second, skip]
    NotionFixtureMapping.prepared.clear()
    reconcile_due(selected_stream(bridge, binding))
    sync_bridge(bridge)
    assert [(first, None)] in NotionFixtureMapping.prepared

    save({**binding, "enabled": False})
    NotionFixtureMapping.prepared.clear()
    sync_bridge(bridge)
    assert [(second, None)] in NotionFixtureMapping.prepared


def test_mapping_edit_cannot_race_the_first_stream_declaration(bridge, api, source_binding):
    binding, save = source_binding
    add_mapped_row(api, binding, 81, "First")
    backend = NotionBackend(bridge)
    with bridge.sync_lock() as acquired:
        assert acquired
        definition = next(item for item in backend.streams() if item.partition == binding["data_source_id"])
        assert not bridge.sync_streams.current_for_bridge(bridge).exists()
        with pytest.raises(ValidationError, match="Retry the mapping change after synchronization finishes"):
            save({**binding, "sequence": 20})
        bridge.refresh_from_db()
        assert bridge.config["mappings"][0]["sequence"] == 10
        bridge.config["sync_page_bound"] = 2
        bridge.save(update_fields=["config"])
        stream = open_stream(bridge, definition.key, definition.partition, backend, definition=definition)
        assert stream.key == "mapped:0010"

    assert sync_bridge(bridge) == 1
    assert selected_stream(bridge, binding).pk == stream.pk


def test_first_stream_declaration_reads_committed_config_for_an_earlier_loaded_bridge(bridge, source_binding):
    binding, save = source_binding
    earlier = NotionConnection.objects.get(pk=bridge.pk)
    save({**binding, "sequence": 20})
    with earlier.sync_lock() as acquired:
        assert acquired
        backend = NotionBackend(earlier)
        definition = next(item for item in backend.streams() if item.partition == binding["data_source_id"])
    assert definition.key == "mapped:0020"


def omitted(block):
    return f'<unknown url="https://www.notion.so/{UUID(int=1).hex}#{UUID(block).hex}" alt="Omitted section"/>'


def truncated_markdown(api, key, markdown, *omitted_ids):
    api.refusals[f"pages/{key}/markdown"] = httpx2.Response(
        200, json={
            "object": "page_markdown", "id": key, "markdown": markdown,
            "truncated": True, "unknown_block_ids": omitted_ids,
        },
    )


def test_recovered_subtree_replays_complete_body_using_original_and_fetched_evidence(bridge, api):
    root = api.add(node(1, "Root"))
    child = api.add(node(2, "Child"), searchable=False)
    leaf = api.add(node(3, "Leaf"), "Leaf content", searchable=False)
    original = f"Before\n\n{omitted(child)}\n\nAfter"
    truncated_markdown(api, root, original, child)
    truncated_markdown(api, child, f"Child content\n\n{omitted(leaf)}", leaf)
    assert sync_bridge(bridge) == 1
    page = targets(bridge)[root]
    assert page.markdown.body == "Before\n\nChild content\n\nLeaf content\n\nAfter"
    link = bridge.sync_streams.get().links.get(external_key=root)
    assert not link.failures(open_only=True)
    assert link.source_payload["content"]["markdown"] == original
    assert link.source_payload["unresolved_blocks"] == []
    assert sync_bridge(bridge) == 0
    for key in (root, child, leaf):
        assert api.requests.count(("GET", f"pages/{key}/markdown")) == 1


def test_partial_first_import_binds_one_page_and_keeps_native_retry(bridge, api):
    root = api.add(node(1, "Root"))
    child = str(UUID(int=2))
    truncated_markdown(api, root, f"Visible content\n\n{omitted(child)}", child)
    assert sync_bridge(bridge) == 1
    page = targets(bridge)[root]
    assert "Incomplete Notion import" in page.markdown.body
    assert "Visible content" in page.markdown.body
    assert f"#{UUID(child).hex}" in page.markdown.body
    link = bridge.sync_streams.get().links.get(external_key=root)
    assert link.target.pk == page.pk
    failure, = link.failures(open_only=True)
    assert failure.code == "notion_incomplete_markdown"
    assert failure.details["unknown_blocks"] == [child]
    assert failure.details["unavailable_blocks"] == {child: 404}
    assert sync_bridge(bridge) == 0
    assert targets(bridge)[root].markdown.body == page.markdown.body

    api.add(node(2, "Child"), "Recovered section", searchable=False)
    assert sync_bridge(bridge) == 1
    completed = targets(bridge)[root]
    assert completed.pk == page.pk
    assert completed.markdown.body == "Visible content\n\nRecovered section"
    link.refresh_from_db()
    assert not link.failures(open_only=True)


def test_completion_of_partial_page_respects_local_body_edits(bridge, api):
    root = api.add(node(1, "Root"))
    child = str(UUID(int=2))
    truncated_markdown(api, root, omitted(child), child)
    sync_bridge(bridge)
    page = targets(bridge)[root]
    with actor_context(bridge.owner):
        MarkdownPage.objects.write_body(page, "Local edit")
    api.add(node(2, "Child"), "Recovered section", searchable=False)
    sync_bridge(bridge)
    assert targets(bridge)[root].markdown.body == "Local edit"
    link = bridge.sync_streams.get().links.get(external_key=root)
    assert any(failure.kind == SyncFailureKind.CONFLICT for failure in link.failures(open_only=True))


def test_subtree_cycle_and_duplicate_markers_stay_incomplete(bridge, api):
    root = api.add(node(1, "Root"))
    child = api.add(node(2, "Child"), searchable=False)
    duplicate = api.add(node(3, "Duplicate"), "Do not place twice", searchable=False)
    truncated_markdown(api, root, f"{omitted(child)}\n\n{omitted(duplicate)}\n\n{omitted(duplicate)}", child, duplicate)
    truncated_markdown(api, child, f"Child content\n\n{omitted(root)}", root)
    sync_bridge(bridge)
    assert "Child content" in targets(bridge)[root].markdown.body
    assert "Do not place twice" not in targets(bridge)[root].markdown.body
    link = bridge.sync_streams.get().links.get(external_key=root)
    assert {root, duplicate} == set(link.failures(open_only=True)[0].details["unknown_blocks"])
    assert api.requests.count(("GET", f"pages/{root}/markdown")) == 1
    assert api.requests.count(("GET", f"pages/{duplicate}/markdown")) == 1


def test_mapping_body_recovery_does_not_import_partial_mapped_body(bridge, api, source_binding):
    binding, save = source_binding
    save({**binding, "field_map": {**binding["field_map"], "value": "$body"}})
    root = add_mapped_row(api, binding, 81, "Body")
    child = str(UUID(int=2))
    truncated_markdown(api, root, f"Visible content\n\n{omitted(child)}", child)
    sync_bridge(bridge)
    link = selected_stream(bridge, binding).links.get(external_key=root)
    assert link.target is None
    assert link.failures(open_only=True)[0].code == "notion_incomplete_markdown"


def test_subtree_requests_are_bounded_and_excess_ids_remain_visible(bridge, api):
    root = api.add(node(1, "Root"))
    children = [api.add(node(i, f"Child {i}"), f"Body {i}", searchable=False) for i in range(2, 35)]
    truncated_markdown(api, root, "\n\n".join(map(omitted, children)), *children)
    sync_bridge(bridge)
    link = bridge.sync_streams.get().links.get(external_key=root)
    assert link.failures(open_only=True)[0].details["unknown_blocks"] == children[-1:]
    body = targets(bridge)[root].markdown.body
    assert "Incomplete Notion import" in body
    assert "Body 33" in body
    assert "Body 34" not in body
    assert sum(path.endswith("/markdown") for _, path in api.requests) == 33


def test_transient_subtree_refusal_does_not_create_a_partial_page(bridge, api):
    root = api.add(node(1, "Root"))
    child = str(UUID(int=2))
    truncated_markdown(api, root, omitted(child), child)
    api.refusals[f"pages/{child}/markdown"] = httpx2.Response(429, headers={"Retry-After":"12"})
    backend = NotionBackend(bridge)
    stream = open_stream(bridge, "pages", "", backend)
    with pytest.raises(NotionResponseError) as error:
        advance_stream(stream, backend)
    assert error.value.retry_after == timedelta(seconds=12)
    stream.refresh_from_db()
    assert not stream.cursor
    assert not stream.links.exists()


class NotionPartyBindingFixture(FieldMapping):
    key = "notion_party_binding_fixture"
    target_model = "parties.Party"
    required_fields = frozenset({"title"})
    fields = {"title": Field(attribute="title", column_name="title")}

    def apply_record(self, values, *, link, owner, config):
        if link.target is not None:
            return link.target
        return apps.get_model("parties", "Person").objects.create(
            display_name=values["title"], owner=owner, created_by=owner,
        )


@pytest.fixture
def knowledge_binding(bridge, source_binding, settings):
    binding, save = source_binding
    settings.ANGEE_FIELD_MAPPING_CLASSES = {
        **settings.ANGEE_FIELD_MAPPING_CLASSES,
        NotionPartyBindingFixture.key: f"{__name__}.NotionPartyBindingFixture",
    }
    binding = {
        **binding, "mapping": NotionPartyBindingFixture.key, "field_map": {"title": "title"}, "bind_knowledge": True,
    }
    save(binding)
    return binding, save


def knowledge_page_link(bridge, key):
    return bridge.sync_streams.current_for_bridge(bridge, "pages").get().links.get(external_key=key)


@pytest.mark.parametrize("page_first", (True, False))
def test_opted_in_knowledge_binding_works_in_both_arrival_orders(bridge, api, knowledge_binding, page_first):
    binding, _save = knowledge_binding
    key = add_mapped_row(api, binding, 81, "Contact with notes", searchable=page_first)
    if page_first:
        api.sources[binding["data_source_id"]] = []
    sync_bridge(bridge)
    record_bindings = apps.get_model("knowledge", "RecordBinding").objects
    assert record_bindings.count() == 0
    if page_first:
        api.sources[binding["data_source_id"]].append(key)
        reconcile_due(selected_stream(bridge, binding))
    else:
        api.search.append(key)
        reconcile_due(bridge.sync_streams.current_for_bridge(bridge, "pages").get())
    sync_bridge(bridge)
    page = knowledge_page_link(bridge, key).target
    party = selected_stream(bridge, binding).links.get(external_key=key).target
    edge = record_bindings.for_knowledge(page).for_record(party, role="related").get()
    manual = record_bindings.upsert(page=page, target=party, role="reference")
    assert sync_bridge(bridge) == 0
    assert record_bindings.for_knowledge(page).for_record(party).count() == 2
    assert record_bindings.get(pk=edge.pk) and record_bindings.get(pk=manual.pk)


def test_opted_in_binding_waits_for_nonempty_body_or_live_child(bridge, api, knowledge_binding):
    binding, _save = knowledge_binding
    key = add_mapped_row(api, binding, 81, "Contact with children", searchable=True)
    api.bodies[key] = ""
    sync_bridge(bridge)
    record_bindings = apps.get_model("knowledge", "RecordBinding").objects
    assert record_bindings.count() == 0
    api.add(node(82, "Child", parent={"type": "page_id", "page_id": key}), "Child note")
    sync_bridge(bridge)
    page = knowledge_page_link(bridge, key).target
    party = selected_stream(bridge, binding).links.get(external_key=key).target
    assert record_bindings.for_knowledge(page).for_record(party, role="related").count() == 1


def test_disabling_knowledge_binding_preserves_the_native_edge(bridge, api, knowledge_binding):
    binding, save = knowledge_binding
    key = add_mapped_row(api, binding, 81, "Contact", searchable=True)
    sync_bridge(bridge)
    page = knowledge_page_link(bridge, key).target
    party = selected_stream(bridge, binding).links.get(external_key=key).target
    record_bindings = apps.get_model("knowledge", "RecordBinding").objects
    original = record_bindings.for_knowledge(page).for_record(party, role="related").get()
    save({**binding, "bind_knowledge": False})
    sync_bridge(bridge)
    assert record_bindings.for_knowledge(page).for_record(party, role="related").get().pk == original.pk


def test_binding_callback_cannot_use_the_worker_bypass_and_retains_imported_page(bridge, api, knowledge_binding):
    binding, _save = knowledge_binding
    key = add_mapped_row(api, binding, 81, "Contact without write access")
    sync_bridge(bridge)
    party = selected_stream(bridge, binding).links.get(external_key=key).target
    outsider = create_user("notion-party-owner")
    party.with_actor(bridge.owner).transfer_ownership(outsider)
    api.search.append(key)
    reconcile_due(bridge.sync_streams.current_for_bridge(bridge, "pages").get())
    with pytest.raises(IntegrationError, match="Notion data was imported, but a Knowledge binding was refused"):
        sync_bridge(bridge)
    page = knowledge_page_link(bridge, key).target
    assert page.markdown.body == "Knowledge content"
    record_bindings = apps.get_model("knowledge", "RecordBinding").objects
    assert not record_bindings.for_knowledge(page).for_record(party).exists()
    party.with_actor(outsider).transfer_ownership(bridge.owner)
    sync_bridge(bridge)
    assert record_bindings.for_knowledge(page).for_record(party, role="related").count() == 1


def test_knowledge_binding_skips_a_trashed_mapped_target(bridge, api, knowledge_binding):
    binding, _save = knowledge_binding
    key = add_mapped_row(api, binding, 81, "Trashed contact")
    sync_bridge(bridge)
    target = selected_stream(bridge, binding).links.get(external_key=key).target
    with actor_context(bridge.owner):
        target.trash()
    api.search.append(key)
    reconcile_due(bridge.sync_streams.current_for_bridge(bridge, "pages").get())
    sync_bridge(bridge)
    assert knowledge_page_link(bridge, key).target is not None
    assert not apps.get_model("knowledge", "RecordBinding").objects.for_record(target).exists()


def test_knowledge_binding_does_not_reuse_a_stale_source_partition(bridge, api, knowledge_binding):
    binding, _save = knowledge_binding
    key = add_mapped_row(api, binding, 81, "Moved contact")
    sync_bridge(bridge)
    mapped = selected_stream(bridge, binding).links.get(external_key=key)
    assert mapped.status == LinkStatus.CURRENT
    api.nodes[key]["parent"] = {"type": "page_id", "page_id": str(UUID(int=99))}
    api.search.append(key)
    backend = NotionBackend(bridge)
    stream = open_stream(bridge, "pages", "", backend)
    reconcile_due(stream)
    assert advance_stream(stream, backend).count == 1
    assert knowledge_page_link(bridge, key).status == LinkStatus.CURRENT
    assert not apps.get_model("knowledge", "RecordBinding").objects.for_record(mapped.target).exists()


def test_knowledge_binding_skips_a_partial_source_page(bridge, api, knowledge_binding):
    binding, _save = knowledge_binding
    key = add_mapped_row(api, binding, 81, "Partial contact page", searchable=True)
    child = str(UUID(int=99))
    truncated_markdown(api, key, f"Visible content\n\n{omitted(child)}", child)
    sync_bridge(bridge)
    link = knowledge_page_link(bridge, key)
    assert link.status == LinkStatus.FAILED
    assert link.target is not None
    mapped = selected_stream(bridge, binding).links.get(external_key=key)
    assert not apps.get_model("knowledge", "RecordBinding").objects.for_record(mapped.target).exists()


_NOTION_VIEW = """
  notion {
    kind data_source_id connection_id source_url stale properties_truncated
    properties { id name kind status values { text url } }
  }
"""


def test_notion_representation_preserves_native_page_and_child_access(bridge, api):
    database = node(501, "Source schema", source=True)
    database["properties"] = {
        "Title": {"id": "title", "type": "title", "title": {}},
        "Status": {"id": "status", "type": "status", "status": {}},
    }
    database_key = api.add(database)
    children = []
    for number in range(510, 515):
        child = node(number, f"Imported {number}", parent={"type": "data_source_id", "data_source_id": database_key})
        child["properties"]["Custom title"]["id"] = "title"
        child["properties"]["Status"] = {"id": "status", "type": "status", "status": {"name": "Ready"}}
        children.append(api.add(child, searchable=False))
    api.sources[database_key] = children
    sync_bridge(bridge)
    database_page = targets(bridge)[database_key]
    viewer = create_user("notion-page-viewer")
    grant_test_relation(bridge.vault, "viewer", viewer)
    source_reader = create_user("notion-source-reader")
    grant_test_relation(bridge.integration_ptr, "viewer", source_reader)
    native_child = Page.objects.create_in(
        bridge.vault, title="Native child", parent=database_page, kind=Page.PageKind.FOLDER,
    )
    schema = addon_schema(schemas, "console", knowledge_schemas)
    detail = "query ($id: String!) { pages_by_pk(id: $id) { id " + _NOTION_VIEW + " } }"
    collection = """
      query ($id: String!, $limit: Int!, $offset: Int!) {
        pages(where: {parent: {_eq: $id}}, limit: $limit, offset: $offset, order_by: [{title: asc}]) {
          id title """ + _NOTION_VIEW + """ }
      }
    """

    def read(query, variables, user=bridge.owner):
        return result_data(Context().run(execute_schema, schema, query, variables, user=user))

    source = read(detail, {"id": database_page.public_id})["pages_by_pk"]
    assert source["id"] == database_page.public_id
    assert source["notion"]["kind"] == "DATABASE"
    assert source["notion"]["data_source_id"] == database_key
    assert source["notion"]["connection_id"] == bridge.public_id
    assert {entry["status"] for entry in source["notion"]["properties"]} == {"SCHEMA"}
    assert read(detail, {"id": database_page.public_id}, viewer)["pages_by_pk"]["notion"] is None
    assert read(detail, {"id": database_page.public_id}, source_reader)["pages_by_pk"] is None
    grant_test_relation(bridge.vault, "viewer", source_reader)
    assert read(detail, {"id": database_page.public_id}, source_reader)["pages_by_pk"]["notion"] == source["notion"]

    variables = {"id": database_page.public_id, "limit": 2, "offset": 0}
    api.requests.clear()
    with CaptureQueriesContext(connection) as single_queries:
        first = read(collection, {**variables, "limit": 1})["pages"]
    with CaptureQueriesContext(connection) as multiple_queries:
        multiple = read(collection, variables)["pages"]
    assert len(single_queries) == len(multiple_queries)
    with CaptureQueriesContext(connection) as plain_queries:
        plain = read(collection.replace(_NOTION_VIEW, ""), variables)["pages"]
    assert plain == [{key: value for key, value in row.items() if key != "notion"} for row in multiple]
    assert all("integrate_recordlink" not in query["sql"].lower() for query in plain_queries)
    assert first == multiple[:1]
    child = first[0]["notion"]
    assert child["kind"] == "ROW" and child["data_source_id"] == database_key
    assert {item["id"]: item["values"][0]["text"] for item in child["properties"]}["status"] == "Ready"
    last = read(collection, {**variables, "offset": 5})["pages"]
    assert last == [{"id": native_child.public_id, "title": "Native child", "notion": None}]
    assert api.requests == []


def test_notion_representation_uses_applied_identity_after_failed_observation(bridge, api):
    database_key = api.add(node(550, "Source", source=True))
    child = node(551, "Imported", parent={"type": "data_source_id", "data_source_id": database_key})
    child["properties"]["Count"] = {"id": "counter", "type": "number", "number": 0}
    key = api.add(child, searchable=False)
    api.sources[database_key] = [key]
    sync_bridge(bridge)
    pages = targets(bridge)
    page, database_page = pages[key], pages[database_key]
    link = bridge.sync_streams.get().links.get(external_key=key)
    schema = addon_schema(schemas, "console", knowledge_schemas)
    query = "query ($id: String!) { pages_by_pk(id: $id) { " + _NOTION_VIEW + " } }"

    def view():
        answer = Context().run(execute_schema, schema, query, {"id": page.public_id}, user=bridge.owner)
        return result_data(answer)["pages_by_pk"]["notion"]

    assert view()["stale"] is False
    type(link.stream).objects.bump_generation(link.stream)
    link.refresh_from_db()
    assert view()["stale"] is True
    link.source_payload["node"]["properties"]["Count"]["number"] = 84
    link.source_hash = "different-unapplied-hash"
    link.status = LinkStatus.FAILED
    link.save(update_fields=["source_payload", "source_hash", "status"])
    projection = view()
    assert projection["stale"] is True
    assert projection["properties"] == [
        {"id": "counter", "name": "Count", "kind": "number", "status": "VALUE", "values": [{"text": "0", "url": None}]},
    ]
    link.target_object_id = str(database_page.pk)
    link.save(update_fields=["target_object_id"])
    assert view() is None
    database_answer = Context().run(execute_schema, schema, query, {"id": database_page.public_id}, user=bridge.owner)
    assert result_data(database_answer)["pages_by_pk"]["notion"]["kind"] == "DATABASE"
