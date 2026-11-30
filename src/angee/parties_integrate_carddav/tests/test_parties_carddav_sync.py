"""CardDAV replica contracts through the real adapter, driver and parties writers.

An in-memory DAV transport implements discovery, resource versions and opaque
collection tokens. Tests exercise the real HTTP client, observable conflicts and
persistence, without replacing the ingest owner or the three-way classifier.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import xml.etree.ElementTree as ElementTree
from collections.abc import Collection, Iterator
from dataclasses import dataclass, replace
from datetime import date, timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch
from urllib.parse import urljoin
from xml.sax.saxutils import escape

import httpcore2
import httpx2
import pytest
import vobject
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.db.models.fetch_modes import FetchMode
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import system_context

from angee.base.serialization import canonical_json_sha256
from angee.integrate.errors import IntegrationError
from angee.integrate.http import HttpClient, PinnedTransport, ResponseTooLargeError
from angee.integrate.states import (
    ConflictKeep,
    LinkStatus,
    StreamDirection,
    StreamKind,
    StreamPhase,
    StreamState,
    SyncFailureKind,
    SyncFailureStatus,
)
from angee.integrate.streams import (
    BridgeSyncError,
    CursorInvalid,
    PushPreview,
    RemoteRejected,
    advance_stream,
    begin_stream_cycle,
    preview_push,
    push_stream,
    reconcile_stream,
    sync_bridge,
)
from angee.integrate.testing.http import mock_transport
from angee.integrate.testing.records import current_stream, make_integration
from angee.integrate.testing.streams import applied_history, failure_state
from angee.parties.backends import (
    CONTACT_FIELDS,
    ParsedAddress,
    ParsedContact,
    ParsedPhoto,
    contact_from_projection,
    contact_projection,
)
from angee.parties_integrate_carddav import backend as carddav_backend
from angee.parties_integrate_carddav.backend import (
    _DAV_RESPONSE_CAP,
    CardDavDirectoryBackend,
    CardDavError,
    ParsedCard,
    _parse_vcard,
    _xml,
)
from angee.storage.exceptions import UploadTargetNotFound, UploadTooLarge
from angee.storage.models import UploadState
from angee.storage.testing import PNG_BYTES
from angee.storage.testing import drive as drive
from angee.storage.testing import image_drive as image_drive

Backend = apps.get_model("storage", "Backend")
Directory = apps.get_model("parties", "Directory")
Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Folder = apps.get_model("parties", "Folder")
Handle = apps.get_model("parties", "Handle")
MimeType = apps.get_model("storage", "MimeType")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
RecordLink = apps.get_model("integrate", "RecordLink")
RelationshipKind = apps.get_model("parties", "RelationshipKind")
SyncStream = apps.get_model("integrate", "SyncStream")

pytestmark = pytest.mark.django_db(transaction=True)

_BASE = "https://dav.example/"
_BOOK = f"{_BASE}books/contacts/"
_HREF = f"{_BOOK}ada.vcf"
_NAMESPACES = {"d": "DAV:", "card": "urn:ietf:params:xml:ns:carddav"}
_DECLARED_FIELDS = {
    "display_name",
    "name_prefix",
    "given_name",
    "additional_name",
    "family_name",
    "name_suffix",
    "nickname",
    "notes",
    "organization",
    "title",
    "role",
    "birthday",
    "anniversary",
    "emails",
    "phones",
    "addresses",
    "photo",
}


def _card(*, uid: str = "ada", name: str = "Ada Lovelace", notes: str = "Original") -> str:
    return f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nN:Lovelace;Ada;;;\r\nNOTE:{notes}\r\nEND:VCARD\r\n"


class FakeDav:
    """An in-memory DAV server with actual If-Match/If-None-Match semantics."""

    def __init__(self) -> None:
        self.version = 0
        self.cards: dict[str, tuple[str, str]] = {}
        self.events: list[tuple[int, str, bool]] = []
        self.invalid_tokens: set[str] = set()
        self.requests: list[tuple[str, str, dict[str, str], str]] = []
        self.photos: dict[str, bytes] = {}
        self.private_access: list[bool] = []
        self.include_collection_response = False
        self.has_sync_token = True
        self.has_ctag = False
        self.list_etags = True
        self.read_only = False
        self.books = {_BOOK: "Contacts"}
        self.store(_HREF, _card())

    @property
    def token(self) -> str:
        return f"https://dav.example/opaque-token/{self.version}"

    def store(self, href: str, card: str) -> str:
        self.version += 1
        etag = f'"resource-{self.version}"'
        self.cards[href] = (card, etag)
        self.events.append((self.version, href, False))
        return etag

    def remove(self, href: str) -> None:
        self.version += 1
        self.cards.pop(href)
        self.events.append((self.version, href, True))

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        method, url = request.method, str(request.url)
        text = request.content.decode()
        headers = dict(request.headers)
        self.requests.append((method, url, headers, text))
        assert not connection.in_atomic_block, "DAV transport must remain outside database transactions"
        if method == "GET":
            if url in self.photos:
                return httpx2.Response(200, content=self.photos[url])
            if url not in self.cards:
                return httpx2.Response(404)
            card, etag = self.cards[url]
            return httpx2.Response(200, content=card.encode(), headers={"ETag": etag})
        if method in {"PUT", "DELETE"}:
            if self.read_only:
                return httpx2.Response(403)
            current = self.cards.get(url)
            rejected = (headers.get("if-none-match") == "*" and current is not None) or (
                "if-match" in headers and (current is None or headers["if-match"] != current[1])
            )
            if rejected:
                return httpx2.Response(412)
            if method == "DELETE":
                self.remove(url)
                return httpx2.Response(204)
            assert headers.get("if-match") or headers.get("if-none-match") == "*"
            etag = self.store(url, text)
            return httpx2.Response(204 if current else 201, headers={"ETag": etag})
        root = ElementTree.fromstring(text)
        if method == "REPORT":
            if root.tag == "{DAV:}sync-collection":
                token = root.findtext("d:sync-token", default="", namespaces=_NAMESPACES)
                if token in self.invalid_tokens:
                    return httpx2.Response(403, content=b'<d:error xmlns:d="DAV:"><d:valid-sync-token/></d:error>')
                since = int(token.rsplit("/", 1)[1]) if token else 0
                changed = {
                    href: removed
                    for version, href, removed in self.events
                    if version > since and href.startswith(url)
                }
                responses = "".join(self._response(href, removed=removed) for href, removed in sorted(changed.items()))
                if self.include_collection_response:
                    responses = self._property(url, "<d:resourcetype><d:collection/></d:resourcetype>") + responses
                return self._multistatus(responses, token=True)
            assert root.tag == "{urn:ietf:params:xml:ns:carddav}addressbook-multiget"
            hrefs = [urljoin(url, item.text or "") for item in root.findall("d:href", _NAMESPACES)]
            return self._multistatus("".join(self._response(href, data=True) for href in hrefs))
        assert method == "PROPFIND"
        if root.find(".//d:current-user-principal", _NAMESPACES) is not None:
            return self._multistatus(
                self._property(
                    _BASE,
                    "<d:current-user-principal><d:href>/principal/</d:href></d:current-user-principal>",
                )
            )
        if root.find(".//card:addressbook-home-set", _NAMESPACES) is not None:
            return self._multistatus(
                self._property(
                    f"{_BASE}principal/",
                    "<card:addressbook-home-set><d:href>/books/</d:href></card:addressbook-home-set>",
                )
            )
        if url == f"{_BASE}books/":
            return self._multistatus(
                "".join(
                    self._property(
                        book,
                        "<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>"
                        f"<d:displayname>{escape(name)}</d:displayname>",
                    )
                    for book, name in sorted(self.books.items())
                )
            )
        if url not in self.books:
            return httpx2.Response(404)
        collection = self._property(
            url,
            "<d:resourcetype><d:collection/></d:resourcetype>"
            + (f"<d:sync-token>{self.token}</d:sync-token>" if self.has_sync_token else "")
            + (f"<cs:getctag>{self.version}</cs:getctag>" if self.has_ctag else ""),
        )
        members = (
            "".join(self._response(href) for href in sorted(self.cards) if href.startswith(url))
            if headers.get("depth") == "1"
            else ""
        )
        return self._multistatus(collection + members)

    def _response(self, href: str, *, removed: bool = False, data: bool = False) -> str:
        if removed or href not in self.cards:
            return (
                f"<d:response><d:href>{escape(href)}</d:href><d:status>HTTP/1.1 404 Not Found</d:status></d:response>"
            )
        card, etag = self.cards[href]
        props = (
            f"<d:getetag>{escape(etag)}</d:getetag>" if self.list_etags or data else ""
        ) + "<d:getcontenttype>text/vcard</d:getcontenttype><d:resourcetype/>"
        if data:
            props += f"<card:address-data>{escape(card)}</card:address-data>"
        return self._property(href, props)

    @staticmethod
    def _property(href: str, props: str) -> str:
        return (
            f"<d:response><d:href>{escape(href)}</d:href><d:propstat><d:prop>{props}</d:prop>"
            "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        )

    def _multistatus(self, responses: str, *, token: bool = False) -> httpx2.Response:
        tail = f"<d:sync-token>{self.token}</d:sync-token>" if token else ""
        xml = (
            '<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav" '
            'xmlns:cs="http://calendarserver.org/ns/">'
            f"{responses}{tail}</d:multistatus>"
        )
        return httpx2.Response(207, content=xml.encode())


def contact_links() -> Any:
    """Contact identities, apart from the address-book link holding their stream."""

    return RecordLink.objects.filter(stream__key="contacts")


def contact_applications() -> Any:
    """Contact application snapshots, apart from the address book's own."""

    return applied_history().filter(stream__key="contacts")


@dataclass
class Replica:
    directory: Any
    backend: CardDavDirectoryBackend
    server: FakeDav
    stream: Any
    addressbooks: Any

    def pull(self) -> Any:
        result = advance_stream(self.stream, self.backend)
        self.stream = result.stream
        return result

    def baseline(self) -> tuple[Any, Any]:
        result = self.pull()
        assert result.count == 1
        link = RecordLink.objects.get(stream=self.stream, external_key="ada")
        return link.target, link

    def enroll(self, person: Any, *, external_key: str | None = None) -> Any:
        """Bind the existing contact fixture through the external-identity owner."""
        link = RecordLink.objects.observe(self.stream, external_key or f"angee-{person.pk}")
        link.target = person
        link.save(update_fields=["target_content_type", "target_object_id"])
        return link

    def reconcile(self, *, page_bound: int = 100) -> int:
        absent = 0
        for _ in range(20):
            absent += reconcile_stream(self.stream, self.backend, page_bound=page_bound)
            self.stream.refresh_from_db()
            if not self.stream.reconcile_state:
                return absent
        pytest.fail("The CardDAV reconciliation checkpoint did not finish")


def real_network() -> Any:
    """Restore the pinned transport inside the replica's scripted network, for address-policy tests."""

    return patch.object(HttpClient, "transport_factory", PinnedTransport)


@pytest.fixture
def replica(db: None) -> Iterator[Replica]:
    """Create the complete existing model graph, preserving real ingest/cascades."""

    del db
    with system_context(reason="test CardDAV replica"):
        directory = make_integration(
            "carddav-replica",
            model=Directory,
            backend_class="carddav",
            config={"server_url": _BASE},
        )
        RelationshipKind.objects.create(
            slug="employee",
            name="Employee",
            inverse_name="Employer",
            category="professional",
            other_party_kind="organization",
        )
        server = FakeDav()

        def answer(request: httpx2.Request) -> httpx2.Response:
            server.private_access.append(request.extensions["allow_private"])
            return server.handle_request(request)  # tests may replace the server's handler

        with mock_transport(answer):
            backend = CardDavDirectoryBackend(directory)
            (parent,) = backend.streams()
            assert (parent.key, parent.partition, parent.direction) == ("addressbooks", "", StreamDirection.PULL)
            addressbooks = advance_stream(SyncStream.objects.current(directory, parent), backend).stream
            _, definition = backend.streams()
            assert (definition.key, definition.partition, definition.kind, definition.direction) == (
                "contacts",
                _BOOK,
                StreamKind.RECORD_REPLICA,
                StreamDirection.BIDIRECTIONAL,
            )
            assert definition.container == RecordLink.objects.get(stream=addressbooks, external_key=_BOOK)
            stream = SyncStream.objects.current(directory, definition)
            server.requests.clear()
            yield Replica(directory, backend, server, stream, addressbooks)
            backend.close()


def test_new_remote_contact_uses_ingest_identity_and_both_bases(replica: Replica) -> None:
    person, link = replica.baseline()
    folder = Folder.objects.get(directory=replica.directory)
    assert (link.stream.partition, link.stream.container.target) == (_BOOK, folder)
    assert link.target_object_id == str(person.pk)
    assert link.remote_version == replica.server.cards[_HREF][1]
    assert link.applied_base.source_hash and canonical_json_sha256(link.applied_base.mapped_payload)
    assert canonical_json_sha256(link.applied_base.mapped_payload) == canonical_json_sha256(
        contact_projection(Party.objects.project_contact(person))
    )
    assert link.origin == "remote"
    assert replica.stream.cursor == {"sync_token": replica.server.token}


@pytest.mark.parametrize("ctag", [False, True])
def test_tokenless_collection_lists_etags_for_new_changed_removed_and_unchanged_cards(
    replica: Replica,
    ctag: bool,
) -> None:
    replica.server.has_sync_token = False
    replica.server.has_ctag = ctag
    person, link = replica.baseline()
    assert link.remote_version == replica.server.cards[_HREF][1]
    assert replica.stream.cursor == {"sync_token": "", "ctag": str(replica.server.version) if ctag else ""}

    replica.server.requests.clear()
    assert replica.pull().count == 0
    assert not [request for request in replica.server.requests if request[0] == "REPORT"]
    listings = [request for request in replica.server.requests if request[2]["depth"] == "1"]
    assert len(listings) == (0 if ctag else 1)

    grace_href = f"{_BOOK}grace.vcf"
    replica.server.store(_HREF, _card(notes="Changed"))
    replica.server.store(grace_href, _card(uid="grace", name="Grace Hopper"))
    replica.server.requests.clear()
    assert replica.pull().count == 2
    person.refresh_from_db()
    link.refresh_from_db()
    assert person.notes == "Changed"
    assert link.remote_version == replica.server.cards[_HREF][1]
    assert RecordLink.objects.get(stream=replica.stream, external_key="grace").target.display_name == "Grace Hopper"
    multigets = [body for method, _, _, body in replica.server.requests if method == "REPORT"]
    assert len(multigets) == 1 and "sync-collection" not in multigets[0]
    assert {item.text for item in ElementTree.fromstring(multigets[0]).findall("d:href", _NAMESPACES)} == {
        _HREF,
        grace_href,
    }

    replica.server.remove(_HREF)
    replica.server.requests.clear()
    assert replica.pull().count == 1
    link.refresh_from_db()
    assert link.status == LinkStatus.TOMBSTONE
    assert not [request for request in replica.server.requests if request[0] == "REPORT"]
    assert Person.objects.filter(pk=person.pk).exists()  # Existing retain policy still owns local deletion.


def test_tokenless_listing_pages_resume_without_relisting_and_commit_the_captured_ctag(replica: Replica) -> None:
    replica.server.has_sync_token = False
    replica.server.has_ctag = True
    grace_href = f"{_BOOK}grace.vcf"
    replica.server.store(grace_href, _card(uid="grace", name="Grace Hopper"))
    captured_ctag = str(replica.server.version)
    result = advance_stream(replica.stream, replica.backend, page_bound=1)
    replica.stream = result.stream
    assert not result.exhausted
    assert replica.stream.cursor == {
        "sync_token": "",
        "next_token": "",
        "next_ctag": captured_ctag,
        "more": False,
        "pending": [{"href": grace_href, "removed": False}],
    }
    replica.server.store(_HREF, _card(notes="Edited during paging"))
    replica.server.requests.clear()
    result = advance_stream(replica.stream, replica.backend, page_bound=1)
    replica.stream = result.stream
    assert result.exhausted
    assert [request[0] for request in replica.server.requests] == ["REPORT"]
    assert replica.stream.cursor == {"sync_token": "", "ctag": captured_ctag}
    assert replica.pull().count == 1
    assert RecordLink.objects.get(stream=replica.stream, external_key="ada").target.notes == "Edited during paging"
    assert replica.stream.cursor == {"sync_token": "", "ctag": str(replica.server.version)}


def test_tokenless_collection_completes_a_bridge_sync_without_error_telemetry(replica: Replica) -> None:
    replica.server.has_sync_token = False
    replica.server.has_ctag = True
    assert replica.directory.run_sync(now=timezone.now()) == 1
    replica.directory.refresh_from_db()
    replica.stream.refresh_from_db()
    assert replica.directory.sync_error == replica.directory.last_error == ""
    assert replica.directory.sync_stage == replica.directory.SyncStage.COMPLETED
    assert replica.stream.cursor == {"sync_token": "", "ctag": str(replica.server.version)}
    assert RecordLink.objects.get(stream=replica.stream, external_key="ada").target.display_name == "Ada Lovelace"


def test_carddav_refusal_reaches_bridge_telemetry_with_the_failed_partition(replica: Replica) -> None:
    replica.server.has_sync_token = False
    replica.server.list_etags = False
    with pytest.raises(BridgeSyncError) as refused:
        replica.directory.run_sync(now=timezone.now())
    assert isinstance(refused.value.__cause__, CardDavError)
    replica.directory.refresh_from_db()
    assert replica.directory.sync_error == (
        "contacts (/books/contacts/): The CardDAV address book (/books/contacts/) exposes neither "
        "a DAV:sync-token nor a complete ETag listing."
    )
    assert replica.directory.sync_progress["details"]["partition"] == "/books/contacts/"
    assert replica.directory.sync_progress["details"]["stage"] == "pull"


def test_collection_markers_ignore_unsupported_properties_and_preserve_successful_ctag(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    props = (
        f"<d:response><d:href>{_BOOK}</d:href>"
        "<d:propstat><d:prop><d:sync-token>unavailable-token</d:sync-token></d:prop>"
        "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
        "<d:propstat><d:prop><cs:getctag>available-ctag</cs:getctag></d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    )
    monkeypatch.setattr(replica.server, "handle_request", lambda request: replica.server._multistatus(props))
    assert replica.backend._collection_state(_BOOK) == ("", "available-ctag")


@pytest.mark.parametrize("unavailable", ["missing_etag", "http_error", "invalid_inventory", "invalid_xml"])
def test_tokenless_collection_without_complete_etag_inventory_reports_a_safe_error(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
    unavailable: str,
) -> None:
    replica.server.has_sync_token = False
    replica.server.list_etags = unavailable != "missing_etag"
    original = replica.server.handle_request

    def refuse(request: httpx2.Request) -> httpx2.Response:
        if request.headers["depth"] == "1" and unavailable != "missing_etag":
            if unavailable == "http_error":
                return httpx2.Response(403, content=b"private vendor payload")
            return httpx2.Response(
                207,
                content=b"invalid XML" if unavailable == "invalid_xml" else b'<d:multistatus xmlns:d="DAV:"/>',
            )
        return original(request)

    monkeypatch.setattr(replica.server, "handle_request", refuse)
    with pytest.raises(CardDavError) as refused:
        replica.pull()
    assert isinstance(refused.value, IntegrationError)
    assert refused.value.public_message == (
        "The CardDAV address book (/books/contacts/) exposes neither a DAV:sync-token nor a complete ETag listing."
    )
    replica.stream.refresh_from_db()
    assert replica.stream.cursor == {}
    assert not contact_links().exists()


def test_a_tokenless_listing_the_server_cannot_answer_for_now_keeps_integrates_transient_refusal(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a refusal no later attempt outlives reads as an incomplete inventory; an outage waits and retries."""

    replica.server.has_sync_token = False
    original = replica.server.handle_request

    def unavailable(request: httpx2.Request) -> httpx2.Response:
        if request.headers["depth"] == "1":
            return httpx2.Response(503, headers={"Retry-After": "30"})
        return original(request)

    monkeypatch.setattr(replica.server, "handle_request", unavailable)
    with pytest.raises(CardDavError) as refused:
        replica.pull()

    assert (refused.value.public_message, refused.value.transient, refused.value.retry_after) == (
        "CardDAV is temporarily unavailable (HTTP 503).",
        True,
        timedelta(seconds=30),
    )
    replica.stream.refresh_from_db()
    assert replica.stream.cursor == {}
    assert not contact_links().exists()


@pytest.mark.parametrize("reset_before_baseline", [False, True])
def test_baseline_adopts_existing_contacts_across_pages_without_write_back(
    replica: Replica, reset_before_baseline: bool
) -> None:
    existing = {
        uid: Person.objects.create(
            display_name=f"Local {uid}",
            notes="Pre-existing local notes",
            created_by_id=replica.directory.owner_id,
        )
        for uid in ("ada", "grace")
    }
    for uid, person in existing.items():
        replica.enroll(person, external_key=uid)
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper", notes="Remote Grace"))
    if reset_before_baseline:
        replica.stream = SyncStream.objects.bump_generation(replica.stream)
    assert not contact_applications().exists()
    replica.server.requests.clear()

    for index, (uid, person) in enumerate(existing.items(), start=1):
        result = advance_stream(replica.stream, replica.backend, page_bound=1)
        replica.stream = result.stream

        assert result.count == 1
        assert not result.failure_ids
        assert result.exhausted is (index == 2)
        assert replica.stream.phase == (StreamPhase.DELTA if result.exhausted else StreamPhase.BASELINE)
        person.refresh_from_db()
        href = f"{_BOOK}{uid}.vcf"
        raw, etag = replica.server.cards[href]
        remote = _parse_vcard(vobject.readOne(raw), etag=etag, href=href, raw=raw)
        projection = contact_projection(Party.objects.project_contact(person))
        assert projection == contact_projection(remote)
        link = RecordLink.objects.get(stream=replica.stream, external_key=uid)
        assert link.target_object_id == str(person.pk)
        assert link.status == LinkStatus.CURRENT
        assert link.origin == "remote"
        assert canonical_json_sha256(link.applied_base.mapped_payload) == canonical_json_sha256(projection)
        assert link.applied_base.source_hash == canonical_json_sha256(contact_projection(remote))
        assert link.remote_version == etag
        assert applied_history().filter(id=link.pk, applied_at__isnull=False).count() == 1
        assert contact_applications().count() == index

    assert Person.objects.count() == contact_links().count() == 2
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))
    assert push_stream(replica.stream, replica.backend).count == 0
    assert not [request for request in replica.server.requests if request[0] in {"PUT", "DELETE"}]


@pytest.mark.parametrize("bounded", [False, True])
def test_local_only_contact_waits_until_first_baseline_completes(replica: Replica, bounded: bool) -> None:
    person = Person.objects.create(
        display_name="Grace Hopper",
        given_name="Grace",
        family_name="Hopper",
        created_by_id=replica.directory.owner_id,
    )
    replica.enroll(person, external_key="grace")
    replica.server.requests.clear()

    assert push_stream(replica.stream, replica.backend).count == 0
    assert not contact_links().filter(applied_base__isnull=False).exists()
    assert not replica.server.requests

    if bounded:
        replica.stream = advance_stream(replica.stream, replica.backend).stream
        assert set(replica.server.cards) == {_HREF}
        assert not [request for request in replica.server.requests if request[0] in {"PUT", "DELETE"}]
        assert push_stream(replica.stream, replica.backend).count == 1
    else:
        assert sync_bridge(replica.directory) == 2

    replica.stream.refresh_from_db()
    assert replica.stream.phase == StreamPhase.DELTA
    assert Person.objects.filter(pk=person.pk).exists()
    link = RecordLink.objects.get(stream=replica.stream, target_object_id=str(person.pk))
    puts = [request for request in replica.server.requests if request[0] == "PUT"]
    assert len(puts) == 1
    assert puts[0][2]["if-none-match"] == "*"
    assert link.external_key == "grace"
    assert link.remote_version == replica.server.cards[puts[0][1]][1]
    assert link.applied_base.source_hash and canonical_json_sha256(link.applied_base.mapped_payload)
    assert link.origin == "local"
    assert vobject.readOne(replica.server.cards[puts[0][1]][0]).fn.value == "Grace Hopper"
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))
    replica.server.requests.clear()

    assert sync_bridge(replica.directory) == 0
    assert not [request for request in replica.server.requests if request[0] in {"PUT", "DELETE"}]


def test_remote_edit_updates_same_party_through_adapter(replica: Replica) -> None:
    person, link = replica.baseline()
    replica.server.store(_HREF, _card(notes="Remote edit"))
    result = replica.pull()
    person.refresh_from_db()
    link.refresh_from_db()
    assert result.count == 1
    assert person.notes == "Remote edit"
    assert link.target_object_id == str(person.pk)
    assert link.remote_version == replica.server.cards[_HREF][1]
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))


def test_local_edit_conditional_put_updates_version_and_both_bases(replica: Replica) -> None:
    person, link = replica.baseline()
    old_version, old_remote, old_local = (
        link.remote_version,
        link.applied_base.source_hash,
        canonical_json_sha256(link.applied_base.mapped_payload),
    )
    person.notes = "Local edit"
    person.save(update_fields=["notes"])
    result = push_stream(replica.stream, replica.backend)
    link.refresh_from_db()
    puts = [request for request in replica.server.requests if request[0] == "PUT"]
    assert result.count == len(puts) == 1
    assert puts[0][2]["if-match"] == old_version
    assert link.remote_version == replica.server.cards[_HREF][1] != old_version
    assert link.applied_base.source_hash != old_remote
    assert canonical_json_sha256(link.applied_base.mapped_payload) != old_local
    assert canonical_json_sha256(link.applied_base.mapped_payload) == canonical_json_sha256(
        contact_projection(Party.objects.project_contact(person))
    )
    raw, etag = replica.server.cards[_HREF]
    observed = _parse_vcard(vobject.readOne(raw), etag=etag, href=_HREF, raw=raw)
    assert link.applied_base.source_hash == canonical_json_sha256(contact_projection(observed))
    assert link.origin == "local"


@pytest.mark.parametrize("selected", ["linked", "named", "generated", "empty", "bound-alias"])
def test_selected_push_projects_only_requested_contacts(
    replica: Replica, monkeypatch: pytest.MonkeyPatch, selected: str
) -> None:
    person, link = replica.baseline()
    person.notes = "Local edit"
    person.save(update_fields=["notes"])
    named = Person.objects.create(
        display_name="Grace Hopper",
        created_by_id=replica.directory.owner_id,
    )
    generated = Person.objects.create(
        display_name="Margaret Hamilton",
        created_by_id=replica.directory.owner_id,
    )
    replica.enroll(generated)
    if selected != "bound-alias":
        replica.enroll(named, external_key="grace")
    choices = {
        "linked": (link.external_key, person),
        "named": ("grace", named),
        "generated": (f"angee-{generated.pk}", generated),
        "bound-alias": ("grace", named),
    }
    if selected == "bound-alias":
        aliased = RecordLink.objects.observe(replica.stream, "remote-grace")
        RecordLink.objects.promote(aliased, source_payload={}, source_hash="base", mapped_payload={}, target=named)
    keys = frozenset() if selected == "empty" else frozenset({choices[selected][0]})
    expected = set() if selected in {"empty", "bound-alias"} else {choices[selected][1].pk}
    projected: set[int] = set()
    project_contacts = Party.objects.project_contacts

    def capture_projection(people: Any) -> Any:
        people = tuple(people)
        projected.update(person.pk for person in people)
        return project_contacts(people)

    monkeypatch.setattr(Party.objects, "project_contacts", capture_projection)
    replica.server.requests.clear()

    result = push_stream(replica.stream, replica.backend, external_keys=keys)

    assert projected == expected
    assert result.count == len(expected)
    assert len([request for request in replica.server.requests if request[0] == "PUT"]) == len(expected)


@pytest.mark.parametrize("remote_deleted,local_deleted", [(False, False), (True, False), (False, True)])
def test_concurrent_vcard_changes_remain_conflicts(
    replica: Replica,
    remote_deleted: bool,
    local_deleted: bool,
) -> None:
    """Both edit, remote delete/local edit and local delete/remote edit have no winner."""

    person, link = replica.baseline()
    old_bases = (
        link.applied_base.source_hash,
        canonical_json_sha256(link.applied_base.mapped_payload),
        link.applied_base.remote_version,
    )
    person_pk = person.pk
    if local_deleted:
        person.trash()
    else:
        person.notes = "Local edit"
        person.save(update_fields=["notes"])
    if remote_deleted:
        replica.server.remove(_HREF)
    else:
        replica.server.store(_HREF, _card(notes="Remote edit"))
    result = replica.pull()
    link.refresh_from_db()
    assert result.failure_ids
    assert (
        next((row for row in RecordLink.objects.get(pk=link.pk).failures(open_only=False))).kind
        == SyncFailureKind.CONFLICT
    )
    assert link.status == LinkStatus.FAILED
    assert (
        link.applied_base.source_hash,
        canonical_json_sha256(link.applied_base.mapped_payload),
        link.applied_base.remote_version,
    ) == old_bases
    assert link.remote_version == ("" if remote_deleted else replica.server.cards[_HREF][1])
    assert not [request for request in replica.server.requests if request[0] in {"PUT", "DELETE"}]
    if local_deleted:
        assert not Party.objects.canonical().filter(pk=person_pk).exists()
        assert Party.objects.get(pk=person_pk).is_trashed
    else:
        person.refresh_from_db()
        assert person.notes == "Local edit"


def test_put_etag_mismatch_records_conflict_without_local_overwrite(replica: Replica) -> None:
    person, link = replica.baseline()
    old_bases = (
        link.applied_base.source_hash,
        canonical_json_sha256(link.applied_base.mapped_payload),
        link.applied_base.remote_version,
    )
    person.notes = "Keep local edit"
    person.save(update_fields=["notes"])
    replica.server.store(_HREF, _card(notes="Concurrent remote edit"))
    result = push_stream(replica.stream, replica.backend)
    person.refresh_from_db()
    link.refresh_from_db()
    assert result.count == 0
    assert result.failure_ids
    assert (
        next((row for row in RecordLink.objects.get(pk=link.pk).failures(open_only=False))).kind
        == SyncFailureKind.CONFLICT
    )
    assert person.notes == "Keep local edit"
    assert (
        link.applied_base.source_hash,
        canonical_json_sha256(link.applied_base.mapped_payload),
        link.applied_base.remote_version,
    ) == old_bases
    assert "Concurrent remote edit" in replica.server.cards[_HREF][0]


def test_read_only_book_sets_a_refused_card_aside_without_failing_the_book(replica: Replica) -> None:
    person, link = replica.baseline()
    person.notes = "Local edit a shared directory will not take"
    person.save(update_fields=["notes"])
    replica.server.read_only = True

    result = push_stream(replica.stream, replica.backend)

    link.refresh_from_db()
    failure = next((row for row in RecordLink.objects.get(pk=link.pk).failures(open_only=False)))
    assert result.count == 0
    assert failure.kind == SyncFailureKind.REMOTE_REJECTED
    assert failure.code == "remote_forbidden"
    person.refresh_from_db()
    assert person.notes == "Local edit a shared directory will not take"
    # A later cycle inside the refusal's backoff asks the server nothing, and the
    # preview shows the card held back.
    replica.server.requests.clear()
    assert push_stream(replica.stream, replica.backend).count == 0
    assert not [request for request in replica.server.requests if request[0] == "PUT"]
    assert preview_push(replica.stream, replica.backend).held == ("ada",)
    # Once the backoff passes, the push asks once more and meets the same refusal on
    # the same failure row; the shared directory's card is never overwritten.
    for failure_row in [
        row
        for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
        if row.id == failure.pk
    ]:
        failure_state(failure_row, retry_at=timezone.now() - timedelta(seconds=1))
    assert push_stream(replica.stream, replica.backend).count == 0
    assert len([request for request in replica.server.requests if request[0] == "PUT"]) == 1
    assert len(RecordLink.objects.get(pk=link.pk).failures(open_only=False)) == 1
    assert "Local edit" not in replica.server.cards[_HREF][0]


def _refused_new_contacts(replica: Replica, count: int) -> list[Any]:
    """Create ``count`` local contacts a read-only book refuses, after one push."""

    person, _link = replica.baseline()
    replica.server.read_only = True
    with system_context(reason="test new local contacts"):
        people = [
            Person.objects.create(display_name=f"New {index}", created_by_id=person.created_by_id)
            for index in range(count)
        ]
    for local in people:
        replica.enroll(local)
    replica.server.requests.clear()
    assert push_stream(replica.stream, replica.backend).count == 0
    return people


def test_refused_new_contacts_each_wait_out_their_own_backoff(replica: Replica) -> None:
    """Two new records share an empty source hash; each still keeps its own refusal and retry time."""

    people = _refused_new_contacts(replica, 3)
    keys = {f"angee-{person.pk}" for person in people}
    assert len([request for request in replica.server.requests if request[0] == "PUT"]) == 3
    refusals = [
        row
        for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
        if row.kind == SyncFailureKind.REMOTE_REJECTED
        if row.is_open
    ]
    assert {row.link.external_key for row in refusals} == keys
    assert {row.attempts for row in refusals} == {1}

    replica.server.requests.clear()
    assert push_stream(replica.stream, replica.backend).count == 0
    assert not [request for request in replica.server.requests if request[0] == "PUT"]
    assert set(preview_push(replica.stream, replica.backend).held) == keys


def test_a_refused_new_contact_does_not_stop_the_book(replica: Replica) -> None:
    """The rescan leaves refused writes to the push: a record the remote never stored has nothing to read."""

    _refused_new_contacts(replica, 1)
    for failure_row in [row for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures()]:
        failure_state(failure_row, retry_at=timezone.now() - timedelta(seconds=1))
    begin_stream_cycle(replica.stream, replica.backend)
    replica.server.requests.clear()
    assert push_stream(replica.stream, replica.backend).count == 0
    assert len([request for request in replica.server.requests if request[0] == "PUT"]) == 1


def test_a_write_that_lands_after_a_refusal_resolves_it(replica: Replica) -> None:
    person, link = replica.baseline()
    person.notes = "Local edit"
    person.save(update_fields=["notes"])
    replica.server.read_only = True
    assert push_stream(replica.stream, replica.backend).count == 0
    refusal = next((row for row in RecordLink.objects.get(pk=link.pk).failures(open_only=False)))

    replica.server.read_only = False
    for failure_row in [
        row
        for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
        if row.id == refusal.pk
    ]:
        failure_state(failure_row, retry_at=timezone.now() - timedelta(seconds=1))
    assert push_stream(replica.stream, replica.backend).count == 1

    refusal = failure_state(refusal)
    assert not refusal.is_open


def test_a_resync_does_not_resend_a_card_held_by_its_refusal(replica: Replica) -> None:
    """The page write pass and the push share one hold rule."""

    person, _link = replica.baseline()
    person.notes = "Local edit a shared directory will not take"
    person.save(update_fields=["notes"])
    replica.server.read_only = True
    assert push_stream(replica.stream, replica.backend).count == 0
    replica.server.requests.clear()
    SyncStream.objects.request_resync(replica.stream)
    for _ in range(3):
        replica.pull()
    assert not [request for request in replica.server.requests if request[0] == "PUT"]


def test_a_refusal_resolved_between_the_page_passes_waits_for_the_next_page(
    replica: Replica, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first pass's hold decides: the page neither writes nor fails, and the next push writes."""

    person, _link = replica.baseline()
    person.notes = "Local edit a shared directory will not take"
    person.save(update_fields=["notes"])
    replica.server.read_only = True
    assert push_stream(replica.stream, replica.backend).count == 0
    refusal = next(
        (
            row
            for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
            if row.kind == SyncFailureKind.REMOTE_REJECTED
            if row.is_open
        )
    )
    replica.server.read_only = False
    replica.server.requests.clear()
    prepare_page = replica.backend.prepare_page

    def resolve_meanwhile(stream: Any, page: Any) -> None:
        prepare_page(stream, page)
        refusal.resolve()

    monkeypatch.setattr(replica.backend, "prepare_page", resolve_meanwhile)
    SyncStream.objects.request_resync(replica.stream)
    for _ in range(3):
        replica.pull()

    refusal = failure_state(refusal)
    assert not refusal.is_open
    assert not [request for request in replica.server.requests if request[0] == "PUT"]
    assert push_stream(replica.stream, replica.backend).count == 1
    assert "Local edit a shared directory will not take" in replica.server.cards[_HREF][0]


def test_a_due_refusal_no_longer_holds_its_write(replica: Replica) -> None:
    person, _link = replica.baseline()
    person.notes = "Local edit a shared directory will not take"
    person.save(update_fields=["notes"])
    replica.server.read_only = True
    assert push_stream(replica.stream, replica.backend).count == 0
    refusal = next(
        (
            row
            for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
            if row.kind == SyncFailureKind.REMOTE_REJECTED
            if row.is_open
        )
    )
    assert RecordLink.objects.get(pk=refusal.link_pk).write_holds
    preview = preview_push(replica.stream, replica.backend)
    assert (preview.writes, preview.held) == ((), ("ada",))

    for failure_row in [
        row
        for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
        if row.id == refusal.pk
    ]:
        failure_state(failure_row, retry_at=timezone.now() - timedelta(seconds=1))

    assert refusal.is_open
    assert not RecordLink.objects.get(pk=refusal.link_pk).write_holds
    assert preview_push(replica.stream, replica.backend).writes == ("ada",)


def test_a_remote_edit_the_hash_cannot_see_survives_the_next_write(replica: Replica) -> None:
    """An unchanged pull retains the card it read, so the next write-back starts from it."""

    base = _card().replace("END:VCARD", "item1.TEL;type=CELL:+14155552671\r\nitem1.X-ABLabel:WhatsApp\r\nEND:VCARD")
    replica.server.store(_HREF, base)
    person, _link = replica.baseline()
    replica.server.store(_HREF, base.replace("X-ABLabel:WhatsApp", "X-ABLabel:Signal"))
    replica.pull()
    person.notes = "Changed locally"
    person.save(update_fields=["notes"])
    assert push_stream(replica.stream, replica.backend).count == 1

    card = vobject.readOne(replica.server.cards[_HREF][0])
    assert [line.value for line in card.contents["x-ablabel"]] == ["Signal"]
    assert card.note.value == "Changed locally"


def test_the_preview_command_reports_each_current_stream_without_a_request(replica: Replica) -> None:
    person, _link = replica.baseline()
    person.notes = "Changed locally"
    person.save(update_fields=["notes"])
    replica.server.requests.clear()
    out = StringIO()
    call_command("preview_push", replica.directory.sqid, "--keys", stdout=out)
    assert out.getvalue().splitlines() == [
        f"{replica.directory.sqid} addressbooks : 0 to write, 0 held back by conflicts or refusals",
        f"{replica.directory.sqid} contacts {_BOOK}: 1 to write, 0 held back by conflicts or refusals",
        "  write ada",
    ]
    assert not replica.server.requests


def test_a_refused_contact_deleted_locally_closes_its_refusal(replica: Replica) -> None:
    """Nothing is left to write, and the remote never stored it, so no rescan would read it."""

    (person,) = _refused_new_contacts(replica, 1)
    refusal = next(
        (
            row
            for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
            if row.kind == SyncFailureKind.REMOTE_REJECTED
            if row.is_open
        )
    )
    replica.server.requests.clear()
    with system_context(reason="test refused contact deleted"):
        person.trash()
    assert push_stream(replica.stream, replica.backend).count == 0

    refusal = failure_state(refusal)
    assert refusal.is_open

    for failure_row in [
        row
        for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
        if row.id == refusal.pk
    ]:
        failure_state(failure_row, retry_at=timezone.now() - timedelta(seconds=1))
    assert push_stream(replica.stream, replica.backend).count == 0

    refusal = failure_state(refusal)
    assert not refusal.is_open
    assert not [request for request in replica.server.requests if request[0] == "PUT"]


@pytest.mark.parametrize("keep", [ConflictKeep.REMOTE, ConflictKeep.LOCAL])
def test_etag_conflict_resolution_re_reads_before_keeping_a_side(replica: Replica, keep: ConflictKeep) -> None:
    person, link = replica.baseline()
    original_version = link.remote_version
    person.notes = "Chosen local edit"
    person.save(update_fields=["notes"])
    remote_version = replica.server.store(_HREF, _card(notes="Concurrent remote edit"))
    assert push_stream(replica.stream, replica.backend).count == 0
    failed_put = [request for request in replica.server.requests if request[0] == "PUT"][-1]
    assert failed_put[2]["if-match"] == original_version
    failure = next((row for row in RecordLink.objects.get(pk=link.pk).failures(open_only=False)))
    replica.server.requests.clear()

    resolved = failure.resolve_conflict(keep=keep)

    person.refresh_from_db()
    link.refresh_from_db()
    assert resolved.status == SyncFailureStatus.RESOLVED
    assert not bool(RecordLink.objects.get(pk=link.pk).failures(open_only=True))
    puts = [request for request in replica.server.requests if request[0] == "PUT"]
    if keep == "local":
        assert person.notes == "Chosen local edit"
        assert "Chosen local edit" in replica.server.cards[_HREF][0]
        assert puts[0][2]["if-match"] == remote_version
    else:
        assert person.notes == "Concurrent remote edit"
        assert not puts
    assert link.remote_version == replica.server.cards[_HREF][1]
    assert push_stream(replica.stream, replica.backend).count == 0


def test_keeping_the_local_side_keeps_a_remote_edit_the_hash_cannot_see(replica: Replica) -> None:
    """A conflict kept local is written onto the card as re-read, not the card before the conflict."""

    labelled = "item1.TEL;type=CELL:+14155552671\r\nitem1.X-ABLabel:{label}\r\nEND:VCARD"
    replica.server.store(_HREF, _card().replace("END:VCARD", labelled.format(label="WhatsApp")))
    person, link = replica.baseline()
    person.notes = "Chosen local edit"
    person.save(update_fields=["notes"])
    replica.server.store(
        _HREF, _card(notes="Concurrent remote edit").replace("END:VCARD", labelled.format(label="Signal"))
    )
    assert push_stream(replica.stream, replica.backend).count == 0
    conflict = next(
        (
            row
            for row in RecordLink.objects.get(pk=link.pk).failures(open_only=False)
            if row.kind == SyncFailureKind.CONFLICT
        )
    )

    conflict.resolve_conflict(keep=ConflictKeep.LOCAL)

    card = vobject.readOne(replica.server.cards[_HREF][0])
    assert card.note.value == "Chosen local edit"
    assert [line.value for line in card.contents["x-ablabel"]] == ["Signal"]


def test_removed_member_tombstones_link_and_withdraws_directory_statements(replica: Replica) -> None:
    person, link = replica.baseline()
    replica.server.remove(_HREF)
    result = replica.pull()
    link.refresh_from_db()
    assert not result.failure_ids
    assert link.status == LinkStatus.TOMBSTONE
    assert link.tombstoned_at is not None
    assert Party.objects.filter(pk=person.pk).exists()
    assert not Party.statements.filter(
        subject_id=person.pk,
        link=link,
        status=Party.statements.model.StatementStatus.ASSERTED,
    ).exists()
    assert push_stream(replica.stream, replica.backend).count == 0
    assert not [request for request in replica.server.requests if request[0] == "PUT"]


def test_a_tombstone_keeps_the_assertions_another_link_of_the_source_still_observes(replica: Replica) -> None:
    """One source observing a record through two links keeps its assertions until the last link goes.

    The directory's second address book stands in for an instance's second company stream.
    """

    person, link = replica.baseline()
    with system_context(reason="test second observation"):
        other = current_stream(
            replica.directory,
            key="contacts",
            partition="/books/other/",
            kind=StreamKind.RECORD_REPLICA,
            direction=StreamDirection.BIDIRECTIONAL,
        )
        sibling = replica.enroll(person, external_key="ada-elsewhere")
        sibling.stream = other
        sibling.save(update_fields=["stream"])
    asserted = Party.statements.model.StatementStatus.ASSERTED
    linked = set(Party.statements.filter(subject_id=person.pk, link=link, status=asserted).values_list("pk", flat=True))
    assert linked

    replica.server.remove(_HREF)
    replica.pull()

    rows = Party.statements.filter(pk__in=linked)
    assert {(row.status, row.link_id) for row in rows} == {(asserted, sibling.pk)}
    with system_context(reason="test last observation leaves"):
        # Every statement table the link evidences: the party rows tracked here among them.
        assert RecordLink.objects.get(pk=sibling.pk).withdraw_statements() >= len(linked)
    assert set(rows.values_list("status", flat=True)) == {Party.statements.model.StatementStatus.WITHDRAWN}


@pytest.mark.parametrize("policy", ["conflict", "propagate"])
def test_local_delete_requires_explicit_propagation(replica: Replica, policy: str) -> None:
    person, link = replica.baseline()
    replica.stream.config = {**replica.stream.config, "local_delete": policy}
    replica.stream.save(update_fields=["config"])
    person.trash()
    result = push_stream(replica.stream, replica.backend)
    link.refresh_from_db()
    if policy == "conflict":
        assert result.failure_ids
        assert (
            next((row for row in RecordLink.objects.get(pk=link.pk).failures(open_only=False))).kind
            == SyncFailureKind.CONFLICT
        )
        assert _HREF in replica.server.cards
    else:
        assert not result.failure_ids
        assert _HREF not in replica.server.cards
        assert link.status == LinkStatus.TOMBSTONE


def test_unchanged_token_does_not_ingest_put_or_change_cursor(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    person, link = replica.baseline()
    old_cursor = dict(replica.stream.cursor)
    old_updated = person.updated_at
    revision_count = applied_history().filter(id=link.pk).count()

    def unexpected_ingest(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        pytest.fail("An unchanged token must not ingest a contact")

    monkeypatch.setattr(Party.objects, "ingest_contact", unexpected_ingest)
    replica.server.requests.clear()
    result = replica.pull()
    pushed = push_stream(replica.stream, replica.backend)
    person.refresh_from_db()
    assert result.count == pushed.count == 0
    assert replica.stream.cursor == old_cursor
    assert person.updated_at == old_updated
    assert applied_history().filter(id=link.pk).count() == revision_count
    assert not [request for request in replica.server.requests if request[0] in {"PUT", "DELETE"}]
    assert not any("addressbook-multiget" in request[3] for request in replica.server.requests)


def test_invalid_sync_token_bumps_generation_and_repeats_baseline(replica: Replica) -> None:
    person, link = replica.baseline()
    old_generation = replica.stream.generation
    replica.server.invalid_tokens.add(replica.stream.cursor["sync_token"])
    replica.server.store(_HREF, _card(notes="Fresh baseline"))
    result = replica.pull()
    assert result.reset
    assert replica.stream.generation == old_generation + 1
    assert replica.stream.phase == StreamPhase.BASELINE
    assert replica.stream.cursor == {}
    replica.server.requests.clear()
    result = replica.pull()
    link.refresh_from_db()
    assert not result.reset
    assert link.pk == RecordLink.objects.get(stream=replica.stream, external_key="ada").pk
    assert link.target_object_id == str(person.pk)
    assert link.last_verified_generation == replica.stream.generation
    assert any(
        method == "PROPFIND" and headers.get("depth") == "1" for method, _, headers, _ in replica.server.requests
    )
    assert replica.stream.cursor == {"sync_token": replica.server.token}


def test_new_local_person_is_created_conditionally_then_recognized(replica: Replica) -> None:
    replica.baseline()
    person = Person.objects.create(
        display_name="Grace Hopper",
        given_name="Grace",
        family_name="Hopper",
        created_by_id=replica.directory.owner_id,
    )
    replica.enroll(person)
    result = push_stream(replica.stream, replica.backend)
    link = RecordLink.objects.get(stream=replica.stream, target_object_id=str(person.pk))
    puts = [request for request in replica.server.requests if request[0] == "PUT"]
    assert result.count == 1
    assert link.external_key == f"angee-{person.pk}"
    assert puts[-1][2]["if-none-match"] == "*"
    assert link.origin == "local"
    # A new outbound identity has its locator in the applied revision before a
    # pull can populate link metadata; both locator consumers must retain it.
    assert not link.metadata.get("href")
    assert set(replica.backend.enumerate_keys(replica.stream)) == {"ada", link.external_key}
    cursor = dict(replica.stream.cursor)
    requested = replica.backend.read_keys(replica.stream, (link.external_key,))
    assert [record.external_key for record in requested] == [link.external_key]
    assert requested[0].metadata["href"] == puts[-1][1]
    assert requested[0].remote_version == link.remote_version
    assert replica.stream.cursor == cursor
    assert replica.pull().count == 0
    assert Person.objects.filter(pk=person.pk).count() == 1
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))
    remote_href = puts[-1][1]
    replica.server.store(
        remote_href,
        replica.server.cards[remote_href][0].replace("Grace Hopper", "Grace M. Hopper"),
    )
    assert replica.pull().count == 1
    person.refresh_from_db()
    assert person.display_name == "Grace M. Hopper"
    assert RecordLink.objects.get(pk=link.pk).target_object_id == str(person.pk)
    assert Person.objects.count() == 2


def test_successful_own_write_is_applied_on_next_pull(replica: Replica) -> None:
    person, link = replica.baseline()
    person.notes = "Written here"
    person.save(update_fields=["notes"])
    assert push_stream(replica.stream, replica.backend).count == 1
    link.refresh_from_db()
    bases = link.applied_base.source_hash, canonical_json_sha256(link.applied_base.mapped_payload), link.remote_version
    local_updated_at = person.updated_at
    result = replica.pull()
    link.refresh_from_db()
    assert result.count == 0
    assert link.origin == "local"
    assert (
        link.applied_base.source_hash,
        canonical_json_sha256(link.applied_base.mapped_payload),
        link.remote_version,
    ) == bases
    person.refresh_from_db()
    assert person.updated_at == local_updated_at
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))
    assert len([request for request in replica.server.requests if request[0] == "PUT"]) == 1


def test_removing_one_line_of_a_shared_group_keeps_its_other_properties(replica: Replica) -> None:
    """A vCard group may hold several properties; only Apple's X-AB companions leave with a line."""

    replica.server.store(
        _HREF,
        _card().replace(
            "END:VCARD",
            "work.TEL;type=WORK:+14155550100\r\n"
            "work.EMAIL;type=WORK:ada@work.test\r\n"
            "item1.TEL;type=CELL:+14155552671\r\n"
            "item1.X-ABLabel:WhatsApp\r\n"
            "item2.TEL;type=HOME:+14155550199\r\n"
            "item2.X-ABLabel:Thuis\r\n"
            "END:VCARD",
        ),
    )
    person, _link = replica.baseline()
    with system_context(reason="test shared group edit"):
        for row in person.statements_for("handle").filter(handle__value__in=("+14155550100", "+14155550199")):
            row.with_actor(person.created_by).dismiss()
    assert push_stream(replica.stream, replica.backend).count == 1

    card = vobject.readOne(replica.server.cards[_HREF][0])
    assert [(line.group, line.value) for line in card.contents["email"]] == [("work", "ada@work.test")]
    assert [(line.group, line.value) for line in card.tel_list] == [("item1", "+14155552671")]
    assert {line.group: line.value for line in card.contents["x-ablabel"]} == {"item1": "WhatsApp"}
    assert push_stream(replica.stream, replica.backend).count == 0


def test_removing_a_line_takes_its_own_label_when_labels_are_equal(replica: Replica) -> None:
    """vobject compares lines without their group, so a companion leaves by its group alone."""

    replica.server.store(
        _HREF,
        _card().replace(
            "END:VCARD",
            "item1.TEL;type=CELL:+14155552671\r\n"
            "item1.X-ABLabel:Other\r\n"
            "item2.TEL;type=CELL:+14155550199\r\n"
            "item2.X-ABLabel:Other\r\n"
            "END:VCARD",
        ),
    )
    person, _link = replica.baseline()
    with system_context(reason="test equal labels"):
        for row in person.statements_for("handle").filter(handle__value="+14155550199"):
            row.with_actor(person.created_by).dismiss()
    assert push_stream(replica.stream, replica.backend).count == 1

    card = vobject.readOne(replica.server.cards[_HREF][0])
    assert [(line.group, line.value) for line in card.tel_list] == [("item1", "+14155552671")]
    assert [(line.group, line.value) for line in card.contents["x-ablabel"]] == [("item1", "Other")]


def test_contact_point_edit_rewrites_only_the_changed_lines(replica: Replica) -> None:
    """Untouched numbers and addresses keep their Apple group, label and every TYPE."""

    replica.server.store(
        _HREF,
        _card().replace(
            "END:VCARD",
            "item1.TEL;type=CELL;type=VOICE;type=pref:+14155552671\r\n"
            "item1.X-ABLabel:WhatsApp\r\n"
            "item2.TEL;type=HOME;type=FAX:+14155550100\r\n"
            "item2.X-ABLabel:Thuis\r\n"
            "item3.ADR;type=HOME:;;1 Main St;Springfield;IL;62701;US\r\n"
            "item3.X-ABADR:us\r\n"
            "item4.URL:https://example.test\r\n"
            "item4.X-ABLabel:_$!<HomePage>!$_\r\n"
            "END:VCARD",
        ),
    )
    person, _link = replica.baseline()
    with system_context(reason="test contact point edit"):
        for row in person.statements_for("handle").filter(handle__value="+14155550100"):
            row.with_actor(person.created_by).dismiss()
        handle = Handle.objects.upsert(platform="phone", value="+14155550199", created_by_id=person.created_by_id)
        person.with_actor(person.created_by).confirm_statement(aspect="handle", handle=handle, values={})
    assert push_stream(replica.stream, replica.backend).count == 1

    card = vobject.readOne(replica.server.cards[_HREF][0])
    phones = {
        line.value: (line.group, [str(item).lower() for item in line.params.get("TYPE", [])]) for line in card.tel_list
    }
    assert phones == {"+14155552671": ("item1", ["cell", "voice", "pref"]), "+14155550199": (None, [])}
    assert {line.group: line.value for line in card.contents["x-ablabel"]} == {
        "item1": "WhatsApp",
        "item4": "_$!<HomePage>!$_",
    }
    assert [(line.group, line.value) for line in card.contents["x-abadr"]] == [("item3", "us")]
    assert card.adr.group == "item3"
    assert push_stream(replica.stream, replica.backend).count == 0


def test_a_number_listed_twice_keeps_both_lines_when_another_number_changes(replica: Replica) -> None:
    """A card may repeat one number under two Apple labels; the projection holds it once."""

    replica.server.store(
        _HREF,
        _card().replace(
            "END:VCARD",
            "item1.TEL;type=CELL:+14155552671\r\nitem1.X-ABLabel:WhatsApp\r\n"
            "item2.TEL;type=CELL:+14155552671\r\nitem2.X-ABLabel:Signal\r\n"
            "END:VCARD",
        ),
    )
    person, _link = replica.baseline()
    with system_context(reason="test duplicate lines"):
        handle = Handle.objects.upsert(platform="phone", value="+14155550199", created_by_id=person.created_by_id)
        person.with_actor(person.created_by).confirm_statement(aspect="handle", handle=handle, values={})
    assert push_stream(replica.stream, replica.backend).count == 1

    card = vobject.readOne(replica.server.cards[_HREF][0])
    assert sorted((line.group or "", line.value) for line in card.tel_list) == [
        ("", "+14155550199"),
        ("item1", "+14155552671"),
        ("item2", "+14155552671"),
    ]
    assert {line.group: line.value for line in card.contents["x-ablabel"]} == {"item1": "WhatsApp", "item2": "Signal"}
    assert push_stream(replica.stream, replica.backend).count == 0


def test_a_country_the_field_cannot_resolve_stays_as_written() -> None:
    """The stored form converts each component through its field and keeps what a field refuses."""

    addresses = Person._meta.get_field("addresses").related_model.objects
    stored = addresses.as_stored(ParsedAddress(label="home", city="Springfield", country="USA"))
    assert (stored.label, stored.city, stored.country) == ("home", "Springfield", "US")
    assert addresses.as_stored(ParsedAddress(country="Atlantis")).country == "Atlantis"


def test_written_out_country_survives_an_address_edit(replica: Replica) -> None:
    """The card's "USA" is the "US" parties stores, so adding an address keeps that line."""

    replica.server.store(
        _HREF,
        _card().replace(
            "END:VCARD",
            "item3.ADR;type=HOME:;;1 Main St;Springfield;IL;62701;USA\r\nitem3.X-ABADR:us\r\nEND:VCARD",
        ),
    )
    person, _link = replica.baseline()
    assert person.addresses.get().country == "US"
    with system_context(reason="test address edit"):
        address = person.addresses.create(
            street="2 Rue Neuve", city="Paris", country="FR", created_by_id=person.created_by_id
        )
        address.statements.set(
            aspect="address",
            values={
                name: getattr(address, name) for name in address.statements.model.statement_aspects["address"].fields
            },
            asserted_by=replica.directory.owner,
        )
    assert push_stream(replica.stream, replica.backend).count == 1

    card = vobject.readOne(replica.server.cards[_HREF][0])
    assert {line.value.street: (line.group, line.value.country) for line in card.adr_list} == {
        "1 Main St": ("item3", "USA"),
        "2 Rue Neuve": (None, "FR"),
    }
    assert [(line.group, line.value) for line in card.contents["x-abadr"]] == [("item3", "us")]
    assert push_stream(replica.stream, replica.backend).count == 0


def test_deleting_one_of_two_equal_addresses_reaches_the_card(replica: Replica) -> None:
    """Addresses compare as a list, so the card keeps one line per local address."""

    line = ";;1 Main St;Springfield;IL;62701;USA"
    replica.server.store(
        _HREF,
        _card().replace(
            "END:VCARD",
            f"item3.ADR;type=HOME:{line}\r\nitem3.X-ABADR:us\r\n"
            f"item4.ADR;type=HOME:{line}\r\nitem4.X-ABADR:us\r\nEND:VCARD",
        ),
    )
    person, _link = replica.baseline()
    with system_context(reason="test equal addresses"):
        person.addresses.order_by("pk").last().trash()
    assert push_stream(replica.stream, replica.backend).count == 1

    card = vobject.readOne(replica.server.cards[_HREF][0])
    assert [line.group for line in card.adr_list] == ["item3"]
    assert [(line.group, line.value) for line in card.contents["x-abadr"]] == [("item3", "us")]
    assert push_stream(replica.stream, replica.backend).count == 0
    assert replica.pull().count == 0
    assert person.addresses.canonical().count() == 1


def test_nameless_card_stays_nameless_across_a_local_edit(replica: Replica) -> None:
    replica.server.store(_HREF, "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:ada\r\nTEL:+14155552671\r\nEND:VCARD\r\n")
    person, link = replica.baseline()
    assert person.display_name == Person.PLACEHOLDER_NAME
    assert canonical_json_sha256(link.applied_base.mapped_payload) == canonical_json_sha256(
        contact_projection(Party.objects.project_contact(person))
    )
    assert push_stream(replica.stream, replica.backend).count == 0

    person.notes = "Local edit"
    person.save(update_fields=["notes"])
    assert push_stream(replica.stream, replica.backend).count == 1

    raw = replica.server.cards[_HREF][0]
    card = vobject.readOne(raw)
    assert card.fn.value == ""
    assert Person.PLACEHOLDER_NAME not in raw
    assert card.note.value == "Local edit"


def test_contact_projection_is_deterministic_and_declares_exact_bridge_fields() -> None:
    first = ParsedCard(
        uid="one",
        href="https://dav.example/first.vcf",
        etag='"v1"',
        display_name="Ada",
        emails=(("z@example.test", "work", False), ("a@example.test", "home", True)),
        addresses=(ParsedAddress(street="Second"), ParsedAddress(street="First")),
        birthday=date(1815, 12, 10),
        anniversary=date(1835, 1, 1),
        photo=ParsedPhoto(data=b"ABC", mime="image/png"),
        raw_vcard="unmapped wire fields",
    )
    reordered = replace(
        first,
        uid="other",
        href="https://dav.example/other.vcf",
        etag='"v2"',
        raw_vcard="different bytes",
        emails=tuple(reversed(first.emails)),
        addresses=tuple(reversed(first.addresses)),
    )
    projection = contact_projection(first)
    assert set(CONTACT_FIELDS) == set(projection) == _DECLARED_FIELDS
    assert projection["birthday"] == "1815-12-10"
    assert projection["anniversary"] == "1835-01-01"
    assert projection["photo"] == {"hash": hashlib.sha256(b"ABC").hexdigest(), "mime": "image/png"}
    assert projection == contact_projection(reordered)
    assert projection == contact_projection(contact_from_projection(projection))
    assert canonical_json_sha256(projection) == canonical_json_sha256(contact_projection(reordered))


def test_bounded_baseline_commits_each_identity_and_replays_concurrent_edit(replica: Replica) -> None:
    """Pending hrefs keep the initial token until every baseline page commits."""

    grace_href = f"{_BOOK}grace.vcf"
    replica.server.store(grace_href, _card(uid="grace", name="Grace Hopper"))
    baseline_token = replica.server.token
    first = advance_stream(replica.stream, replica.backend, page_bound=1)
    assert first.count == 1
    assert not first.exhausted
    assert first.stream.cursor["sync_token"] == ""
    assert first.stream.cursor["next_token"] == baseline_token
    assert len(first.stream.cursor["pending"]) == 1
    ada = RecordLink.objects.get(stream=replica.stream, external_key="ada").target
    ada_link = RecordLink.objects.get(stream=first.stream, external_key="ada")

    replica.server.store(_HREF, _card(notes="Edited during the baseline"))
    second = advance_stream(first.stream, replica.backend, page_bound=1)
    assert second.count == 1
    assert second.exhausted
    assert second.stream.cursor == {"sync_token": baseline_token}
    assert set(RecordLink.objects.filter(stream=second.stream).values_list("external_key", flat=True)) == {
        "ada",
        "grace",
    }
    assert Person.objects.count() == 2

    delta = advance_stream(second.stream, replica.backend, page_bound=1)
    ada.refresh_from_db()
    assert delta.count == 1
    assert delta.exhausted
    assert ada.notes == "Edited during the baseline"
    assert RecordLink.objects.get(stream=delta.stream, external_key="ada").pk == ada_link.pk
    assert delta.stream.cursor == {"sync_token": replica.server.token}
    assert Person.objects.count() == 2


def test_malformed_vcard_is_quarantined_while_later_contact_commits(replica: Replica) -> None:
    """A record-local parse failure does not discard healthy records in its page."""

    replica.server.store(_HREF, "This is not a vCard")
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper"))
    result = replica.pull()
    assert result.exhausted
    assert result.count == 1
    assert result.failure_ids
    failure = next((row for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)))
    assert failure.kind == SyncFailureKind.SEMANTIC
    assert failure.source_hash
    assert RecordLink.objects.get(pk=failure.link_pk).status == LinkStatus.FAILED
    assert list(
        RecordLink.objects.filter(stream=replica.stream, target_object_id__isnull=False).values_list(
            "external_key", flat=True
        )
    ) == ["grace"]
    assert RecordLink.objects.get(stream=replica.stream, external_key="grace").status == LinkStatus.CURRENT
    assert replica.stream.cursor == {"sync_token": replica.server.token}


def test_corrected_first_seen_vcard_reuses_its_quarantined_identity(replica: Replica) -> None:
    """A newly readable UID cannot strand the original href-keyed quarantine."""

    replica.server.store(_HREF, "This is not a vCard")
    assert replica.pull().failure_ids
    link = RecordLink.objects.get(stream=replica.stream)
    failure = next((row for row in RecordLink.objects.get(pk=link.pk).failures(open_only=False)))
    replica.server.store(_HREF, _card())
    assert replica.pull().count == 1
    link.refresh_from_db()

    failure = failure_state(failure)
    assert RecordLink.objects.filter(stream=replica.stream).count() == 1
    assert str(Person.objects.get().pk) == link.target_object_id
    assert link.external_key == _HREF
    assert link.status == LinkStatus.CURRENT
    assert failure.status == SyncFailureStatus.RESOLVED


def test_conditional_put_preserves_unmapped_vcard_extensions_and_departments(replica: Replica) -> None:
    """Editing a mapped note preserves the original X property and trailing ORG units."""

    raw = _card().replace(
        "END:VCARD",
        "ORG:Analytical Engines;Research;Prototype\r\nX-ACME-CODE:legacy-value\r\nEND:VCARD",
    )
    replica.server.store(_HREF, raw)
    person, link = replica.baseline()
    prior_version = link.remote_version
    person.notes = "Changed locally"
    person.save(update_fields=["notes"])
    assert push_stream(replica.stream, replica.backend).count == 1

    written = vobject.readOne(replica.server.cards[_HREF][0])
    assert written.note.value == "Changed locally"
    assert written.org.value == ["Analytical Engines", "Research", "Prototype"]
    assert written.contents["x-acme-code"][0].value == "legacy-value"
    put = next(request for request in replica.server.requests if request[0] == "PUT")
    assert put[2]["if-match"] == prior_version
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))


def test_push_preview_lists_what_a_push_writes_and_writes_nothing(replica: Replica) -> None:
    """The preview names the edited card and the new local contact; only the push sends them."""

    person, _link = replica.baseline()
    assert preview_push(replica.stream, replica.backend).writes == ()
    person.notes = "Changed locally"
    person.save(update_fields=["notes"])
    with system_context(reason="test new local contact"):
        grace = Person.objects.create(display_name="Grace Hopper", created_by_id=person.created_by_id)
    replica.enroll(grace)
    replica.server.requests.clear()

    preview = preview_push(replica.stream, replica.backend)
    assert set(preview.writes) == {"ada", f"angee-{grace.pk}"}
    assert preview.held == ()
    assert RecordLink.objects.filter(stream=replica.stream).count() == 2
    assert not replica.server.requests

    assert push_stream(replica.stream, replica.backend).count == 2
    assert preview_push(replica.stream, replica.backend).writes == ()


def test_propagated_local_delete_round_trip_keeps_local_tombstone(replica: Replica) -> None:
    """The server's echo of our DELETE cannot resurrect a link or repeat a write."""

    person, link = replica.baseline()
    replica.stream.config = {**replica.stream.config, "local_delete": "propagate"}
    replica.stream.save(update_fields=["config"])
    person.trash()
    assert push_stream(replica.stream, replica.backend).count == 1
    link.refresh_from_db()
    assert (link.status, link.origin) == (LinkStatus.TOMBSTONE, "local")
    assert _HREF not in replica.server.cards
    assert len([request for request in replica.server.requests if request[0] == "DELETE"]) == 1

    replica.server.requests.clear()
    result = replica.pull()
    assert result.count == 0
    assert push_stream(replica.stream, replica.backend).count == 0
    link.refresh_from_db()
    assert (link.status, link.origin) == (LinkStatus.TOMBSTONE, "local")
    assert link.tombstoned_at is not None
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))
    assert not Party.objects.canonical().exists()
    assert not [request for request in replica.server.requests if request[0] in {"PUT", "DELETE"}]


def test_remote_xml_rejects_entity_expansion_before_parsing_resources() -> None:
    payload = (
        b'<!DOCTYPE multistatus [<!ENTITY seed "expanded">'
        b'<!ENTITY repeated "&seed;&seed;&seed;&seed;">]>'
        b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>&repeated;</d:href></d:response></d:multistatus>'
    )
    with pytest.raises(ElementTree.ParseError, match="document type"):
        _xml(payload)


@pytest.mark.parametrize("padding_bytes", [0, 128 * 1024])
def test_remote_xml_parses_normal_multistatus(padding_bytes: int) -> None:
    payload = (
        b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>/contacts/ada.vcf</d:href>'
        b"</d:response>" + b" " * padding_bytes + b"<d:sync-token>opaque-token</d:sync-token></d:multistatus>"
    )
    root = _xml(payload)
    assert root.tag == "{DAV:}multistatus"
    assert root.findtext("d:response/d:href", namespaces=_NAMESPACES) == "/contacts/ada.vcf"
    assert root.findtext("d:sync-token", namespaces=_NAMESPACES) == "opaque-token"


@pytest.mark.parametrize("prefix_bytes", [0, 64 * 1024 - 8])
def test_remote_xml_stops_feeding_at_document_type_refusal(
    monkeypatch: pytest.MonkeyPatch,
    prefix_bytes: int,
) -> None:
    """Count real Expat feeds, including a declaration crossing a feed boundary."""

    parser_factory = ElementTree.XMLParser
    fed_sizes: list[int] = []
    closed = False

    class CountingParser:
        def __init__(self, **kwargs: Any) -> None:
            self.parser = parser_factory(**kwargs)

        def feed(self, data: bytes) -> None:
            fed_sizes.append(len(data))
            self.parser.feed(data)

        def close(self) -> ElementTree.Element:
            nonlocal closed
            closed = True
            return self.parser.close()

    monkeypatch.setattr(carddav_backend.ElementTree, "XMLParser", CountingParser)
    payload = (
        b" " * prefix_bytes
        + b'<!DOCTYPE multistatus [<!ENTITY value "expanded">]>'
        + b'<d:multistatus xmlns:d="DAV:">'
        + b"&value;" * (128 * 1024)
        + b"</d:multistatus>"
    )
    with pytest.raises(ElementTree.ParseError, match="document type"):
        _xml(payload)
    assert fed_sizes == [64 * 1024] * (1 if prefix_bytes == 0 else 2)
    assert sum(fed_sizes) < len(payload)
    assert not closed


@pytest.mark.parametrize(
    "declaration",
    [
        "<!DOCTYPE multistatus>",
        '<!DOCTYPE multistatus [<!ENTITY value "expanded">]>',
        '<!DOCTYPE multistatus [<!ENTITY value SYSTEM "file:///etc/passwd">]>',
        '<!DOCTYPE multistatus SYSTEM "https://dav.example/external.dtd">',
    ],
    ids=["doctype", "internal-entity", "external-entity", "external-dtd"],
)
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be"])
def test_remote_xml_refuses_document_types(declaration: str, encoding: str) -> None:
    payload = f'{declaration}<d:multistatus xmlns:d="DAV:"/>'.encode(encoding)
    with pytest.raises(ElementTree.ParseError, match="document type"):
        _xml(payload)


@pytest.mark.parametrize("status", [207, 403])
def test_refused_xml_preserves_committed_sync_state(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    person, link = replica.baseline()
    cursor = dict(replica.stream.cursor)
    generation = replica.stream.generation
    revisions = applied_history().filter(id=link.pk).count()
    payload = b'<!DOCTYPE error><d:error xmlns:d="DAV:"><d:valid-sync-token/></d:error>'
    monkeypatch.setattr(replica.server, "handle_request", lambda request: httpx2.Response(status, content=payload))

    with pytest.raises(ElementTree.ParseError if status == 207 else CardDavError):
        replica.pull()

    replica.stream.refresh_from_db()
    person.refresh_from_db()
    assert replica.stream.cursor == cursor
    assert replica.stream.generation == generation
    assert person.notes == "Original"
    assert applied_history().filter(id=link.pk).count() == revisions


@pytest.mark.parametrize("declared_length", [False, True])
def test_oversized_dav_response_preserves_committed_sync_state(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
    declared_length: bool,
) -> None:
    person, link = replica.baseline()
    cursor = dict(replica.stream.cursor)
    revisions = applied_history().filter(id=link.pk).count()
    reads = 0
    closed = False

    class OversizedStream(httpx2.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            nonlocal reads
            for _ in range(_DAV_RESPONSE_CAP // 65536 + 2):
                reads += 1
                yield b" " * 65536

        def close(self) -> None:
            nonlocal closed
            closed = True

    headers = {"Content-Length": str(_DAV_RESPONSE_CAP + 1)} if declared_length else {}
    monkeypatch.setattr(
        replica.server,
        "handle_request",
        lambda request: httpx2.Response(207, headers=headers, stream=OversizedStream()),
    )
    with pytest.raises(CardDavError, match="oversized response") as refused:
        replica.pull()

    assert isinstance(refused.value.__cause__, ResponseTooLargeError)
    assert not refused.value.transient
    assert reads == (0 if declared_length else _DAV_RESPONSE_CAP // 65536 + 1)
    assert closed
    replica.stream.refresh_from_db()
    person.refresh_from_db()
    assert replica.stream.cursor == cursor
    assert person.notes == "Original"
    assert applied_history().filter(id=link.pk).count() == revisions
    replica.directory.record_sync_error(refused.value, now=timezone.now())
    assert replica.directory.sync_error == "CardDAV returned an oversized response."


def test_discovery_falls_back_after_oversized_principal_response(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_request = replica.server.handle_request
    requested_urls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested_urls.append(str(request.url))
        if str(request.url) == _BASE:
            return httpx2.Response(207, headers={"Content-Length": str(_DAV_RESPONSE_CAP + 1)})
        return original_request(request)

    monkeypatch.setattr(replica.server, "handle_request", handler)
    assert [book.key for book in replica.backend.discover()] == [_BOOK]
    assert requested_urls[:2] == [_BASE, f"{_BASE}.well-known/carddav"]


def test_oversized_multiget_splits_until_every_card_fits_and_advances_sync(
    replica: Replica,
) -> None:
    replica.backend.response_cap = 4096
    replica.server.store(_HREF, _card(notes="x" * 3000))
    for uid in ("grace", "katherine", "linus"):
        replica.server.store(f"{_BOOK}{uid}.vcf", _card(uid=uid, name=uid, notes="x" * 3000))
    replica.server.requests.clear()

    result = replica.pull()

    assert result.count == 4 and result.exhausted
    assert Person.objects.count() == contact_applications().count() == 4
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))
    assert replica.stream.cursor == {"sync_token": replica.server.token}
    batches = [
        len(ElementTree.fromstring(body).findall("d:href", _NAMESPACES))
        for method, _, _, body in replica.server.requests
        if method == "REPORT" and "multiget" in body
    ]
    assert batches == [4, 2, 1, 1, 2, 1, 1]
    assert replica.pull().count == 0


@pytest.mark.parametrize("existing", [False, True])
def test_oversized_single_card_is_quarantined_while_healthy_card_and_cursor_commit(
    replica: Replica,
    existing: bool,
) -> None:
    previous_person = replica.baseline()[0] if existing else None
    replica.backend.response_cap = 4096
    replica.server.store(_HREF, _card(notes="x" * 5000))
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper"))

    result = replica.pull()

    assert result.count == 1 and result.exhausted
    assert result.failure_ids
    assert RecordLink.objects.get(stream=replica.stream, external_key="grace").target.display_name == "Grace Hopper"
    failure = next((row for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)))
    link = RecordLink.objects.get(pk=failure.link_pk)
    assert link.status == LinkStatus.FAILED
    assert link.metadata["href"] == _HREF
    assert failure.kind == SyncFailureKind.SEMANTIC
    assert failure.code == "vcard_response_too_large"
    assert failure.source_hash
    assert replica.stream.cursor == {"sync_token": replica.server.token}
    if previous_person is not None:
        previous_person.refresh_from_db()
        assert previous_person.notes == "Original"
    else:
        assert link.target_object_id is None

    [record] = replica.backend.read_keys(replica.stream, [link.external_key])
    assert record.external_key == link.external_key
    assert record.source_payload == {"href": _HREF, "error": "vcard_response_too_large"}
    assert record.source_hash == failure.source_hash
    assert replica.pull().count == 0

    replica.server.store(_HREF, _card(notes="Now fits"))
    assert replica.pull().count == 1
    link.refresh_from_db()

    failure = failure_state(failure)
    assert link.status == LinkStatus.CURRENT
    assert failure.status == SyncFailureStatus.RESOLVED
    assert Person.objects.get(pk=link.target_object_id).notes == "Now fits"
    assert Person.objects.count() == 2
    assert replica.stream.cursor == {"sync_token": replica.server.token}


@pytest.mark.parametrize("operation", ["baseline", "reconcile"])
def test_oversized_listing_fails_explicitly_without_advancing_or_marking_absences(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    person, link = replica.baseline()
    if operation == "baseline":
        replica.stream = SyncStream.objects.bump_generation(replica.stream)
    else:
        assert reconcile_stream(replica.stream, replica.backend, page_bound=1) == 0
        replica.stream.refresh_from_db()
        assert replica.stream.reconcile_state["after"]
    cursor = dict(replica.stream.cursor)
    checkpoint = dict(replica.stream.reconcile_state)
    generation = replica.stream.generation
    original_request = replica.server.handle_request
    listing_requests = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal listing_requests
        if request.method == "PROPFIND" and str(request.url) == _BOOK and request.headers["depth"] == "1":
            listing_requests += 1
            return httpx2.Response(207, headers={"Content-Length": str(_DAV_RESPONSE_CAP + 1)})
        return original_request(request)

    monkeypatch.setattr(replica.server, "handle_request", handler)
    with pytest.raises(CardDavError, match="listing.*use smaller address books") as refused:
        if operation == "baseline":
            replica.pull()
        else:
            reconcile_stream(replica.stream, replica.backend)
    assert listing_requests == 1
    replica.stream.refresh_from_db()
    link.refresh_from_db()
    person.refresh_from_db()
    assert replica.stream.cursor == cursor
    assert replica.stream.reconcile_state == checkpoint
    assert replica.stream.generation == generation
    assert link.status == LinkStatus.CURRENT
    assert person.notes == "Original"
    replica.directory.record_sync_error(refused.value, now=timezone.now())
    assert replica.directory.sync_error == str(refused.value)


@pytest.mark.parametrize("uri", ["http://127.0.0.1/avatar.png", "https://photos.example/avatar.png"])
def test_photo_uri_outside_collection_origin_is_refused(replica: Replica, uri: str) -> None:
    replica.server.store(_HREF, _card().replace("END:VCARD", f"PHOTO;VALUE=URI:{uri}\r\nEND:VCARD"))
    with pytest.raises(CardDavError):
        replica.pull()
    assert not [request for request in replica.server.requests if request[0] == "GET"]
    assert not Person.objects.exists()
    replica.stream.refresh_from_db()
    assert replica.stream.cursor == {}


def test_same_origin_private_photo_is_refused_by_pinned_client(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator-selected private DAV access must not authorize private photo reads."""

    def unexpected_socket(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        pytest.fail("A private photo address must be rejected before opening a socket")

    monkeypatch.setattr(httpcore2.SyncBackend, "connect_tcp", unexpected_socket)
    monkeypatch.setattr(
        "angee.integrate.http.resolved_addresses", lambda host, port: (ipaddress.ip_address("127.0.0.1"),)
    )
    contact = ParsedContact(photo=ParsedPhoto(uri="http://private.example/avatar.png", mime="image/png"))
    with real_network(), pytest.raises(CardDavError) as rejected:
        replica.backend._resolve_photo(contact, collection="http://private.example/book/")
    assert isinstance(rejected.value.__cause__, ValidationError)


def test_photo_download_uses_storages_image_cap_and_disallows_private_addresses(
    replica: Replica, settings: Any
) -> None:
    uri = f"{_BASE}avatar.png"
    replica.server.photos[uri] = b"ABC"
    contact = ParsedContact(photo=ParsedPhoto(uri=uri, mime="image/png"))
    resolved = replica.backend._resolve_photo(contact, collection=_BOOK)
    assert resolved.photo is not None
    assert resolved.photo.data == b"ABC"
    assert [request[1] for request in replica.server.requests if request[0] == "GET"] == [uri]
    assert replica.server.private_access[-1] is False

    settings.ANGEE_STORAGE_IMAGE_MAX_BYTES = 2
    with pytest.raises(UploadTooLarge):
        replica.backend._resolve_photo(contact, collection=_BOOK)


def test_extract_prestores_avatar_and_apply_and_local_scan_do_no_storage_io(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The storage-owner double observes intake before apply; only hashes enter revisions."""

    backend = Backend.objects.create(slug="avatar-double", label="Avatar double", backend_class="local")
    images = Drive.objects.create(backend=backend, slug=settings.ANGEE_STORAGE_IMAGE_DRIVE, name="Images")
    mime = MimeType.objects.create(mime_type="image/png", category="image", label="PNG")
    encoded = base64.b64encode(PNG_BYTES).decode()
    digest = hashlib.sha256(PNG_BYTES).hexdigest()
    phases: list[str] = []

    def ingest_bytes(
        content: bytes,
        *,
        filename: str,
        owner_id: Any = None,
        **kwargs: Any,
    ) -> Any:
        del kwargs
        assert not connection.in_atomic_block
        assert content == PNG_BYTES
        phases.append("extract")
        return File.objects.get_or_create(
            drive=images,
            content_hash=hashlib.sha256(content).hexdigest(),
            defaults={
                "filename": filename,
                "size_bytes": len(content),
                "mime_type": mime,
                "storage_path": f"avatars/{digest}",
                "upload_state": UploadState.READY,
                "created_by_id": owner_id,
            },
        )

    def unexpected_open(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        pytest.fail("Apply and local comparison must not open avatar storage")

    original_apply = replica.backend.apply_record

    def apply_after_intake(stream: Any, record: Any) -> Any:
        assert connection.in_atomic_block
        assert phases == ["extract"]
        assert File.objects.get(content_hash=digest).upload_state == UploadState.READY
        assert record.source_payload["contact"]["photo"] == {"hash": digest, "mime": "image/png"}
        phases.append("apply")
        return original_apply(stream, record)

    monkeypatch.setattr(Drive.objects, "image_drive", lambda: images)
    monkeypatch.setattr(File.objects, "ingest_bytes", ingest_bytes)
    monkeypatch.setattr(File, "open_stream", unexpected_open)
    monkeypatch.setattr(replica.backend, "apply_record", apply_after_intake)
    replica.server.store(_HREF, _card().replace("END:VCARD", f"PHOTO;ENCODING=b;TYPE=PNG:{encoded}\r\nEND:VCARD"))
    person, link = replica.baseline()
    stored = File.objects.get(content_hash=digest)
    assert phases == ["extract", "apply"]
    assert person.avatar_id == stored.pk
    assert tuple(replica.backend.local_changes(replica.stream)) == ()
    assert phases == ["extract", "apply"]
    revisions = list(applied_history().filter(id=link.pk))
    assert revisions
    for revision in revisions:
        assert revision.source_payload["contact"]["photo"] == {"hash": digest, "mime": "image/png"}
        assert revision.mapped_payload["photo"] == {"hash": digest, "mime": "image/png"}
        assert encoded not in json.dumps(revision.source_payload)
        assert encoded not in json.dumps(revision.mapped_payload)


@pytest.mark.parametrize("page_bound", [1, 100])
def test_duplicate_uid_quarantines_one_resource_and_commits_the_rest(replica: Replica, page_bound: int) -> None:
    duplicate_href = f"{_BOOK}duplicate.vcf"
    replica.server.store(duplicate_href, _card(uid="ada", name="Impostor"))
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper"))
    landed = 0
    for _ in range(3):
        result = advance_stream(replica.stream, replica.backend, page_bound=page_bound)
        replica.stream = result.stream
        landed += result.count
        if result.exhausted:
            break
    assert result.exhausted
    assert landed == 2
    assert set(
        RecordLink.objects.filter(stream=replica.stream, target_object_id__isnull=False).values_list(
            "external_key", flat=True
        )
    ) == {"ada", "grace"}
    failure = next((row for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)))
    link = RecordLink.objects.get(pk=failure.link_pk)
    assert failure.kind == SyncFailureKind.SEMANTIC
    assert link.status == LinkStatus.FAILED
    assert link.external_key == link.metadata["href"] == duplicate_href
    assert replica.stream.cursor == {"sync_token": replica.server.token}


@pytest.mark.parametrize("photo", ["inline_script", "fetched_oversized"])
def test_a_card_whose_photo_storage_refuses_waits_in_quarantine_and_the_rest_land(
    replica: Replica, settings: Any, photo: str
) -> None:
    """Inline or fetched, syncing it without the photo would let a later write-back strip the photo from the card."""

    if photo == "inline_script":
        script = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>').decode()
        line = f"PHOTO;ENCODING=b;TYPE=SVG:{script}"
    else:
        uri = f"{_BASE}avatar.png"
        replica.server.photos[uri] = PNG_BYTES
        settings.ANGEE_STORAGE_IMAGE_MAX_BYTES = len(PNG_BYTES) - 1
        line = f"PHOTO;VALUE=URI:{uri}"
    replica.server.store(_HREF, _card().replace("END:VCARD", f"{line}\r\nEND:VCARD"))
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper"))

    result = replica.pull()

    targeted = RecordLink.objects.filter(stream=replica.stream).exclude(target_object_id=None)
    assert set(targeted.values_list("external_key", flat=True)) == {"grace"}
    assert len(result.failure_ids) == 1
    retained = {row.id: row for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)}
    failure = retained[result.failure_ids[0]]
    assert (failure.kind, failure.code) == (SyncFailureKind.SEMANTIC, "unsupported_photo")
    assert not File.objects.exists()


def test_a_photo_storage_cannot_take_yet_fails_the_page_so_it_retries(replica: Replica) -> None:
    """No default drive to provision the image drive beside is a transient state, not a card to set aside."""

    photo = base64.b64encode(PNG_BYTES).decode()
    replica.server.store(_HREF, _card().replace("END:VCARD", f"PHOTO;ENCODING=b;TYPE=PNG:{photo}\r\nEND:VCARD"))
    with pytest.raises(UploadTargetNotFound):
        replica.pull()
    assert not Person.objects.exists()
    replica.stream.refresh_from_db()
    assert replica.stream.cursor == {}


@pytest.mark.parametrize(("refusal", "code"), [("oversized", "unsupported_photo"), ("unverified", "photo_unavailable")])
def test_write_back_refuses_an_avatar_the_image_rule_refuses_and_writes_nothing(
    replica: Replica, settings: Any, monkeypatch: pytest.MonkeyPatch, refusal: str, code: str
) -> None:
    """An avatar the image rule refuses, or whose bytes no longer verify, is a remote rejection, never a PUT."""

    person, link = replica.baseline()
    backend = Backend.objects.create(slug="legacy", label="Legacy", backend_class="local")
    assets = Drive.objects.create(backend=backend, slug="assets", name="Assets")
    legacy = File.objects.create(
        drive=assets,
        content_hash=hashlib.sha256(PNG_BYTES).hexdigest(),
        filename="old.png",
        size_bytes=len(PNG_BYTES),
        mime_type=MimeType.objects.create(mime_type="image/png", category="image", label="PNG"),
        storage_path="assets/old.png",
        upload_state=UploadState.READY,
    )
    if refusal == "oversized":
        settings.ANGEE_STORAGE_IMAGE_MAX_BYTES = len(PNG_BYTES) - 1
    else:

        def unverified(*_args: Any, **_kwargs: Any) -> bytes:
            raise ValidationError("The stored bytes do not match the file identity.")

        monkeypatch.setattr(File, "read_verified", unverified)
    person.avatar = legacy
    person.save(update_fields=["avatar"])

    result = push_stream(replica.stream, replica.backend)

    failure = next(iter(RecordLink.objects.get(pk=link.pk).failures(open_only=False)))
    assert result.count == 0
    assert (failure.kind, failure.code) == (SyncFailureKind.REMOTE_REJECTED, code)
    assert not [request for request in replica.server.requests if request[0] == "PUT"]


def test_uidless_cards_with_same_name_use_distinct_resource_hrefs(replica: Replica) -> None:
    other_href = f"{_BOOK}other.vcf"
    raw = _card().replace("UID:ada\r\n", "")
    replica.server.store(_HREF, raw)
    replica.server.store(other_href, raw)
    result = replica.pull()
    assert result.count == 2
    assert not result.failure_ids
    assert set(
        RecordLink.objects.filter(stream=replica.stream, target_object_id__isnull=False).values_list(
            "external_key", flat=True
        )
    ) == {_HREF, other_href}
    assert set(contact_links().values_list("external_key", flat=True)) == {_HREF, other_href}


@pytest.mark.parametrize("sweep", [False, True])
def test_uid_matching_uidless_resource_href_quarantines_without_rebinding_owner(replica: Replica, sweep: bool) -> None:
    collision_href = f"{_BOOK}duplicate.vcf"
    replica.server.store(_HREF, _card(uid=collision_href))
    assert replica.pull().count == 1
    original = RecordLink.objects.get(stream=replica.stream, external_key=collision_href).target
    owner = RecordLink.objects.get(stream=replica.stream, external_key=collision_href)
    bases = (
        owner.applied_base.source_hash,
        canonical_json_sha256(owner.applied_base.mapped_payload),
        owner.remote_version,
    )
    old_cursor = dict(replica.stream.cursor)
    replica.server.store(collision_href, _card(name="Impostor").replace("UID:ada\r\n", ""))
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper"))

    if sweep:
        assert replica.reconcile(page_bound=1) == 0
    else:
        result = replica.pull()
        assert result.exhausted
        assert result.count == 1
    failure = next((row for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)))
    refused = RecordLink.objects.get(pk=failure.link_pk)
    assert failure.kind == SyncFailureKind.SEMANTIC
    assert refused.status == LinkStatus.FAILED
    assert refused.metadata["href"] == collision_href
    assert refused.external_key != owner.external_key
    assert refused.target_object_id is None
    owner.refresh_from_db()
    original.refresh_from_db()
    assert owner.metadata["href"] == _HREF
    assert owner.target_object_id == str(original.pk)
    assert (
        owner.applied_base.source_hash,
        canonical_json_sha256(owner.applied_base.mapped_payload),
        owner.remote_version,
    ) == bases
    assert original.display_name == "Ada Lovelace"
    assert set(Person.objects.values_list("display_name", flat=True)) == {"Ada Lovelace", "Grace Hopper"}
    assert replica.stream.cursor == (old_cursor if sweep else {"sync_token": replica.server.token})


def test_due_read_keys_redrives_only_discrepant_hrefs_without_advancing_cursor(replica: Replica) -> None:
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper"))
    assert replica.pull().count == 2
    replica.server.store(_HREF, "Not a vCard")
    assert replica.pull().failure_ids
    failure = next((row for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)))
    link = RecordLink.objects.get(pk=failure.link_pk)
    assert link.external_key == "ada"
    replica.server.store(_HREF, _card(notes="Fixed without a baseline"))
    for failure_row in [
        row
        for row in SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False)
        if row.id == failure.pk
    ]:
        failure_state(failure_row, retry_at=timezone.now() - timedelta(seconds=1))
    old_cursor = dict(replica.stream.cursor)
    old_generation, old_advanced_at = replica.stream.generation, replica.stream.last_advanced_at
    replica.server.requests.clear()

    replica.stream = begin_stream_cycle(replica.stream, replica.backend)

    failure = failure_state(failure)
    link.refresh_from_db()
    assert failure.status == SyncFailureStatus.RESOLVED
    assert link.status == LinkStatus.CURRENT
    assert RecordLink.objects.get(stream=replica.stream, external_key="ada").target.notes == "Fixed without a baseline"
    assert replica.stream.cursor == old_cursor
    assert replica.stream.generation == old_generation
    assert replica.stream.last_advanced_at == old_advanced_at
    assert not replica.stream.resync_required
    assert len(replica.server.requests) == 1
    method, collection, _, body = replica.server.requests[0]
    assert (method, collection) == ("REPORT", _BOOK)
    report = ElementTree.fromstring(body)
    assert report.tag == "{urn:ietf:params:xml:ns:carddav}addressbook-multiget"
    assert [item.text for item in report.findall("d:href", _NAMESPACES)] == [_HREF]


@pytest.mark.parametrize("linked", [False, True])
def test_read_keys_returns_tombstone_for_missing_unbound_href(replica: Replica, linked: bool) -> None:
    missing_href = f"{_BOOK}missing.vcf"
    if linked:
        RecordLink.objects.observe(replica.stream, missing_href)

    records = replica.backend.read_keys(replica.stream, [missing_href])

    assert len(records) == 1
    assert records[0].external_key == missing_href
    assert records[0].tombstone
    assert records[0].metadata["href"] == missing_href
    assert contact_links().exists() is linked


def test_enumeration_sweep_reads_present_href_and_marks_vanished_unavailable(replica: Replica) -> None:
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper"))
    assert replica.pull().count == 2
    person = RecordLink.objects.get(stream=replica.stream, external_key="ada").target
    replica.server.remove(_HREF)
    old_cursor = dict(replica.stream.cursor)
    replica.server.requests.clear()
    assert replica.stream.reconcile_interval == timedelta(days=1)

    assert replica.reconcile() == 1

    link = RecordLink.objects.get(stream=replica.stream, external_key="ada")
    assert (link.status, link.absence_count, link.tombstoned_at) == (LinkStatus.UNAVAILABLE, 1, None)
    assert RecordLink.objects.get(stream=replica.stream, external_key="grace").status == LinkStatus.CURRENT
    assert Person.objects.filter(pk=person.pk).exists()
    replica.stream.refresh_from_db()
    assert replica.stream.cursor == old_cursor
    assert len(replica.server.requests) == 3
    for index in (0, 2):
        method, collection, headers, body = replica.server.requests[index]
        assert (method, collection, headers["depth"]) == ("PROPFIND", _BOOK, "1")
        assert ElementTree.fromstring(body).find(".//d:getetag", _NAMESPACES) is not None
    method, collection, _, body = replica.server.requests[1]
    assert (method, collection) == ("REPORT", _BOOK)
    report = ElementTree.fromstring(body)
    assert report.tag == "{urn:ietf:params:xml:ns:carddav}addressbook-multiget"
    assert [item.text for item in report.findall("d:href", _NAMESPACES)] == [f"{_BOOK}grace.vcf"]


def test_enumeration_sweep_imports_unlinked_contact_once_across_later_delta(replica: Replica) -> None:
    replica.baseline()
    old_cursor = dict(replica.stream.cursor)
    href = f"{_BOOK}grace.vcf"
    replica.server.store(href, _card(uid="grace", name="Grace Hopper"))
    assert not RecordLink.objects.filter(stream=replica.stream, metadata__href=href).exists()

    assert replica.reconcile(page_bound=1) == 0

    link = RecordLink.objects.get(stream=replica.stream, metadata__href=href)
    person = Person.objects.get(pk=link.target_object_id)
    assert person.display_name == "Grace Hopper"
    assert link.metadata["uid"] == "grace"
    assert link.status == LinkStatus.CURRENT
    assert link.applied_base.source_hash and canonical_json_sha256(link.applied_base.mapped_payload)
    assert replica.stream.cursor == old_cursor
    assert applied_history().filter(id=link.pk).count() == 1
    assert replica.pull().count == 0
    link.refresh_from_db()
    assert link.target_object_id == str(person.pk)
    assert Person.objects.count() == contact_links().count() == contact_applications().count() == 2
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))


@pytest.mark.parametrize("filename", ["0-ada.vcf", "z-ada.vcf"])
def test_sweep_imported_identity_survives_remote_href_relocation(replica: Replica, filename: str) -> None:
    assert replica.reconcile() == 0
    link = RecordLink.objects.get(stream=replica.stream, metadata__href=_HREF)
    person = Person.objects.get(pk=link.target_object_id)
    assert link.external_key == _HREF
    assert replica.pull().count == 0
    moved_href = f"{_BOOK}{filename}"
    replica.server.remove(_HREF)
    replica.server.store(moved_href, _card())

    result = replica.pull()

    assert result.exhausted
    assert not result.failure_ids
    link.refresh_from_db()
    assert link.external_key == _HREF
    assert link.target_object_id == str(person.pk)
    assert link.metadata["href"] == moved_href
    assert link.metadata["uid"] == "ada"
    assert link.status == LinkStatus.CURRENT
    assert Person.objects.count() == contact_links().count() == 1
    assert replica.stream.cursor == {"sync_token": replica.server.token}
    remote_version = replica.server.cards[moved_href][1]
    person.notes = "Edited after relocation"
    person.save(update_fields=["notes"])
    replica.server.requests.clear()

    assert push_stream(replica.stream, replica.backend).count == 1

    puts = [request for request in replica.server.requests if request[0] == "PUT"]
    assert len(puts) == 1
    assert puts[0][1] == moved_href
    assert puts[0][2]["if-match"] == remote_version
    assert vobject.readOne(replica.server.cards[moved_href][0]).uid.value == "ada"
    link.refresh_from_db()
    assert link.remote_version == replica.server.cards[moved_href][1]
    assert Person.objects.count() == contact_links().count() == 1


def test_enumeration_sweep_resumes_checkpoint_after_apply_crash(
    replica: Replica, monkeypatch: pytest.MonkeyPatch
) -> None:
    second_href, unseen_href = f"{_BOOK}beta.vcf", f"{_BOOK}gamma.vcf"
    replica.server.store(_HREF, _card(uid="zulu"))
    replica.server.store(second_href, _card(uid="alpha", name="Grace Hopper"))
    assert replica.pull().count == 2
    old_cursor = dict(replica.stream.cursor)
    replica.server.store(_HREF, _card(uid="zulu", notes="First committed page"))
    replica.server.store(second_href, _card(uid="alpha", name="Grace Hopper", notes="Second page"))
    replica.server.store(unseen_href, _card(uid="beta", name="Katherine Johnson"))
    assert reconcile_stream(replica.stream, replica.backend, page_bound=1) == 0
    replica.stream.refresh_from_db()
    committed_cursor = dict(replica.stream.cursor)
    committed_reconcile_state = dict(replica.stream.reconcile_state)
    assert committed_reconcile_state["after"] == "zulu"
    assert RecordLink.objects.get(stream=replica.stream, external_key="zulu").target.notes == "First committed page"
    original_apply = replica.backend.apply_record

    def crash_after_apply(stream: Any, record: Any) -> Any:
        outcome = original_apply(stream, record)
        assert record.external_key == "alpha"
        assert RecordLink.objects.get(stream=replica.stream, external_key="alpha").target.notes == "Second page"
        assert outcome
        raise RuntimeError("Interrupted CardDAV sweep apply")

    monkeypatch.setattr(replica.backend, "apply_record", crash_after_apply)
    with pytest.raises(RuntimeError, match="Interrupted CardDAV sweep apply"):
        reconcile_stream(replica.stream, replica.backend, page_bound=1)
    replica.stream.refresh_from_db()
    assert replica.stream.cursor == committed_cursor
    assert replica.stream.reconcile_state == committed_reconcile_state
    assert RecordLink.objects.get(stream=replica.stream, external_key="alpha").target.notes == "Original"
    assert Person.objects.count() == 2
    assert contact_applications().count() == 3

    replica.backend = CardDavDirectoryBackend(replica.directory)
    replica.stream = SyncStream.objects.get(pk=replica.stream.pk)
    replica.server.requests.clear()
    assert replica.reconcile(page_bound=1) == 0
    assert replica.stream.cursor == old_cursor
    assert replica.stream.last_reconciled_at is not None
    assert RecordLink.objects.get(stream=replica.stream, external_key="alpha").target.notes == "Second page"
    assert Person.objects.count() == contact_links().count() == 3
    assert contact_applications().count() == 5
    fetched = [
        [item.text for item in ElementTree.fromstring(body).findall("d:href", _NAMESPACES)]
        for method, _, _, body in replica.server.requests
        if method == "REPORT"
    ]
    assert fetched == [[second_href], [unseen_href]]
    assert not bool(SyncStream.objects.get(pk=replica.stream.pk).sync_failures(open_only=False))


def test_generation_bump_deepcopies_nested_config(replica: Replica, monkeypatch: pytest.MonkeyPatch) -> None:
    replica.stream.config = {"policy": {"fields": ["notes"]}}
    replica.stream.save(update_fields=["config"])
    previous: list[Any] = []
    original_from_db = SyncStream.from_db

    def capture_previous(
        cls: type[SyncStream], db: str | None, field_names: Collection[str], values: Collection[object],
        *, fetch_mode: FetchMode | None = None,
    ) -> SyncStream:
        del cls
        row = original_from_db(db, field_names, values, fetch_mode=fetch_mode)
        if row.pk == replica.stream.pk:
            previous.append(row)
        return row

    monkeypatch.setattr(SyncStream, "from_db", classmethod(capture_previous))
    successor = SyncStream.objects.bump_generation(replica.stream)
    assert previous
    assert successor.config == replica.stream.config
    successor.config["policy"]["fields"].append("photo")
    assert all(row.config == {"policy": {"fields": ["notes"]}} for row in previous)
    replica.stream.refresh_from_db()
    assert replica.stream.config == {"policy": {"fields": ["notes"]}}


@pytest.mark.parametrize("url", ["file:///tmp/addressbook", "http://169.254.169.254/addressbook/"])
def test_request_preserves_url_gate_validation_error(replica: Replica, url: str) -> None:
    # An unsafe configured origin reaches the native URL gate. Foreign origins
    # are separately refused before credential headers can leave the server.
    replica.directory.config = {"server_url": url}
    with real_network(), pytest.raises(ValidationError):
        replica.backend._request("PROPFIND", url, "<propfind/>")


def test_cross_origin_redirect_refuses_to_forward_basic_auth(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[httpx2.Request] = []

    def redirect(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(302, headers={"Location": "https://attacker.example/collect"})

    monkeypatch.setattr(replica.server, "handle_request", redirect)
    with pytest.raises(CardDavError, match="request origin"):
        replica.backend._request("PROPFIND", _BOOK, "<propfind/>")
    assert len(sent) == 1
    assert str(sent[0].url) == _BOOK
    assert sent[0].headers["authorization"] == replica.directory.credential.auth_headers()["Authorization"]


@pytest.mark.parametrize("status", [207, 412, 404])
def test_same_origin_redirect_retains_dav_request_and_failure_translation(
    replica: Replica,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    sent: list[httpx2.Request] = []

    def redirect(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(302, headers={"Location": "/relocated/"}) if len(sent) == 1 else httpx2.Response(status)

    monkeypatch.setattr(replica.server, "handle_request", redirect)
    headers = {"If-Match": '"version"'}
    if status == 207:
        response = replica.backend._request("REPORT", _BOOK, "<sync/>", depth="1", headers=headers, cursor_request=True)
        assert response.status_code == 207
    else:
        with pytest.raises(RemoteRejected if status == 412 else CursorInvalid):
            replica.backend._request("REPORT", _BOOK, "<sync/>", depth="1", headers=headers, cursor_request=True)
    assert [str(request.url) for request in sent] == [_BOOK, f"{_BASE}relocated/"]
    assert all(request.method == "REPORT" and request.content == b"<sync/>" for request in sent)
    assert all(request.headers["Depth"] == "1" and request.headers["If-Match"] == '"version"' for request in sent)


def test_sync_report_skips_successful_collection_self_response(replica: Replica) -> None:
    person, _ = replica.baseline()
    replica.server.include_collection_response = True
    replica.server.store(_HREF, _card(notes="Remote edit with collection response"))
    replica.server.requests.clear()
    assert replica.pull().count == 1
    person.refresh_from_db()
    assert person.notes == "Remote edit with collection response"
    multigets = [body for method, _, _, body in replica.server.requests if method == "REPORT" and "multiget" in body]
    assert len(multigets) == 1
    assert [item.text for item in ElementTree.fromstring(multigets[0]).findall("d:href", _NAMESPACES)] == [_HREF]


def test_extract_multigets_the_complete_bounded_page_once(replica: Replica) -> None:
    hrefs = [_HREF, *(f"{_BOOK}contact-{index}.vcf" for index in range(4))]
    for index, href in enumerate(hrefs[1:]):
        replica.server.store(href, _card(uid=f"contact-{index}"))
    replica.server.requests.clear()
    assert replica.pull().count == len(hrefs)
    multigets = [body for method, _, _, body in replica.server.requests if method == "REPORT" and "multiget" in body]
    assert len(multigets) == 1
    assert {item.text for item in ElementTree.fromstring(multigets[0]).findall("d:href", _NAMESPACES)} == set(hrefs)


def _stated_name(folder: Any, book: Any) -> Any:
    """The name the address book's link currently states on its folder."""

    return Folder.statements.filter(subject=folder, link=book).current().get().stated_value("name")


def test_declaring_streams_reads_local_state_and_writes_nothing(replica: Replica) -> None:
    with CaptureQueriesContext(connection) as queries:
        definitions = tuple(replica.backend.streams())
    assert [(item.key, item.partition) for item in definitions] == [("addressbooks", ""), ("contacts", _BOOK)]
    assert queries.captured_queries
    assert all(query["sql"].lstrip().upper().startswith("SELECT") for query in queries.captured_queries)
    assert not replica.server.requests


def test_an_address_book_is_a_linked_folder_with_its_name_stated_and_its_history(replica: Replica) -> None:
    folder = Folder.objects.get(directory=replica.directory)
    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=_BOOK)
    assert (book.target, book.status, folder.name, folder.owner_id) == (
        folder,
        LinkStatus.CURRENT,
        "Contacts",
        replica.directory.owner_id,
    )
    assert _stated_name(folder, book) == "Contacts"
    assert Folder.history.filter(id=folder.pk).exists()
    assert applied_history().filter(id=book.pk).exists()
    assert replica.stream.container == book


def test_replaying_an_unchanged_directory_creates_or_changes_nothing(replica: Replica) -> None:
    replica.baseline()
    sync_bridge(replica.directory)  # Completes the first daily contact sweep.
    rows = (Folder, Person, RecordLink, Folder.statements.model, Party.statements.model)
    before = {model: list(model._base_manager.order_by("pk").values()) for model in rows}
    history = (RecordLink.history.count(), Folder.history.count())
    replica.server.requests.clear()

    assert sync_bridge(replica.directory) == 0
    assert {model: list(model._base_manager.order_by("pk").values()) for model in rows} == before
    assert (RecordLink.history.count(), Folder.history.count()) == history
    assert not [request for request in replica.server.requests if "addressbook-multiget" in request[3]]


_LEGACY_CARD = (
    "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:ada\r\nFN:Ada Lovelace\r\nN:Lovelace;Ada;Augusta;;\r\n"
    "NICKNAME:Countess\r\nEMAIL;TYPE=HOME:ada@example.com\r\nEMAIL;TYPE=WORK,PREF:ada@work.example.com\r\n"
    "TEL;TYPE=CELL:+15550100\r\nADR;TYPE=HOME:;;12 Analytical St;London;;EC1;GB\r\n"
    "ORG:Analytical Engines;Research\r\nTITLE:Mathematician\r\nROLE:Programmer\r\nBDAY:1815-12-10\r\n"
    "NOTE:First programmer.\r\nX-FAVOURITE-COLOUR:green\r\n"
    f"PHOTO;ENCODING=b;TYPE=PNG:{base64.b64encode(PNG_BYTES).decode()}\r\nEND:VCARD\r\n"
)
_LEGACY_PROJECTION = {
    "additional_name": "Augusta",
    "addresses": [
        {
            "city": "London",
            "country": "GB",
            "extended": "",
            "label": "home",
            "po_box": "",
            "postal_code": "EC1",
            "region": "",
            "street": "12 Analytical St",
        }
    ],
    "anniversary": None,
    "birthday": "1815-12-10",
    "display_name": "Ada Lovelace",
    "emails": [["ada@example.com", "home", False], ["ada@work.example.com", "work", True]],
    "family_name": "Lovelace",
    "given_name": "Ada",
    "name_prefix": "",
    "name_suffix": "",
    "nickname": "Countess",
    "notes": "First programmer.",
    "organization": "Analytical Engines",
    "phones": [["+15550100", "cell", False]],
    "photo": {"hash": "ebda4d4ace3059d20d30b04f8fb1a9390f9e8bd8cd2117fca38db09ba2efa1a0", "mime": "image/png"},
    "role": "Programmer",
    "title": "Mathematician",
}
_LEGACY_CONTACT_PAYLOAD = {
    "href": _HREF,
    # The retained card leaves PHOTO out, so vobject re-serializes it.
    "raw_vcard": (
        "BEGIN:VCARD\nVERSION:3.0\nUID:ada\nADR;TYPE=HOME:;;12 Analytical St;London;;EC1;GB\nBDAY:1815-12-10\n"
        "EMAIL;TYPE=HOME:ada@example.com\nEMAIL;TYPE=WORK,PREF:ada@work.example.com\nFN:Ada Lovelace\n"
        "N:Lovelace;Ada;Augusta;;\nNICKNAME:Countess\nNOTE:First programmer.\nORG:Analytical Engines;Research\n"
        "ROLE:Programmer\nTEL;TYPE=CELL:+15550100\nTITLE:Mathematician\nX-FAVOURITE-COLOUR:green\nEND:VCARD"
    ),
    "contact": _LEGACY_PROJECTION,
}
_LEGACY_CONTACT_HASH = "fee84e2d50c80960cbba2dbb437fd19d33637d2d1ed21c5ab40822d00cbcf23d"
_LEGACY_BOOK_PAYLOAD = {"href": _BOOK, "name": "Contacts"}
_LEGACY_BOOK_HASH = "b1f3416ed72b12d139eb574718ae20a8e572209c877e60c371c82f1fe0369138"


@pytest.mark.usefixtures("image_drive")
def test_links_the_href_base_wrote_classify_unchanged_and_push_nothing(replica: Replica) -> None:
    """A deployment's CardDAV links survive the directory seam with no migration and no re-download.

    The literals are what the base stored before CardDAV's identity and record
    building moved into its backend: the contact payload ``{"href", "raw_vcard",
    "contact"}``, a hash over the projection, the UID and href as metadata, and an
    address-book payload that named its href; the card's ``PHOTO`` rides as its
    content address and stays out of the retained card. The contact keeps every byte, the
    projection keeps its keys, the stream keeps mapping version 1 with no
    dependency digest, and the book is re-observed once under its new payload.
    """

    replica.server.store(_HREF, _LEGACY_CARD)
    person, link = replica.baseline()
    etag = replica.server.cards[_HREF][1]
    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=_BOOK)
    assert (link.source_payload, link.source_hash, link.metadata) == (
        _LEGACY_CONTACT_PAYLOAD, _LEGACY_CONTACT_HASH, {"href": _HREF, "uid": "ada"}
    )
    # Restore every link and stream exactly as the earlier base left them.
    with system_context(reason="test legacy CardDAV evidence"):
        RecordLink.objects.promote(
            link,
            source_payload=_LEGACY_CONTACT_PAYLOAD,
            source_hash=_LEGACY_CONTACT_HASH,
            mapped_payload=_LEGACY_PROJECTION,
            remote_version=etag,
        )
        RecordLink.objects.observe(replica.stream, "ada", metadata={"href": _HREF, "uid": "ada"})
        RecordLink.objects.promote(
            book,
            source_payload=_LEGACY_BOOK_PAYLOAD,
            source_hash=_LEGACY_BOOK_HASH,
            mapped_payload={"name": "Contacts"},
        )
        SyncStream._base_manager.filter(pk=replica.stream.pk).update(
            config={"local_delete": "conflict", "remote_delete": "retain"}
        )
    applications = (contact_applications().count(), applied_history().filter(id=book.pk).count())
    statements = list(Party.statements.model._base_manager.order_by("pk").values())
    generation = replica.stream.generation
    replica.server.requests.clear()

    # The next sync pulls nothing new, then the daily sweep re-reads the card through the new mapper.
    assert sync_bridge(replica.directory) == 0
    link.refresh_from_db()
    book.refresh_from_db()
    replica.stream.refresh_from_db()
    assert (link.source_payload, link.source_hash, link.remote_version, link.metadata) == (
        _LEGACY_CONTACT_PAYLOAD, _LEGACY_CONTACT_HASH, etag, {"href": _HREF, "uid": "ada"}
    )
    assert link.applied_base.mapped_payload == _LEGACY_PROJECTION
    assert set(contact_projection(Party.objects.project_contact(person))) == set(_LEGACY_PROJECTION) == _DECLARED_FIELDS
    assert (link.applied_base.mapping_version, link.applied_base.dependency_digest) == (1, "")
    assert (replica.stream.mapping_version, replica.stream.generation) == (1, generation)
    assert (contact_applications().count(), applied_history().filter(id=book.pk).count()) == applications
    assert list(Party.statements.model._base_manager.order_by("pk").values()) == statements
    assert book.source_payload == {"key": _BOOK, "name": "Contacts"}
    assert preview_push(replica.stream, replica.backend) == PushPreview()
    methods = [(method, "addressbook-multiget" in body) for method, _url, _headers, body in replica.server.requests]
    assert ("REPORT", True) in methods  # The sweep read the card again and found it unchanged.
    assert not {"PUT", "DELETE"} & {method for method, _multiget in methods}


def test_a_new_address_book_becomes_a_folder_and_syncs_its_contacts_in_the_same_cycle(replica: Replica) -> None:
    replica.baseline()
    work = f"{_BASE}books/work/"
    replica.server.books[work] = "Work"
    replica.server.store(f"{work}grace.vcf", _card(uid="grace", name="Grace Hopper"))

    assert sync_bridge(replica.directory) == 2
    folder = Folder.objects.get(directory=replica.directory, name="Work")
    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=work)
    held = SyncStream.objects.current_for_bridge(replica.directory, "contacts").get(partition=work)
    assert (book.target, held.container, _stated_name(folder, book)) == (folder, book, "Work")
    assert RecordLink.objects.get(stream=held, external_key="grace").target.display_name == "Grace Hopper"
    assert RecordLink.objects.get(stream=replica.stream, external_key="ada").stream_id == replica.stream.pk


def test_an_address_book_rename_restates_its_folder_and_a_persons_rename_outranks_it(replica: Replica) -> None:
    replica.baseline()
    folder = Folder.objects.get(directory=replica.directory)
    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=_BOOK)
    replica.server.books[_BOOK] = "Personal"
    assert sync_bridge(replica.directory) == 1
    folder.refresh_from_db()
    assert folder.name == _stated_name(folder, book) == "Personal"

    folder.with_actor(replica.directory.owner).statements.set(aspect="identity", values={"name": "Mine"})
    replica.server.books[_BOOK] = "Family"
    assert sync_bridge(replica.directory) == 1
    folder.refresh_from_db()
    assert (folder.name, _stated_name(folder, book)) == ("Mine", "Family")


def test_an_address_book_name_longer_than_a_folder_name_is_truncated(replica: Replica) -> None:
    replica.server.books[_BOOK] = "N" * 300
    assert sync_bridge(replica.directory) == 2  # The renamed book and the contact baseline.
    folder = Folder.objects.get(directory=replica.directory)
    assert folder.name == "N" * Folder._meta.get_field("name").max_length
    assert RecordLink.objects.get(stream=replica.addressbooks).status == LinkStatus.CURRENT


def test_a_removed_address_book_pauses_its_contacts_then_retires_them_once_its_absence_is_confirmed(
    replica: Replica,
) -> None:
    person, link = replica.baseline()
    folder = Folder.objects.get(directory=replica.directory)
    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=_BOOK)
    work = f"{_BASE}books/work/"
    replica.server.books[work] = "Work"  # The listing stays non-empty, so the missing book is evidence.
    sync_bridge(replica.directory)
    asserted = Folder.statements.model.StatementStatus.ASSERTED
    del replica.server.books[_BOOK]

    for confirmed in (False, True):
        replica.server.requests.clear()
        assert sync_bridge(replica.directory) == 0
        for row in (book, replica.stream, link):
            row.refresh_from_db()
        assert not [request for request in replica.server.requests if request[1].startswith(_BOOK)]
        assert [(item.key, item.partition) for item in replica.backend.streams()] == [
            ("addressbooks", ""),
            ("contacts", work),
        ]
        if not confirmed:
            # One missed listing only pauses the book's contacts.
            assert (book.status, book.absence_count, replica.stream.state) == (
                LinkStatus.UNAVAILABLE,
                1,
                StreamState.OPEN,
            )
            assert link.status == LinkStatus.CURRENT
            assert Folder.statements.filter(subject=folder, link=book, status=asserted).current().exists()
    # A confirmed removal withdraws the book's statements, as a read tombstone does.
    assert not Folder.statements.filter(subject=folder, link=book, status=asserted).current().exists()
    assert (book.status, replica.stream.state, replica.stream.reconcile_state) == (
        LinkStatus.TOMBSTONE,
        StreamState.RETIRED,
        {},
    )
    assert (link.status, link.target_object_id) == (LinkStatus.TOMBSTONE, str(person.pk))
    assert Person.objects.filter(pk=person.pk).exists() and Folder.objects.filter(pk=folder.pk).exists()


def test_a_removed_address_book_that_returns_comes_back_with_its_contacts_and_statements(replica: Replica) -> None:
    person, link = replica.baseline()
    folder = Folder.objects.get(directory=replica.directory)
    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=_BOOK)
    work = f"{_BASE}books/work/"
    replica.server.books[work] = "Work"
    sync_bridge(replica.directory)
    name = replica.server.books.pop(_BOOK)
    for _cycle in range(2):
        sync_bridge(replica.directory)
    book.refresh_from_db()
    assert book.status == LinkStatus.TOMBSTONE

    # The book is listed again: integrate's absence base makes it a remote change, so it applies.
    replica.server.books[_BOOK] = name
    for _cycle in range(2):
        sync_bridge(replica.directory)
    for row in (book, link):
        row.refresh_from_db()
    stream = SyncStream.objects.filter(integration_id=replica.directory.pk, partition=_BOOK).latest("generation")
    asserted = Folder.statements.model.StatementStatus.ASSERTED
    assert (book.status, book.tombstoned_at, stream.state) == (LinkStatus.CURRENT, None, StreamState.OPEN)
    assert Folder.statements.filter(subject=folder, link=book, status=asserted).current().exists()
    assert (link.status, link.target_object_id) == (LinkStatus.CURRENT, str(person.pk))
    assert not [failure.code for row in (book, link) for failure in row.failures(open_only=True)]


def test_a_listed_href_longer_than_a_link_key_is_refused_while_the_directory_syncs(replica: Replica) -> None:
    replica.baseline()
    long_book = f"{_BASE}books/{'x' * 600}/"
    replica.server.books[long_book] = "Too long"
    replica.server.store(f"{_BOOK}grace.vcf", _card(uid="grace", name="Grace Hopper"))

    for _cycle in range(2):
        sync_bridge(replica.directory)
    assert RecordLink.objects.get(stream=replica.stream, external_key="grace").target.display_name == "Grace Hopper"
    assert not RecordLink.objects.filter(stream=replica.addressbooks, external_key=long_book).exists()
    (refusal,) = SyncStream.objects.get(pk=replica.addressbooks.pk).sync_failures(open_only=True)
    assert (refusal.code, refusal.link_id) == ("identity_too_long", None)


def test_a_failed_discovery_raises_and_leaves_every_address_book_in_place(
    replica: Replica, monkeypatch: pytest.MonkeyPatch
) -> None:
    replica.baseline()
    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=_BOOK)
    original = replica.server.handle_request

    def unavailable(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PROPFIND" and b"current-user-principal" in request.content:
            return httpx2.Response(503)
        return original(request)

    monkeypatch.setattr(replica.server, "handle_request", unavailable)
    with pytest.raises(BridgeSyncError) as refused:
        sync_bridge(replica.directory)
    assert [failure.definition.key for failure in refused.value.failures] == ["addressbooks"]
    book.refresh_from_db()
    replica.stream.refresh_from_db()
    assert (book.status, book.absence_count, replica.stream.state) == (LinkStatus.CURRENT, 0, StreamState.OPEN)


def test_a_directory_tests_its_connection_by_discovery_and_reports_the_servers_refusal(
    replica: Replica, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``Directory.test_connection`` runs discovery: the server's host name on success, its refusal otherwise."""

    assert replica.directory.test_connection() == "Connected to dav.example."
    assert [request[0] for request in replica.server.requests] == ["PROPFIND"] * 3
    original = replica.server.handle_request

    def refuse(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PROPFIND" and b"current-user-principal" in request.content:
            return httpx2.Response(401)
        return original(request)

    monkeypatch.setattr(replica.server, "handle_request", refuse)
    with pytest.raises(CardDavError) as refused:
        replica.directory.test_connection()
    assert (refused.value.public_message, refused.value.transient) == ("CardDAV refused the request (HTTP 401).", False)


def test_a_save_that_does_not_edit_the_configuration_keeps_what_is_stored(replica: Replica) -> None:
    """A directory carrying keys another version knows saves them back unchanged: a save never strips or refuses them.

    A known setting written with an invalid value is still refused.
    """

    server_url = replica.directory.config["server_url"]
    stored = {
        "server_url": server_url,
        "unknown": 1,
        "streams": {"contacts": {_BOOK: {"local_delete": "propagate", "remote_delete": "retain"}}, "events": {}},
    }
    with system_context(reason="test CardDAV stored setting"):
        Directory._base_manager.filter(pk=replica.directory.pk).update(config=stored)
        replica.directory.refresh_from_db()
        replica.directory.save()
        assert Directory._base_manager.get(pk=replica.directory.pk).config == stored

    replica.directory.config["streams"]["contacts"][_BOOK]["local_delete"] = "explode"
    with system_context(reason="test CardDAV stored setting"), pytest.raises(ValidationError):
        replica.directory.save()


def test_a_books_stream_reads_only_the_policy_keys_it_knows(replica: Replica) -> None:
    """A reader ignores what it does not know; a value stored before the write was validated reads as the default."""

    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=_BOOK)
    server_url = replica.directory.config["server_url"]
    with system_context(reason="test CardDAV per-book setting"):
        Directory._base_manager.filter(pk=replica.directory.pk).update(
            config={
                "server_url": server_url,
                "streams": {"contacts": {_BOOK: {"local_delete": "propagate", "remote_delete": "retain"}}},
            }
        )
        replica.directory.refresh_from_db()
    assert replica.backend.contacts_stream(book).config == {"local_delete": "propagate"}

    with system_context(reason="test CardDAV per-book setting"):
        Directory._base_manager.filter(pk=replica.directory.pk).update(
            config={"server_url": server_url, "streams": {"contacts": {_BOOK: {"local_delete": "explode"}}}}
        )
        replica.directory.refresh_from_db()
    assert replica.backend.contacts_stream(book).config == {"local_delete": "conflict"}


def test_an_empty_listing_confirms_no_address_book_absence(replica: Replica) -> None:
    replica.baseline()
    sync_bridge(replica.directory)  # Completes the first daily contact sweep.
    replica.server.books.clear()
    assert sync_bridge(replica.directory) == 0
    book = RecordLink.objects.get(stream=replica.addressbooks, external_key=_BOOK)
    assert (book.status, book.absence_count) == (LinkStatus.CURRENT, 0)
