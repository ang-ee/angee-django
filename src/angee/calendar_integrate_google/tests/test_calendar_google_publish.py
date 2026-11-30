"""Publishing a local calendar to a Google resource calendar, through the real verbs, stream driver and client.

A fake Google Calendar API answers through integrate's ``mock_transport``: the
calendars a service account writes keep their events with ETags, honour
``If-Match`` (``412``), refuse a taken id (``409``), find events by their private
stamp, expand a series' instances, merge a patch the way Google does (a ``null``
clears a field), keep a deleted event as cancelled, and answer ``404`` for a
calendar or an event they no longer have. The key mints its token at a fake token
endpoint, which checks the assertion it signs. Nothing patches the backend.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import httpx2
import pytest
from angee.integrate.testing.jwt import TOKEN_ENDPOINT, create_jwt_bearer, google_key_file, signing_key
from django.apps import apps
from django.core.cache import caches
from django.core.exceptions import ValidationError
from django.db import connection, router, transaction
from django.db.models.deletion import Collector
from django.test.utils import CaptureQueriesContext
from joserfc import jwt
from rebac import PermissionDenied, actor_context, system_context, to_subject_ref

from angee.base.testing.locks import submit, wait_for_lock
from angee.calendar import schema as calendar_schema
from angee.calendar.backends import CalendarBackend, PublishingCalendarBackend
from angee.calendar.checks import check_publish_targets
from angee.calendar.tasks import purge_unsubscribed_sources
from angee.calendar_integrate_google.backend import (
    CALENDAR_EVENTS,
    CALENDAR_READONLY,
    STAMP,
    GooglePublishingCalendarBackend,
    _published,
    event_id,
)
from angee.calendar_integrate_google.client import EventRefused, GoogleCalendarClient
from angee.calendar_integrate_google.connect import connect_google_calendar_publishing
from angee.graphql.deletion import DeletePreview
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.integrate.errors import IntegrationError
from angee.integrate.impl import AdapterContractError
from angee.integrate.models import CredentialStatus
from angee.integrate.states import LOCAL_VERSION_LENGTH, ConflictKeep, LinkStatus, StreamDirection, SyncFailureKind
from angee.integrate.streams import BridgeSyncError, LocalChange, push_candidates, push_stream, sync_bridge
from angee.integrate.sync import sync_deadline_context
from angee.integrate.testing.http import mock_transport, request_fields
from angee.jobs.celery import app as celery_app
from angee.provenance.history import BASELINE_REASON

Calendar = apps.get_model("calendar", "Calendar")
CalendarEvent = apps.get_model("calendar", "CalendarEvent")
CalendarSource = apps.get_model("calendar", "CalendarSource")
Credential = apps.get_model("integrate", "Credential")
ExternalAccount = apps.get_model("integrate", "ExternalAccount")
OAuthClient = apps.get_model("integrate", "OAuthClient")
Person = apps.get_model("parties", "Person")
RecordLink = apps.get_model("integrate", "RecordLink")
SyncStream = apps.get_model("integrate", "SyncStream")
Vendor = apps.get_model("integrate", "Vendor")

pytestmark = pytest.mark.django_db(transaction=True)

BERLIN = ZoneInfo("Europe/Berlin")
API = "/calendar/v3/"
ROOM = "c_room-1@resource.calendar.google.com"
OTHER_ROOM = "c_room-2@resource.calendar.google.com"
CALENDAR = "https://www.googleapis.com/auth/calendar"
"""Google's full calendar scope: with ``calendar.readonly``, the scopes ``calendars.get`` allows."""


def _berlin(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    """Build a Berlin wall-clock moment in 2026 as aware UTC."""

    return datetime(2026, month, day, hour, minute, tzinfo=BERLIN).astimezone(UTC)


def _basic(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


@dataclass
class FakeCalendar:
    """Google Calendar v3 for the calendars one service account writes."""

    calendars: dict[str, dict[str, dict[str, Any]]] = field(default_factory=lambda: {ROOM: {}, OTHER_ROOM: {}})
    version: int = 0
    lagging: bool = False
    """Stamp lookups miss, as Google's extended-property index may right after a create."""
    lost_inserts: int = 0
    """Inserts that land but whose answer never arrives: a crash between Google's create and the link."""
    lost_patches: int = 0
    """Patches that land but whose answer never arrives."""
    lost_deletes: int = 0
    """Deletes that land but whose answer never arrives."""
    refused: set[str] = field(default_factory=set)
    """Summaries Google refuses as invalid (``400``): that one event's refusal."""
    stamped_instances: bool = False
    """A stamp lookup also finds each found series' first instance, which carries its master's stamp."""
    before_insert: Callable[[], None] | None = None
    """Run once, as the first insert lands: work that races a push already writing."""
    before_patch: Callable[[], None] | None = None
    """Run once, as the first patch lands."""
    scopes: list[str] = field(default_factory=list)
    """The scope of each token the key minted, in order; a token reads only what its scope allows."""
    requests: list[httpx2.Request] = field(default_factory=list)

    def edit(self, calendar_id: str, event: str, **fields: Any) -> None:
        """Change one stored event as a person editing it in Google does: a new ETag."""

        self._store(self.calendars[calendar_id], {**self.calendars[calendar_id][event], **fields})

    def writes(self) -> list[httpx2.Request]:
        return [request for request in self.requests if request.method in {"POST", "PATCH", "PUT", "DELETE"}
                and str(request.url) != TOKEN_ENDPOINT]

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if str(request.url) == TOKEN_ENDPOINT:
            claims = jwt.decode(request_fields(request)["assertion"], signing_key(), algorithms=["RS256"]).claims
            self.scopes.append(claims["scope"])
            token = f"room-token-{len(self.scopes)}"
            return httpx2.Response(200, json={"access_token": token, "token_type": "Bearer", "expires_in": 3600})
        minted = int(request.headers["authorization"].removeprefix("Bearer room-token-"))
        granted = set(self.scopes[minted - 1].split())
        url = urlsplit(str(request.url))
        params = {key: values[0] for key, values in parse_qs(url.query).items()}
        parts = [unquote(part) for part in url.path.removeprefix(API).split("/")]
        if parts[1] not in self.calendars:
            return _refusal(404, "notFound")
        events = self.calendars[parts[1]]
        body = json.loads(request.content) if request.content else {}
        if parts[2:] == []:
            # calendars.get needs a calendar scope; an events-only token is refused, as Google refuses it.
            if not granted & {CALENDAR, CALENDAR_READONLY}:
                return _refusal(403, "insufficientPermissions")
            return httpx2.Response(200, json={"id": parts[1]})
        if parts[2:] == ["events"] and request.method == "GET" and "privateExtendedProperty" not in params:
            assert params == {"maxResults": "1", "fields": "kind"}
            return httpx2.Response(200, json={"kind": "calendar#events"})
        if parts[2:] == ["events"] and request.method == "GET":
            name, _equals, value = params["privateExtendedProperty"].partition("=")
            found = [] if self.lagging else [row for row in events.values() if _stamp(row, name) == value]
            if self.stamped_instances:
                found += [self._first_instance(events, row) for row in found if row.get("recurrence")]
            return httpx2.Response(200, json={"items": found})
        if parts[2:] == ["events"]:
            assert params["sendUpdates"] == "none"
            if body["id"] in events:
                return _refusal(409, "duplicate")
            if body.get("summary") in self.refused:
                return _refusal(400, "invalid")
            stored = self._store(events, body)
            if self.before_insert is not None:
                run, self.before_insert = self.before_insert, None
                run()
            if self.lost_inserts:
                self.lost_inserts -= 1
                raise httpx2.ReadTimeout("The answer was lost.", request=request)
            return httpx2.Response(200, json=stored)
        if len(parts) == 5:
            original = datetime.fromisoformat(params["originalStart"].replace("Z", "+00:00"))
            found_instance = self._instance(events, f"{parts[3]}_{_basic(original)}")
            return httpx2.Response(200, json={"items": [found_instance] if found_instance else []})
        event = events.get(parts[3]) or self._instance(events, parts[3])
        if event is None:
            return _refusal(404, "notFound")
        if request.method == "GET":
            return httpx2.Response(200, json=event)
        assert request.method in {"PATCH", "DELETE"} and params["sendUpdates"] == "none"
        if request.method == "DELETE" and event.get("status") == "cancelled" and parts[3] in events:
            # Deleting an event Google already deleted: gone, whatever ETag it names.
            return _refusal(410, "deleted")
        if request.headers.get("if-match") != event["etag"]:
            return _refusal(412, "conditionNotMet")
        if request.method == "DELETE":
            # Google keeps a deleted event, cancelled, for a while.
            self._store(events, {**event, "status": "cancelled"})
            if self.lost_deletes:
                self.lost_deletes -= 1
                raise httpx2.ReadTimeout("The answer was lost.", request=request)
            return httpx2.Response(204)
        patched = _merge(event, body)
        if patched.get("summary") in self.refused:
            return _refusal(400, "invalid")
        stored = self._store(events, patched)
        if self.before_patch is not None:
            run, self.before_patch = self.before_patch, None
            run()
        if self.lost_patches:
            self.lost_patches -= 1
            raise httpx2.ReadTimeout("The answer was lost.", request=request)
        return httpx2.Response(200, json=stored)

    def _store(self, events: dict[str, dict[str, Any]], event: dict[str, Any]) -> dict[str, Any]:
        self.version += 1
        events[event["id"]] = {**event, "etag": f'"{self.version}"'}
        return events[event["id"]]

    def _first_instance(self, events: dict[str, dict[str, Any]], master: dict[str, Any]) -> dict[str, Any]:
        start = datetime.fromisoformat(master["start"]["dateTime"])
        found = self._instance(events, f"{master['id']}_{_basic(start)}")
        assert found is not None
        return found

    def _instance(self, events: dict[str, dict[str, Any]], instance: str) -> dict[str, Any] | None:
        """Return a stored exception, else the unchanged instance its series expands to."""

        if instance in events:
            return events[instance]
        series, _sep, basic = instance.rpartition("_")
        master = events.get(series)
        if master is None or not master.get("recurrence"):
            return None
        original = datetime.strptime(basic, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        start = datetime.fromisoformat(master["start"]["dateTime"])
        span = datetime.fromisoformat(master["end"]["dateTime"]) - start
        zone = master["start"]["timeZone"]
        unchanged = {name: master[name] for name in ("summary", "description", "location", "status", "transparency",
                                                       "visibility", "extendedProperties") if name in master}
        return {
            **unchanged,
            "id": instance,
            "etag": master["etag"],
            "recurringEventId": series,
            "originalStartTime": {"dateTime": original.isoformat(), "timeZone": zone},
            "start": {"dateTime": original.isoformat(), "timeZone": zone},
            "end": {"dateTime": (original + span).isoformat(), "timeZone": zone},
        }


def _stamp(row: dict[str, Any], name: str = STAMP) -> str:
    return str(((row.get("extendedProperties") or {}).get("private") or {}).get(name) or "")


def _refusal(status: int, reason: str) -> httpx2.Response:
    return httpx2.Response(status, json={"error": {"code": status, "errors": [{"reason": reason}]}})


def _merge(stored: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a patch as Google does: nested objects merge, a ``null`` clears the field."""

    merged = dict(stored)
    for name, value in patch.items():
        if value is None:
            merged.pop(name, None)
        elif isinstance(value, dict) and isinstance(merged.get(name), dict):
            merged[name] = _merge(merged[name], value)
        else:
            merged[name] = value
    return merged


@dataclass
class Published:
    """A user's service-account key connected as a publishing source, a local calendar, and the fake Google."""

    user: Any
    google: FakeCalendar
    key: Any
    source: Any
    calendar: Any

    def poll(self) -> int:
        with system_context(reason="tests.google.publish.poll"):
            return sync_bridge(CalendarSource.objects.get(pk=self.source.pk))

    def publish(self, remote_id: str = ROOM) -> Any:
        return CalendarSource.objects.sudo(reason="tests.google.publish").get(pk=self.source.pk).publish(
            self.calendar, remote_id
        )

    def event(self, **fields: Any) -> Any:
        """Create one validated event on the calendar, as its write path does."""

        with system_context(reason="tests.google.publish.event"):
            row = CalendarEvent(calendar=self.calendar, **{"title": "Workshop", **fields})
            row.full_clean()
            row.save()
            return row

    def edit(self, row: Any, **fields: Any) -> None:
        """Change one event through its validated write path."""

        with system_context(reason="tests.google.publish.edit"):
            current = CalendarEvent.objects.get(pk=row.pk)
            for name, value in fields.items():
                setattr(current, name, value)
            current.full_clean()
            current.save()

    def delete(self, row: Any) -> None:
        with system_context(reason="tests.google.publish.delete"):
            CalendarEvent.objects.get(pk=row.pk).delete()

    def open_failures(self, key: str) -> list[tuple[str, str]]:
        with system_context(reason="tests.google.publish.failures"):
            link = RecordLink.objects.get(pk=self.links()[key].pk)
            return [(row.kind, row.code) for row in link.failures(open_only=True)]

    def resolve(self, key: str, keep: ConflictKeep) -> None:
        with system_context(reason="tests.google.publish.resolve"):
            [conflict] = RecordLink.objects.get(pk=self.links()[key].pk).failures(open_only=True)
            conflict.resolve_conflict(keep=keep)

    def events_stream(self) -> Any:
        with system_context(reason="tests.google.publish.stream"):
            return SyncStream.objects.filter(integration_id=self.source.pk, key="events").latest("generation")

    def push(self) -> int:
        """Push the events stream on this thread's connection, as one partition of a poll does."""

        stream = self.events_stream()
        with system_context(reason="tests.google.publish.push"):
            adapter = CalendarSource.objects.get(pk=self.source.pk).capability_impl
        return push_stream(stream, adapter).count

    def rewind_sweep(self, by: timedelta | None = None) -> None:
        """Move the events stream's last sweep ``by`` into the past; by its reconcile interval, the sweep is due."""

        stream = self.events_stream()
        with system_context(reason="tests.google.publish.sweep"):
            SyncStream.objects.filter(pk=stream.pk).update(
                last_reconciled_at=stream.last_reconciled_at - (by or stream.reconcile_interval)
            )

    def changed(self) -> list[str]:
        """The keys a full read of the published events projects: the events changed since their push."""

        stream = self.events_stream()
        with system_context(reason="tests.google.publish.changed"):
            backend = CalendarSource.objects.get(pk=self.source.pk).backend
            return sorted(change.external_key for change in backend.local_changes(stream))

    def links(self, key: str = "events") -> dict[str, Any]:
        rows = RecordLink.objects.sudo(reason="tests.google.publish").filter(
            stream__integration_id=self.source.pk, stream__key=key
        )
        return {link.external_key: link for link in rows}

    def remote(self, calendar_id: str = ROOM) -> dict[str, dict[str, Any]]:
        return self.google.calendars[calendar_id]


@pytest.fixture
def published() -> Iterator[Published]:
    caches["default"].clear()
    google = FakeCalendar()
    with mock_transport(google):
        user = create_user("room-publisher")
        with system_context(reason="tests.google.publish.setup"):
            Vendor._base_manager.get_or_create(slug="google", defaults={"display_name": "Google"})
            person = Person.objects.create(display_name="Room 1")
            calendar = Calendar.objects.create(party=person, name="Room 1", timezone="Europe/Berlin", owner=user)
        key = create_jwt_bearer("room-writer", google_key_file(), user=user)
        with actor_context(user):
            source = connect_google_calendar_publishing(user, key)
        yield Published(user, google, key, source, calendar)


def test_a_local_event_pushes_exactly_one_remote_event(published: Published) -> None:
    published.publish()
    workshop = published.event(
        start=_berlin(5, 4, 10), end=_berlin(5, 4, 12), location="Room 1", visibility="private", transparency="free"
    )
    published.poll()

    key = event_id(workshop.sqid)
    remote = published.remote()
    assert list(remote) == [key]
    assert (remote[key]["summary"], remote[key]["location"]) == ("Workshop", "Room 1")
    # Written through the inverse of the table sync-in reads: one table per field.
    assert (remote[key]["status"], remote[key]["visibility"], remote[key]["transparency"]) == (
        "confirmed", "private", "transparent"
    )
    assert _stamp(remote[key]) == workshop.sqid
    assert remote[key]["start"] == {"dateTime": _berlin(5, 4, 10).isoformat(), "timeZone": "Europe/Berlin"}
    assert "attendees" not in remote[key]
    # The key mints for the events scope alone: no delegation, no other grant.
    assert published.google.scopes == [CALENDAR_EVENTS]
    link = published.links()[key]
    assert (link.status, link.target_object_id, link.remote_version) == (
        LinkStatus.CURRENT, str(workshop.pk), remote[key]["etag"]
    )

    # Nothing changed: the next push sends nothing at all.
    seen = len(published.google.requests)
    published.poll()
    assert published.google.requests[seen:] == []


@pytest.mark.parametrize("lagging", [False, True], ids=["found-by-stamp", "taken-id"])
def test_a_crash_between_create_and_link_still_makes_one_remote_event(published: Published, lagging: bool) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.google.lost_inserts = 1
    published.google.lagging = lagging

    with pytest.raises(BridgeSyncError):
        published.poll()
    key = event_id(workshop.sqid)
    assert list(published.remote()) == [key]
    assert published.links()[key].target_object_id is None

    published.poll()

    # The retry found the first create (its stamp, or its id Google says is taken) and adopted it.
    assert list(published.remote()) == [key]
    inserts = [request for request in published.google.writes() if request.method == "POST"]
    assert len(inserts) == (2 if lagging else 1)
    link = published.links()[key]
    assert (link.status, link.target_object_id, link.remote_version) == (
        LinkStatus.CURRENT, str(workshop.pk), published.remote()[key]["etag"]
    )


def test_a_remote_edit_holds_the_next_local_edit_as_a_conflict(published: Published) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()
    key = event_id(workshop.sqid)
    published.google.edit(ROOM, key, summary="Taken by facilities")

    with system_context(reason="tests.google.publish.edit"):
        workshop.title = "Workshop (moved)"
        workshop.save(update_fields=["title", "updated_at"])
    published.poll()

    # Google answered 412: the remote edit stands, and the local edit waits as a held conflict.
    assert published.remote()[key]["summary"] == "Taken by facilities"
    [patch] = [request for request in published.google.writes() if request.method == "PATCH"]
    assert patch.headers["if-match"] != published.remote()[key]["etag"]
    link = published.links()[key]
    assert [(row.kind, row.code) for row in link.failures(open_only=True)] == [
        (SyncFailureKind.CONFLICT, "remote_version_changed")
    ]

    # A held conflict is never written again until a person resolves it.
    seen = len(published.google.writes())
    published.poll()
    assert published.google.writes()[seen:] == []
    assert published.remote()[key]["summary"] == "Taken by facilities"

    # Keeping Angee's side reads the remote version, then writes over exactly that version.
    with system_context(reason="tests.google.publish.resolve"):
        [conflict] = RecordLink.objects.get(pk=link.pk).failures(open_only=True)
        conflict.resolve_conflict(keep=ConflictKeep.LOCAL)
    assert published.remote()[key]["summary"] == "Workshop (moved)"
    link = published.links()[key]
    assert (link.failures(open_only=True), link.remote_version) == ((), published.remote()[key]["etag"])


def test_a_series_maps_to_its_rule_and_its_moved_and_cancelled_instances(published: Published) -> None:
    published.publish()
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    published.event(
        title="Standup (moved)", series=standup, original_start=_berlin(5, 11, 9),
        start=_berlin(5, 11, 10), end=_berlin(5, 11, 10, 45),
    )
    published.event(
        title="Standup", series=standup, original_start=_berlin(5, 18, 9),
        start=_berlin(5, 18, 9), end=_berlin(5, 18, 9, 30), status="cancelled",
    )
    published.poll()

    master = event_id(standup.sqid)
    remote = published.remote()
    assert remote[master]["recurrence"] == ["RRULE:FREQ=WEEKLY;COUNT=4"]
    assert remote[master]["start"]["timeZone"] == "Europe/Berlin"
    moved, cancelled = remote[f"{master}_{_basic(_berlin(5, 11, 9))}"], remote[f"{master}_{_basic(_berlin(5, 18, 9))}"]
    assert (moved["recurringEventId"], moved["summary"], moved["start"]["dateTime"]) == (
        master, "Standup (moved)", _berlin(5, 11, 10).isoformat()
    )
    assert (cancelled["recurringEventId"], cancelled["status"]) == (master, "cancelled")
    # An instance is patched with neither a rule nor a stamp of its own.
    sent = [json.loads(request.content) for request in published.google.writes() if request.method == "PATCH"]
    assert len(sent) == 2 and not any({"recurrence", "extendedProperties"} & set(body) for body in sent)
    links = published.links()
    assert set(links) == {master, f"{master}#{_basic(_berlin(5, 11, 9))}", f"{master}#{_basic(_berlin(5, 18, 9))}"}
    assert all(link.status == LinkStatus.CURRENT for link in links.values())


def test_a_calendar_the_deployment_does_not_publish_to_is_refused_before_any_call(
    published: Published, settings: Any
) -> None:
    settings.ANGEE_CALENDAR_PUBLISH_TARGETS = [OTHER_ROOM]
    with pytest.raises(ValidationError, match="does not publish to that calendar"):
        published.publish(ROOM)

    settings.ANGEE_CALENDAR_PUBLISH_TARGETS = None
    published.publish(ROOM)
    published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.event(title="Talk", start=_berlin(5, 5, 10), end=_berlin(5, 5, 12))
    # A test profile publishes nowhere: the push refuses once, as the calendar's, before minting or calling Google.
    settings.ANGEE_CALENDAR_PUBLISH_TARGETS = []
    with pytest.raises(BridgeSyncError, match="does not publish to this calendar"):
        published.poll()

    assert published.google.requests == []
    # No event is marked: the refusal is the calendar's.
    assert not any(link.failures(open_only=True) for link in published.links().values())
    # A whole id is matched, never a part of one; the setting's shape is checked at startup.
    settings.ANGEE_CALENDAR_PUBLISH_TARGETS = [ROOM[:-1]]
    with pytest.raises(BridgeSyncError):
        published.poll()
    assert published.google.requests == []
    assert check_publish_targets() == []
    settings.ANGEE_CALENDAR_PUBLISH_TARGETS = ROOM
    assert [error.id for error in check_publish_targets()] == ["calendar.E001"]


def test_publish_binds_a_local_calendar_once_and_refuses_another_binding(published: Published) -> None:
    schema = addon_schema(calendar_schema.schemas, "console")
    mutation = (
        f'mutation {{ publish_calendar(id: "{published.source.public_id}", '
        f'calendar_id: "{published.calendar.public_id}", remote_id: "{ROOM}") {{ ok }} }}'
    )
    assert result_data(execute_schema(schema, mutation, user=published.user))["publish_calendar"] == {"ok": True}

    with system_context(reason="tests.google.publish"):
        calendar = Calendar.objects.get(pk=published.calendar.pk)
        assert calendar.source_id == published.source.pk and calendar.is_writable
        [binding] = published.links("calendars").values()
        assert (binding.external_key, binding.target_object_id) == (ROOM, str(calendar.pk))
        streams = SyncStream.objects.filter(integration_id=published.source.pk)
        # Integrate never sweeps a push stream, whatever interval it declares (``SyncStream.accepts_rescan``).
        assert {(row.key, row.direction, row.accepts_rescan()) for row in streams} >= {
            ("calendars", StreamDirection.PUSH, False)
        }
    published.poll()
    with system_context(reason="tests.google.publish"):
        events_stream = SyncStream.objects.get(integration_id=published.source.pk, key="events")
        assert (events_stream.partition, events_stream.container_id, events_stream.direction) == (
            ROOM, binding.pk, StreamDirection.PUSH
        )

    # Publishing again changes nothing; any other binding is refused.
    assert published.publish(ROOM).pk == binding.pk
    with pytest.raises(ValidationError, match="already published to another calendar"):
        published.publish(OTHER_ROOM)
    with system_context(reason="tests.google.publish"):
        person = Person.objects.create(display_name="Room 2")
        other_calendar = Calendar.objects.create(party=person, name="Room 2", owner=published.user)
    with pytest.raises(ValidationError, match="already publishes another calendar there"):
        CalendarSource.objects.sudo(reason="tests").get(pk=published.source.pk).publish(other_calendar, ROOM)
    second_key = create_jwt_bearer("room-writer-2", google_key_file(), user=published.user)
    with actor_context(published.user):
        second = connect_google_calendar_publishing(published.user, second_key)
    with pytest.raises(ValidationError, match="Another calendar source"):
        second.publish(published.calendar, OTHER_ROOM)


def test_a_publishing_source_admits_only_a_service_account_key(published: Published) -> None:
    with system_context(reason="tests.google.publish"):
        client = OAuthClient.objects.create(
            slug="google", display_name="Google", client_id="google-cid",
            authorize_endpoint="https://accounts.example.test/auth", token_endpoint="https://accounts.example.test/token",
        )
    account = ExternalAccount.objects.connect_oauth(
        client,
        user=published.user,
        external_id="person",
        tokens={"access_token": "person-token", "token_type": "Bearer", "scope": f"openid email {CALENDAR_EVENTS}"},
        claims={"sub": "person", "email": "person@example.test"},
    )
    with actor_context(published.user), pytest.raises(ValidationError, match="service-account key"):
        connect_google_calendar_publishing(published.user, account.credential)
    with system_context(reason="tests.google.publish"), pytest.raises(ValidationError, match="service-account key"):
        CalendarSource.objects.get(pk=published.source.pk).attach_credential(account.credential)
    with system_context(reason="tests.google.publish"):
        assert CalendarSource.objects.get(pk=published.source.pk).credential_id == published.key.pk


def test_unpublishing_unbinds_the_calendar_and_keeps_its_events_and_key(
    published: Published, monkeypatch: pytest.MonkeyPatch
) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    with system_context(reason="tests.google.publish"):
        # The owner says what its purge does, as the publishing backend words it.
        assert CalendarSource.objects.get(pk=published.source.pk).unsubscribe() == (
            PublishingCalendarBackend.unsubscribed
        )
    seen = len(published.google.requests)

    purge_unsubscribed_sources()

    assert published.google.requests[seen:] == []
    with system_context(reason="tests.google.publish"):
        calendar = Calendar.objects.get(pk=published.calendar.pk)
        assert (calendar.source_id, calendar.is_archived) == (None, False)
        assert CalendarEvent.objects.filter(pk=workshop.pk).exists()
        assert all(link.target_object_id is None for link in [*published.links().values(),
                                                              *published.links("calendars").values()])
        assert CalendarSource.objects.get(pk=published.source.pk).credential_id is None
        assert Credential.objects.get(pk=published.key.pk).status == CredentialStatus.ACTIVE
        # The calendar is local again: its events are its own to delete.
        CalendarEvent.objects.get(pk=workshop.pk).delete()
    assert list(published.remote()) == [event_id(workshop.sqid)]


def test_an_event_google_refuses_is_set_aside_and_the_events_after_it_still_push(published: Published) -> None:
    published.publish()
    rows = [published.event(title=title, start=_berlin(5, day, 10), end=_berlin(5, day, 12))
            for day, title in ((4, "Planning"), (5, "Talk"), (6, "Workshop"))]
    keys = sorted(event_id(row.sqid) for row in rows)
    # Google refuses the event the push writes first.
    published.google.refused = {min(rows, key=lambda row: event_id(row.sqid)).title}

    published.poll()

    # Google's 400 is that event's own refusal: it waits for a retry, and every event sorted after it landed.
    assert sorted(published.remote()) == keys[1:]
    assert published.open_failures(keys[0]) == [(SyncFailureKind.REMOTE_REJECTED, "event_refused")]
    assert all(published.open_failures(key) == [] for key in keys[1:])
    # The held refusal states its status in the addon's words, never Google's reason ("invalid").
    with system_context(reason="tests.google.publish.failures"):
        [held] = RecordLink.objects.get(pk=published.links()[keys[0]].pk).failures(open_only=True)
    assert (held.message, held.details["status"], "invalid" in json.dumps(held.details)) == (
        "Google Calendar refused this event (HTTP 400).", 400, False,
    )


def _calendar_client() -> GoogleCalendarClient:
    """A Calendar client on a credential that needs no refresh and is never renewed."""

    credential = SimpleNamespace(
        refreshable=False, ensure_fresh=lambda: None, auth_headers=lambda scopes=(): {"Authorization": "Bearer x"},
    )
    return GoogleCalendarClient(credential, (CALENDAR_EVENTS,))


@pytest.mark.parametrize(("status", "reason", "message"), [
    pytest.param(
        403, "forbiddenForNonOrganizer", "Only this event's organizer may make this change in Google Calendar.",
        id="a-known-reason-in-our-words",
    ),
    pytest.param(
        400, "someReasonGoogleMayAdd", "Google Calendar refused this event (HTTP 400).",
        id="any-other-reason-one-phrase",
    ),
])
def test_an_event_refusal_names_the_event_in_the_addons_words_never_googles(
    status: int, reason: str, message: str,
) -> None:
    with mock_transport(lambda request: _refusal(status, reason)), pytest.raises(EventRefused) as refused:
        _calendar_client().insert(ROOM, {"id": "event1"})

    assert (str(refused.value), refused.value.status) == (message, status)


def test_keeping_google_accepts_its_version_and_pushes_again_only_after_a_local_edit(published: Published) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()
    key = event_id(workshop.sqid)
    published.google.edit(ROOM, key, summary="Taken by facilities")
    published.edit(workshop, title="Workshop (moved)")
    published.poll()
    assert published.open_failures(key) == [(SyncFailureKind.CONFLICT, "remote_version_changed")]

    published.resolve(key, ConflictKeep.REMOTE)

    # Google's version is accepted as is: nothing is copied into Angee's row, and nothing is pushed.
    link = published.links()[key]
    assert (link.failures(open_only=True), link.remote_version) == ((), published.remote()[key]["etag"])
    with system_context(reason="tests.google.publish"):
        assert CalendarEvent.objects.get(pk=workshop.pk).title == "Workshop (moved)"
    seen = len(published.google.writes())
    published.poll()
    assert published.google.writes()[seen:] == []
    assert published.remote()[key]["summary"] == "Taken by facilities"

    # The next local edit writes over the version accepted.
    published.edit(workshop, location="Room 2")
    published.poll()
    assert (published.remote()[key]["summary"], published.remote()[key]["location"]) == ("Workshop (moved)", "Room 2")
    assert published.open_failures(key) == []


def test_a_deleted_event_is_deleted_in_google_and_a_deleted_override_restores_its_instance(
    published: Published,
) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 12), end=_berlin(5, 4, 13))
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    moved = published.event(
        title="Standup (moved)", series=standup, original_start=_berlin(5, 11, 9),
        start=_berlin(5, 11, 10), end=_berlin(5, 11, 10, 45),
    )
    published.poll()
    single, master = event_id(workshop.sqid), event_id(standup.sqid)
    override, instance = f"{master}#{_basic(_berlin(5, 11, 9))}", f"{master}_{_basic(_berlin(5, 11, 9))}"
    sent = published.links()[single].remote_version

    # Only push links name them: both delete, and their links let them go.
    published.delete(workshop)
    published.delete(moved)
    assert published.links()[single].target_object_id is None
    published.poll()

    remote = published.remote()
    assert remote[single]["status"] == "cancelled"
    [delete] = [request for request in published.google.writes() if request.method == "DELETE"]
    assert delete.headers["if-match"] == sent
    assert (remote[instance]["summary"], remote[instance]["start"]["dateTime"]) == (
        "Standup", _berlin(5, 11, 9).isoformat()
    )
    assert remote[master]["status"] != "cancelled"
    links = published.links()
    assert (links[single].status, links[override].status) == (LinkStatus.TOMBSTONE, LinkStatus.TOMBSTONE)
    seen = len(published.google.requests)
    published.poll()
    assert published.google.requests[seen:] == []


def test_a_published_calendar_is_not_deleted_until_it_is_unpublished(published: Published) -> None:
    published.publish()
    published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()

    with system_context(reason="tests.google.publish"), pytest.raises(ValidationError, match="unpublish it"):
        Calendar.objects.get(pk=published.calendar.pk).delete()
    with system_context(reason="tests.google.publish"):
        assert Calendar.objects.filter(pk=published.calendar.pk).exists()
        assert Calendar.objects.get(pk=published.calendar.pk).delete_blocker() == (
            PublishingCalendarBackend.calendar_delete_refusal
        )
    assert [link.target_object_id for link in published.links("calendars").values()] == [str(published.calendar.pk)]


def test_a_delete_its_owner_cascades_to_a_published_calendar_is_refused(published: Published) -> None:
    """Judged at the calendar's own deletion, whatever the delete started from (here its owner's removal)."""

    published.publish()
    published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()

    with system_context(reason="tests.google.publish"):
        calendar = Calendar.objects.get(pk=published.calendar.pk)
        cascade = Collector(using=router.db_for_write(Calendar), origin=published.user)
        cascade.collect([calendar])
        with pytest.raises(ValidationError, match="unpublish it"):
            cascade.delete()
        assert Calendar.objects.filter(pk=calendar.pk).exists()
        assert CalendarEvent.objects.filter(calendar_id=calendar.pk).count() == 1


def test_a_publishing_sources_delete_preview_refuses_the_published_calendar_its_removal_cascades_to(
    published: Published,
) -> None:
    """A published calendar refuses wherever it sits in the delete; the preview judges it as the cascade it is."""

    published.publish()
    with system_context(reason="tests.google.publish"):
        preview = DeletePreview.from_instance(CalendarSource.objects.get(pk=published.source.pk))
    assert PublishingCalendarBackend.calendar_delete_refusal in preview.refusals


def test_judging_a_calendars_deletion_reads_its_sources_backend_key_not_its_source(published: Published) -> None:
    published.publish()
    with system_context(reason="tests.google.publish"):
        calendar = Calendar.objects.get(pk=published.calendar.pk)
        with CaptureQueriesContext(connection) as queries:
            refusal = calendar.delete_blocker()
        assert not Calendar.source.is_cached(calendar)
        loaded = Calendar.objects.select_related("source").get(pk=published.calendar.pk)
        with CaptureQueriesContext(connection) as preloaded:
            assert loaded.delete_blocker() == refusal
    assert refusal == PublishingCalendarBackend.calendar_delete_refusal
    # One read of the source's backend key alone; none once the caller loaded the source.
    assert (len(queries), len(preloaded)) == (1, 0)
    assert "backend_class" in queries[0]["sql"] and '"config"' not in queries[0]["sql"]


def test_a_published_calendar_takes_local_edits_and_its_publisher_states_nothing_about_it(
    published: Published,
) -> None:
    """``direction`` alone decides local edits; a publishing source holds no ``statement_source`` grant."""

    published.publish()
    # One fact: a pulled backend's calendars are replicas, a publishing backend's stay the person's own.
    assert (CalendarSource.is_backend_writable("google"), CalendarSource.is_backend_writable("google_publishing")) == (
        False, True
    )
    assert issubclass(GooglePublishingCalendarBackend, PublishingCalendarBackend)
    assert not issubclass(CalendarBackend, PublishingCalendarBackend)
    with system_context(reason="tests.google.publish"):
        calendar = Calendar.objects.get(pk=published.calendar.pk)
        source = CalendarSource.objects.get(pk=published.source.pk)
        assert calendar.is_writable and source.publishes
        publisher = to_subject_ref(source.integration_ptr)
    # The calendars link names the calendar, yet the publisher may state nothing about it.
    with pytest.raises(PermissionDenied):
        calendar.require_statement_write(publisher)


def test_local_changes_given_keys_read_only_the_events_they_name(published: Published) -> None:
    """Given keys, the projection reads the events (and a named override's series) those keys name, nothing else."""

    published.publish()
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    moved = published.event(
        title="Standup (moved)", series=standup, original_start=_berlin(5, 11, 9),
        start=_berlin(5, 11, 10), end=_berlin(5, 11, 10, 45),
    )
    others = [published.event(title=f"Other {day}", start=_berlin(5, day, 10), end=_berlin(5, day, 11))
              for day in (5, 6, 7)]
    published.poll()
    fresh = published.event(title="New", start=_berlin(5, 8, 10), end=_berlin(5, 8, 11))
    # Not pushed yet: an override of a pushed series, and a new series with its override.
    late = published.event(
        title="Standup (late)", series=standup, original_start=_berlin(5, 18, 9),
        start=_berlin(5, 18, 11), end=_berlin(5, 18, 11, 30),
    )
    retro = published.event(
        title="Retro", start=_berlin(5, 5, 15), end=_berlin(5, 5, 16), recurrence="FREQ=WEEKLY;COUNT=3"
    )
    retro_moved = published.event(
        title="Retro (moved)", series=retro, original_start=_berlin(5, 12, 15),
        start=_berlin(5, 12, 17), end=_berlin(5, 12, 18),
    )
    master = event_id(standup.sqid)
    override, late_key = (f"{master}#{_basic(_berlin(5, day, 9))}" for day in (11, 18))
    retro_key = f"{event_id(retro.sqid)}#{_basic(_berlin(5, 12, 15))}"
    with system_context(reason="tests.google.publish"):
        backend = CalendarSource.objects.get(pk=published.source.pk).backend
        stream = SyncStream.objects.get(integration_id=published.source.pk, key="events")
        every = {change.external_key: change.target.pk for change in backend.local_changes(stream)}
        named = {
            change.external_key: change.target.pk
            for change in backend.local_changes(
                stream, keys=frozenset({override, event_id(fresh.sqid), late_key, retro_key})
            )
        }
        # One override's key selects that override alone, not every override of its series.
        selected = {
            key: set(CalendarEvent.system_queryset().filter(backend._named(stream, frozenset({key}))))
            for key in (override, late_key, retro_key)
        }

    # A full read leaves out the events pushed and unchanged since; a new override still keys under its pushed series.
    assert not {master, override, *(event_id(row.sqid) for row in others)} & every.keys()
    assert every == {
        event_id(fresh.sqid): fresh.pk, late_key: late.pk, event_id(retro.sqid): retro.pk, retro_key: retro_moved.pk,
    }
    # Given keys, the named events are read changed or not: the pushed override among them.
    assert named == {override: moved.pk, event_id(fresh.sqid): fresh.pk, late_key: late.pk, retro_key: retro_moved.pk}
    assert selected == {override: {moved}, late_key: {late}, retro_key: {retro_moved}}


def _written(published: Published, seen: int) -> list[tuple[str, str]]:
    """Return the writes Google received after the first ``seen`` requests, as (method, event id)."""

    return [(request.method, unquote(urlsplit(str(request.url)).path).rsplit("/", 1)[-1])
            for request in published.google.writes()[seen:]]


def test_a_poll_projects_only_the_events_changed_since_their_push(published: Published) -> None:
    published.publish()
    rows = [published.event(title=f"Workshop {day}", start=_berlin(5, day, 10), end=_berlin(5, day, 12))
            for day in (4, 5, 6)]
    keys = [event_id(row.sqid) for row in rows]
    published.poll()
    assert sorted(published.remote()) == sorted(keys)

    # Each event is held at the version its push read: a full read projects none of them.
    assert published.changed() == []
    published.edit(rows[1], location="Hall")
    assert published.changed() == [keys[1]]
    seen = len(published.google.writes())
    published.poll()
    assert _written(published, seen) == [("PATCH", keys[1])]
    assert published.remote()[keys[1]]["location"] == "Hall"
    assert published.changed() == []


def test_a_calendar_zone_change_reads_every_event_again_and_pushes_those_keeping_its_zone(
    published: Published,
) -> None:
    """The zone is part of each event's version: changing it reads every event again without touching one."""

    published.publish()
    floating = published.event(title="Floating", start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    zoned = published.event(title="Tokyo call", start=_berlin(5, 5, 10), end=_berlin(5, 5, 11), timezone="Asia/Tokyo")
    published.poll()
    assert published.changed() == []

    with system_context(reason="tests.google.publish.zone"):
        calendar = Calendar.objects.get(pk=published.calendar.pk)
        calendar.timezone = "America/New_York"
        calendar.save()
    floating_key, zoned_key = event_id(floating.sqid), event_id(zoned.sqid)
    assert published.changed() == sorted([floating_key, zoned_key])
    seen = len(published.google.writes())
    published.poll()

    # Only the event keeping the calendar's zone projects differently; the other is settled at its new version.
    assert _written(published, seen) == [("PATCH", floating_key)]
    assert published.remote()[floating_key]["start"]["timeZone"] == "America/New_York"
    assert published.remote()[zoned_key]["start"]["timeZone"] == "Asia/Tokyo"
    assert published.changed() == []


def test_events_touched_without_a_published_change_are_read_once_then_settled_in_one_statement(
    published: Published,
) -> None:
    published.publish()
    rows = [published.event(title=f"Workshop {day}", start=_berlin(5, day, 10), end=_berlin(5, day, 12))
            for day in (4, 5)]
    keys = sorted(event_id(row.sqid) for row in rows)
    published.poll()
    for row in rows:
        published.edit(row, conference_url="https://meet.example.com/workshop")
    assert published.changed() == keys
    seen = len(published.google.writes())
    with CaptureQueriesContext(connection) as queries:
        assert published.push() == 0
    assert _written(published, seen) == []
    # The batch's links advance together, each conditionally on its base.
    assert len([query for query in queries.captured_queries if 'SET "local_version"' in query["sql"]]) == 1
    assert published.changed() == []

    # A settle is conditional on the base it compared: a link whose base moved since keeps its version.
    workshop, key = rows[0], event_id(rows[0].sqid)
    stale = published.links()[key]
    published.edit(workshop, location="Hall")
    published.poll()
    held = published.links()[key].local_version
    with system_context(reason="tests.google.publish.settle"):
        change = LocalChange(key, {}, target=workshop, local_version="stale")
        assert RecordLink.objects.settle(published.events_stream(), [(stale, change)]) == 0
    assert published.links()[key].local_version == held != stale.local_version


def test_an_edit_committed_after_the_push_read_its_event_is_the_next_push(published: Published) -> None:
    """The push holds the version it read, not the row's version when it binds: a later edit is still pushed."""

    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    key = event_id(workshop.sqid)
    published.poll()
    published.edit(workshop, location="Hall")
    # The patch lands as a later edit commits: after the push read the event, before it binds it.
    published.google.before_patch = lambda: published.edit(workshop, title="Workshop (renamed)")

    published.poll()
    assert (published.remote()[key]["summary"], published.remote()[key]["location"]) == ("Workshop", "Hall")
    assert published.changed() == [key]
    published.poll()
    assert (published.remote()[key]["summary"], published.remote()[key]["location"]) == ("Workshop (renamed)", "Hall")


def test_without_history_capture_every_event_is_read(published: Published, settings: Any) -> None:
    """No version is exact while capture is off: a full read projects every event, as before versions."""

    published.publish()
    rows = [published.event(title=title, start=_berlin(5, 4, 10), end=_berlin(5, 4, 12)) for title in ("One", "Two")]
    published.poll()
    assert published.changed() == []
    settings.SIMPLE_HISTORY_ENABLED = False
    assert published.changed() == sorted(event_id(row.sqid) for row in rows)


def test_a_write_that_skipped_history_capture_is_pushed_by_the_streams_sweep(
    published: Published, settings: Any
) -> None:
    """No version names a write that skipped capture: polls skip it until the stream's sweep compares every event."""

    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    key = event_id(workshop.sqid)
    published.poll()
    settings.SIMPLE_HISTORY_ENABLED = False
    published.edit(workshop, location="Hall")
    settings.SIMPLE_HISTORY_ENABLED = True
    seen = len(published.google.writes())
    published.poll()
    assert _written(published, seen) == []

    published.rewind_sweep()
    assert published.changed() == [key]
    published.poll()
    assert _written(published, seen) == [("PATCH", key)]
    assert published.remote()[key]["location"] == "Hall"
    # The push ran through every event, which completes the push stream's sweep.
    assert not published.events_stream().sweep_due()
    assert published.changed() == []


def test_a_publishing_stream_sweeps_hourly_and_its_polls_within_the_hour_are_narrowed(
    published: Published, settings: Any
) -> None:
    """The sweep's full compare runs hourly; each poll before it reads only the events changed since their push."""

    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    key = event_id(workshop.sqid)
    published.poll()
    with system_context(reason="tests.google.publish.sweep"):
        streams = SyncStream.objects.filter(integration_id=published.source.pk)
        intervals = {row.key: row.reconcile_interval for row in streams}
    assert (intervals, published.source.poll_interval) == (
        {"calendars": timedelta(hours=1), "events": timedelta(hours=1)}, 300
    )
    # A write no version names: only the sweep's full compare reads it.
    settings.SIMPLE_HISTORY_ENABLED = False
    published.edit(workshop, location="Hall")
    settings.SIMPLE_HISTORY_ENABLED = True
    seen = len(published.google.writes())

    published.rewind_sweep(by=timedelta(minutes=55))  # Eleven poll intervals after the sweep, within its hour.
    assert published.changed() == []
    published.poll()
    assert _written(published, seen) == []

    published.rewind_sweep(by=timedelta(minutes=6))  # Past the hour: the next push compares every event.
    assert published.changed() == [key]
    published.poll()
    assert _written(published, seen) == [("PATCH", key)]
    assert not published.events_stream().sweep_due()


def test_an_event_written_before_its_history_is_baselined_then_settled(published: Published, settings: Any) -> None:
    """A row without a version is read until a push baselines it; read once more at that version, it settles."""

    published.publish()
    settings.SIMPLE_HISTORY_ENABLED = False
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    settings.SIMPLE_HISTORY_ENABLED = True
    key = event_id(workshop.sqid)
    published.poll()
    assert key in published.remote()
    assert published.changed() == [key]

    seen = len(published.google.writes())
    published.poll()
    with system_context(reason="tests.google.publish.baseline"):
        [baseline] = CalendarEvent.history.filter(id=workshop.pk)
    assert (baseline.history_type, baseline.history_change_reason) == ("~", BASELINE_REASON)
    assert published.changed() == [key]
    published.poll()
    assert _written(published, seen) == []
    assert published.changed() == []


def test_a_local_version_stays_within_its_column_and_a_longer_one_is_refused_before_any_write(
    published: Published,
) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()
    with system_context(reason="tests.google.publish.version"):
        events = CalendarEvent.system_queryset().filter(pk=workshop.pk)
        [version] = RecordLink.objects.with_local_versions(events, context="Zone/" * 200).values_list(
            "local_version", flat=True
        )
    assert version is not None and len(version) <= LOCAL_VERSION_LENGTH

    class Overlong:
        """An adapter yielding a version no link can hold."""

        def local_changes(self, stream: Any, *, keys: frozenset[str] | None = None) -> Iterator[LocalChange]:
            yield LocalChange("overlong", {}, local_version="v" * (LOCAL_VERSION_LENGTH + 1))

    seen = len(published.google.writes())
    with system_context(reason="tests.google.publish.version"), pytest.raises(AdapterContractError):
        list(push_candidates(published.events_stream(), cast(Any, Overlong()), None))
    assert _written(published, seen) == []


def test_the_published_projection_is_pinned_to_the_events_mapping_version(published: Published) -> None:
    """A push reads only the events changed since their push: a change to this output raises the version with it."""

    published.publish()
    series = published.event(
        title="Standup", description="Daily", location="Room 1", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30),
        recurrence="BYDAY=MO,WE;FREQ=WEEKLY;COUNT=10", timezone="Asia/Tokyo",
    )
    day = published.event(
        title="Offsite", start=_berlin(5, 6, 0), end=_berlin(5, 7, 0), all_day=True, transparency="free",
        visibility="private",
    )
    published.poll()
    version = GooglePublishingCalendarBackend.events_mapping_version
    assert published.events_stream().mapping_version == version
    with system_context(reason="tests.google.publish.pinned"):
        stored = {row.pk: row for row in CalendarEvent.system_queryset().filter(pk__in=[series.pk, day.pk])}
    projected = [
        _published(stored[series.pk], stored[series.pk].effective_timezone, stamp="evt_series"),
        _published(stored[day.pk], stored[day.pk].effective_timezone),
    ]

    assert (version, projected) == (1, [
        {
            "title": "Standup", "description": "Daily", "location": "Room 1",
            "start": "2026-05-04T07:00:00+00:00", "end": "2026-05-04T07:30:00+00:00", "all_day": False,
            "status": "confirmed", "transparency": "busy", "visibility": "default",
            "recurrence": "FREQ=WEEKLY;COUNT=10;BYDAY=MO,WE", "timezone": "Asia/Tokyo", "stamp": "evt_series",
        },
        {
            "title": "Offsite", "description": "", "location": "",
            "start": "2026-05-05T22:00:00+00:00", "end": "2026-05-06T22:00:00+00:00", "all_day": True,
            "status": "confirmed", "transparency": "free", "visibility": "private",
            "recurrence": "", "timezone": "Europe/Berlin", "stamp": "",
        },
    ])


def test_an_events_version_names_the_zone_its_projection_falls_back_to(published: Published, settings: Any) -> None:
    """A push's version and its projection read one zone, the calendar's, else the project's: they cannot drift."""

    published.publish()
    floating = published.event(title="Floating", start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    zoned = published.event(title="Tokyo call", start=_berlin(5, 5, 10), end=_berlin(5, 5, 11), timezone="Asia/Tokyo")
    published.poll()
    for calendar_zone, kept in (("Europe/Berlin", "Europe/Berlin"), ("", settings.TIME_ZONE)):
        with system_context(reason="tests.google.publish.zone"):
            calendar = Calendar.objects.get(pk=published.calendar.pk)
            calendar.timezone = calendar_zone
            calendar.save()
        published.rewind_sweep()
        stream = published.events_stream()
        with system_context(reason="tests.google.publish.zone"):
            backend = CalendarSource.objects.get(pk=published.source.pk).backend
            changes = {change.target.pk: change for change in backend.local_changes(stream)}
            rows = CalendarEvent.system_queryset().filter(pk__in=[floating.pk, zoned.pk])
            versions = RecordLink.objects.with_local_versions(rows, context=kept).values_list("pk", "local_version")

        assert {pk: change.projection["timezone"] for pk, change in changes.items()} == {
            floating.pk: kept, zoned.pk: "Asia/Tokyo"
        }
        # Each version is the row's under exactly the zone a zone-less event projects.
        assert {pk: change.local_version for pk, change in changes.items()} == dict(versions)


def test_keeping_angees_side_restores_an_event_cancelled_in_google(published: Published) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()
    key = event_id(workshop.sqid)
    published.google.edit(ROOM, key, status="cancelled")
    published.edit(workshop, title="Workshop (moved)")
    published.poll()
    assert published.open_failures(key) == [(SyncFailureKind.CONFLICT, "remote_version_changed")]

    # Google still has the cancelled event and its ETag: keeping Angee's side writes it back, confirmed.
    published.resolve(key, ConflictKeep.LOCAL)

    assert (published.remote()[key]["status"], published.remote()[key]["summary"]) == ("confirmed", "Workshop (moved)")
    assert published.open_failures(key) == []


def test_keeping_google_on_an_event_it_cancelled_accepts_it_and_a_later_local_edit_restores_it(
    published: Published,
) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()
    key = event_id(workshop.sqid)
    published.google.edit(ROOM, key, status="cancelled")
    published.edit(workshop, title="Workshop (moved)")
    published.poll()
    assert published.open_failures(key) == [(SyncFailureKind.CONFLICT, "remote_version_changed")]

    # The cancelled event is Google's live version, with its ETag: no tombstone, so nothing is created again later.
    published.resolve(key, ConflictKeep.REMOTE)
    link = published.links()[key]
    assert (link.status, link.remote_version) == (LinkStatus.CURRENT, published.remote()[key]["etag"])
    seen = len(published.google.writes())
    published.poll()
    assert published.google.writes()[seen:] == []

    published.edit(workshop, location="Hall")
    published.poll()
    remote = published.remote()[key]
    assert (remote["status"], remote["summary"], remote["location"]) == ("confirmed", "Workshop (moved)", "Hall")
    assert [request.method for request in published.google.writes()[seen:]] == ["PATCH"]


def test_an_unsubscribe_during_a_push_ends_its_writes_and_binds_nothing(
    published: Published, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    published.publish()
    published.poll()
    first = published.event(title="First", start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.event(title="Second", start=_berlin(5, 5, 10), end=_berlin(5, 5, 12))

    def unsubscribe() -> None:
        with system_context(reason="tests.google.publish.unsubscribe"):
            CalendarSource.objects.get(pk=published.source.pk).unsubscribe()
        purge_unsubscribed_sources()

    published.google.before_insert = unsubscribe
    # The first insert lands as the source is unsubscribed and purged: its generation is gone, so it binds nothing.
    with pytest.raises(BridgeSyncError):
        published.poll()

    assert len([request for request in published.google.writes() if request.method == "POST"]) == 1
    with system_context(reason="tests.google.publish"):
        assert Calendar.objects.get(pk=published.calendar.pk).source_id is None
        assert CalendarEvent.objects.filter(pk=first.pk).exists()
        assert all(link.target_object_id is None for link in published.links().values())


def test_an_unsubscribed_source_writes_nothing(published: Published, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    published.publish()
    published.poll()
    published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    with system_context(reason="tests.google.publish"):
        source = CalendarSource.objects.get(pk=published.source.pk)
        adapter = source.capability_impl
        stream = SyncStream.objects.get(integration_id=published.source.pk, key="events")
        # Unsubscribed while its push runs, before its purge: the push writes nothing more.
        source.unsubscribe()
    seen = len(published.google.requests)

    with pytest.raises(IntegrationError, match="unsubscribed"):
        push_stream(stream, adapter)

    assert published.google.requests[seen:] == []


@pytest.mark.parametrize("cancelled", [False, True], ids=["moved", "cancelled"])
def test_an_instance_write_that_landed_before_a_crash_is_adopted(published: Published, cancelled: bool) -> None:
    published.publish()
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    published.poll()
    fields = {"status": "cancelled", "start": _berlin(5, 11, 9), "end": _berlin(5, 11, 9, 30)} if cancelled else {
        "title": "Standup (moved)", "start": _berlin(5, 11, 10), "end": _berlin(5, 11, 10, 45)
    }
    published.event(**{"title": "Standup", **fields, "series": standup, "original_start": _berlin(5, 11, 9)})
    published.google.lost_patches = 1
    with pytest.raises(BridgeSyncError):
        published.poll()

    published.poll()

    override = f"{event_id(standup.sqid)}#{_basic(_berlin(5, 11, 9))}"
    assert published.open_failures(override) == []
    assert len([request for request in published.google.writes() if request.method == "PATCH"]) == 1
    assert published.links()[override].status == LinkStatus.CURRENT


def test_a_calendar_google_lost_fails_the_push_and_an_event_it_lost_is_that_events_conflict(
    published: Published,
) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    talk = published.event(title="Talk", start=_berlin(5, 5, 10), end=_berlin(5, 5, 12))
    published.poll()
    del published.remote()[event_id(talk.sqid)]
    published.edit(talk, location="Hall")
    published.edit(workshop, location="Hall")
    published.poll()
    assert published.open_failures(event_id(talk.sqid)) == [(SyncFailureKind.CONFLICT, "remote_deleted")]
    assert published.remote()[event_id(workshop.sqid)]["location"] == "Hall"

    # The calendar itself is gone: one failure of its push, read once, and no event marked.
    del published.google.calendars[ROOM]
    published.edit(workshop, location="Annex")
    with pytest.raises(BridgeSyncError, match="no longer serves this calendar"):
        published.poll()
    assert published.open_failures(event_id(workshop.sqid)) == []


def test_a_moved_series_carries_its_pushed_override_to_its_new_instance(published: Published) -> None:
    published.publish()
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    moved = published.event(
        title="Standup (moved)", series=standup, original_start=_berlin(5, 11, 9),
        start=_berlin(5, 11, 10), end=_berlin(5, 11, 10, 45),
    )
    published.poll()
    master = event_id(standup.sqid)
    before = f"{master}#{_basic(_berlin(5, 11, 9))}"

    # Only pushed, the override is no sync's to hold: the series moving an hour later carries it.
    published.edit(standup, start=_berlin(5, 4, 10), end=_berlin(5, 4, 10, 30))
    with system_context(reason="tests.google.publish"):
        assert CalendarEvent.objects.get(pk=moved.pk).original_start == _berlin(5, 11, 10)
    published.poll()

    after = f"{master}#{_basic(_berlin(5, 11, 10))}"
    links = published.links()
    assert (links[before].status, links[after].target_object_id) == (LinkStatus.TOMBSTONE, str(moved.pk))
    assert published.remote()[f"{master}_{_basic(_berlin(5, 11, 10))}"]["summary"] == "Standup (moved)"
    assert published.open_failures(after) == []


@pytest.mark.parametrize("written", ["inserted", "patched"])
def test_an_event_deleted_while_its_push_writes_it_is_removed_from_google_by_the_next_push(
    published: Published, written: str
) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    key = event_id(workshop.sqid)
    if written == "patched":
        published.poll()
        published.edit(workshop, location="Hall")
        published.google.before_patch = lambda: published.delete(workshop)
    else:
        published.google.before_insert = lambda: published.delete(workshop)

    # The write lands as the event goes: its link binds no deleted row.
    published.poll()
    assert (published.links()[key].target_object_id, published.remote()[key]["status"]) == (None, "confirmed")

    published.poll()
    assert published.remote()[key]["status"] == "cancelled"
    assert published.links()[key].status == LinkStatus.TOMBSTONE


@pytest.mark.parametrize("override", ["new", "written"])
def test_a_series_moved_while_its_override_is_pushed_leaves_no_duplicate_instance(
    published: Published, override: str
) -> None:
    """The override's link binds only the key the override still has under its row's lock, written before or not."""

    published.publish()
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    if override == "new":
        # The series is in Google; its override is not, and its first push observes an unbound link.
        published.poll()
    moved = published.event(
        title="Standup (moved)", series=standup, original_start=_berlin(5, 11, 9),
        start=_berlin(5, 11, 10), end=_berlin(5, 11, 10, 45), location="Hall" if override == "new" else "",
    )
    if override == "written":
        published.poll()
        published.edit(moved, location="Hall")
    master = event_id(standup.sqid)
    before, after = (f"{master}#{_basic(_berlin(5, 11, hour))}" for hour in (9, 10))
    # The override's patch lands as its series moves an hour later, carrying it to another instance.
    published.google.before_patch = lambda: published.edit(standup, start=_berlin(5, 4, 10), end=_berlin(5, 4, 10, 30))

    published.poll()
    assert published.links()[before].target_object_id is None
    published.poll()

    links = published.links()
    assert [key for key, link in links.items() if link.target_object_id == str(moved.pk)] == [after]
    assert links[before].status == LinkStatus.TOMBSTONE
    remote = published.remote()
    # The old instance is the series' own again; the override lives only at its new instance.
    assert remote[f"{master}_{_basic(_berlin(5, 11, 9))}"]["summary"] == "Standup"
    assert remote[f"{master}_{_basic(_berlin(5, 11, 10))}"]["location"] == "Hall"


def test_a_row_released_after_its_push_read_it_is_not_written_and_its_removal_follows(published: Published) -> None:
    """A push re-reads each link before writing it: one released since its batch read it writes nothing stale."""

    published.publish()
    rows = [published.event(title=title, start=_berlin(5, 4, 10), end=_berlin(5, 4, 12)) for title in ("One", "Two")]
    published.poll()
    (earlier_key, earlier), (later_key, later) = sorted((event_id(row.sqid), row) for row in rows)
    for row in (earlier, later):
        published.edit(row, location="Hall")
    # The first write lands as the second row is deleted, after the push read both.
    published.google.before_patch = lambda: published.delete(later)
    seen = len(published.google.writes())

    published.poll()

    written = [(request.method, unquote(urlsplit(str(request.url)).path).rsplit("/", 1)[-1])
               for request in published.google.writes()[seen:]]
    assert written == [("PATCH", earlier_key)]
    assert published.links()[later_key].target_object_id is None
    published.poll()
    assert published.remote()[later_key]["status"] == "cancelled"
    assert published.links()[later_key].status == LinkStatus.TOMBSTONE


def test_restoring_an_instance_google_cancelled_meanwhile_is_a_held_conflict(published: Published) -> None:
    """A restore adopts only a gone instance or one holding the series' own; a cancelled one is a remote edit."""

    published.publish()
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    moved = published.event(
        title="Standup (moved)", series=standup, original_start=_berlin(5, 11, 9),
        start=_berlin(5, 11, 10), end=_berlin(5, 11, 10, 45),
    )
    published.poll()
    master = event_id(standup.sqid)
    key, written = f"{master}#{_basic(_berlin(5, 11, 9))}", f"{master}_{_basic(_berlin(5, 11, 9))}"
    published.google.edit(ROOM, written, status="cancelled")
    published.delete(moved)

    published.poll()

    assert published.open_failures(key) == [(SyncFailureKind.CONFLICT, "remote_version_changed")]
    assert published.links()[key].status != LinkStatus.TOMBSTONE
    assert published.remote()[written]["status"] == "cancelled"


@pytest.mark.parametrize("case", ["lost-delete", "lost-restore", "edited-in-google"])
def test_a_removal_that_landed_before_its_answer_was_lost_is_done_and_a_remote_edit_is_held(
    published: Published, case: str
) -> None:
    published.publish()
    workshop = published.event(start=_berlin(5, 4, 12), end=_berlin(5, 4, 13))
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    moved = published.event(
        title="Standup (moved)", series=standup, original_start=_berlin(5, 11, 9),
        start=_berlin(5, 11, 10), end=_berlin(5, 11, 10, 45),
    )
    published.poll()
    master = event_id(standup.sqid)
    key, written = (
        (f"{master}#{_basic(_berlin(5, 11, 9))}", f"{master}_{_basic(_berlin(5, 11, 9))}")
        if case == "lost-restore" else (event_id(workshop.sqid),) * 2
    )
    if case == "edited-in-google":
        published.google.edit(ROOM, written, summary="Workshop (Google)")
        published.delete(workshop)
        published.poll()
        # Google changed it since Angee wrote it: deleting it is a held conflict, and Google keeps its edit.
        assert published.open_failures(key) == [(SyncFailureKind.CONFLICT, "remote_version_changed")]
        assert published.remote()[written]["status"] == "confirmed"
        # Keeping Google's side keeps its event, which no local row names any more: Angee stops managing it.
        published.resolve(key, ConflictKeep.REMOTE)
        seen = len(published.google.writes())
        published.poll()
        assert (published.open_failures(key), published.google.writes()[seen:]) == ([], [])
        assert (published.remote()[written]["summary"], published.links()[key].target_object_id) == (
            "Workshop (Google)", None
        )
        return

    published.delete(moved if case == "lost-restore" else workshop)
    if case == "lost-restore":
        published.google.lost_patches = 1
    else:
        published.google.lost_deletes = 1
    with pytest.raises(BridgeSyncError):
        published.poll()

    # The retry finds the removal already landed: Google answers 410 for the deleted event, 412 for the restored
    # instance, which already holds the series' own.
    published.poll()

    assert (published.links()[key].status, published.open_failures(key)) == (LinkStatus.TOMBSTONE, [])
    remote = published.remote()[written]
    assert remote["status"] == "cancelled" if case == "lost-delete" else remote["summary"] == "Standup"


def test_an_event_switched_from_all_day_to_timed_clears_its_date(published: Published) -> None:
    published.publish()
    day = published.event(all_day=True, start=_berlin(5, 4, 0), end=_berlin(5, 5, 0))
    published.poll()
    key = event_id(day.sqid)
    assert "date" in published.remote()[key]["start"]

    published.edit(day, all_day=False, start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    published.poll()

    [patch] = [json.loads(request.content) for request in published.google.writes() if request.method == "PATCH"]
    assert patch["start"]["date"] is None
    assert published.remote()[key]["start"] == {"dateTime": _berlin(5, 4, 10).isoformat(), "timeZone": "Europe/Berlin"}


def test_a_lost_series_create_is_adopted_though_its_instances_carry_its_stamp(published: Published) -> None:
    published.publish()
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    published.google.lost_inserts = 1
    published.google.stamped_instances = True
    with pytest.raises(BridgeSyncError):
        published.poll()

    published.poll()

    key = event_id(standup.sqid)
    assert published.open_failures(key) == []
    assert published.links()[key].status == LinkStatus.CURRENT


def test_a_delegated_service_account_key_cannot_publish(published: Published) -> None:
    delegated = create_jwt_bearer("room-delegated", google_key_file(subject="person@example.test"), user=published.user)
    with actor_context(published.user), pytest.raises(ValidationError, match="without delegation"):
        connect_google_calendar_publishing(published.user, delegated)


def test_one_remote_calendar_is_published_by_one_source(published: Published) -> None:
    published.publish(ROOM)
    second_key = create_jwt_bearer("room-writer-2", google_key_file(), user=published.user)
    with actor_context(published.user):
        second = connect_google_calendar_publishing(published.user, second_key)
    with system_context(reason="tests.google.publish"):
        person = Person.objects.create(display_name="Room 1, again")
        other = Calendar.objects.create(party=person, name="Room 1, again", owner=published.user)
    with pytest.raises(ValidationError, match="Another calendar source already publishes to that calendar"):
        second.publish(other, ROOM)
    second.publish(other, OTHER_ROOM)


def test_a_push_stops_between_events_at_the_sync_deadline(published: Published) -> None:
    published.publish()
    published.poll()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    with system_context(reason="tests.google.publish"):
        stream = SyncStream.objects.get(integration_id=published.source.pk, key="events")
        adapter = CalendarSource.objects.get(pk=published.source.pk).capability_impl
    with sync_deadline_context(monotonic() - 1):
        assert push_stream(stream, adapter).count == 0
    assert published.google.requests == []
    assert event_id(workshop.sqid) not in published.links()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required.")
def test_moving_a_series_waits_on_an_override_a_push_is_binding_then_releases_its_link(published: Published) -> None:
    """A push binds an override's link under the override's row lock; the series move waits, then lets the link go."""

    published.publish()
    standup = published.event(
        title="Standup", start=_berlin(5, 4, 9), end=_berlin(5, 4, 9, 30), recurrence="FREQ=WEEKLY;COUNT=4"
    )
    published.poll()
    moved = published.event(
        title="Standup (moved)", series=standup, original_start=_berlin(5, 11, 9),
        start=_berlin(5, 11, 10), end=_berlin(5, 11, 10, 45),
    )
    before = f"{event_id(standup.sqid)}#{_basic(_berlin(5, 11, 9))}"

    def move() -> None:
        published.edit(standup, start=_berlin(5, 4, 10), end=_berlin(5, 4, 10, 30))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with system_context(reason="tests.google.publish"), transaction.atomic():
            stream = SyncStream.objects.get(integration_id=published.source.pk, key="events")
            link = RecordLink.objects.observe(stream, before)
            # As the push reflecting the override's first write: its row, then its link.
            assert RecordLink.objects.lock_target(CalendarEvent.objects.get(pk=moved.pk))
            RecordLink.objects.bind_target(link, CalendarEvent.objects.get(pk=moved.pk))
            contender, pid = submit(pool, move)
            wait_for_lock(pid, contender)
        contender.result(timeout=10)

    with system_context(reason="tests.google.publish"):
        assert RecordLink.objects.get(pk=link.pk).target_object_id is None
        assert CalendarEvent.objects.get(pk=moved.pk).original_start == _berlin(5, 11, 10)


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required.")
def test_two_racing_publishes_of_one_calendar_bind_it_once(published: Published) -> None:
    second_key = create_jwt_bearer("room-writer-2", google_key_file(), user=published.user)
    with actor_context(published.user):
        second = connect_google_calendar_publishing(published.user, second_key)

    def contend() -> Any:
        return second.publish(published.calendar, OTHER_ROOM)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            # The first publish holds the calendar's row until this block commits.
            published.publish(ROOM)
            contender, pid = submit(pool, contend)
            wait_for_lock(pid, contender)
        with pytest.raises(ValidationError, match="Another calendar source"):
            contender.result(timeout=10)

    with system_context(reason="tests.google.publish"):
        assert Calendar.objects.get(pk=published.calendar.pk).source_id == published.source.pk
        bound = RecordLink.objects.filter(stream__key="calendars", target_object_id=str(published.calendar.pk))
        assert [link.stream.integration_id for link in bound] == [published.source.pk]


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required.")
def test_two_sources_racing_to_publish_to_one_remote_calendar_bind_it_once(published: Published) -> None:
    second_key = create_jwt_bearer("room-writer-2", google_key_file(), user=published.user)
    with actor_context(published.user):
        second = connect_google_calendar_publishing(published.user, second_key)
    with system_context(reason="tests.google.publish"):
        person = Person.objects.create(display_name="Room 1, again")
        other = Calendar.objects.create(party=person, name="Room 1, again", owner=published.user)

    def contend() -> Any:
        return second.publish(other, ROOM)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            # The first publish holds the vendor's row until this block commits.
            published.publish(ROOM)
            contender, pid = submit(pool, contend)
            wait_for_lock(pid, contender)
        with pytest.raises(ValidationError, match="Another calendar source already publishes"):
            contender.result(timeout=10)

    with system_context(reason="tests.google.publish"):
        bound = RecordLink.objects.filter(stream__key="calendars", external_key=ROOM).exclude(target_object_id=None)
        assert [link.stream.integration_id for link in bound] == [published.source.pk]


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required.")
def test_a_publish_holding_its_vendor_lets_another_source_of_that_vendor_connect(published: Published) -> None:
    """The publish's no-key vendor lock serializes publishes only: a new row naming the vendor never waits on it."""

    key = create_jwt_bearer("room-writer-3", google_key_file(), user=published.user)

    def connect() -> Any:
        with actor_context(published.user):
            return connect_google_calendar_publishing(published.user, key)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            published.publish(ROOM)
            contender, _pid = submit(pool, connect)
            # The vendor's row is still held: the new source's foreign key check does not wait on it.
            connected = contender.result(timeout=10)

    with system_context(reason="tests.google.publish"):
        assert CalendarSource.objects.get(pk=connected.pk).vendor_id == CalendarSource.objects.get(
            pk=published.source.pk
        ).vendor_id


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required.")
def test_an_edit_the_push_waits_on_to_bind_its_event_is_the_next_push(published: Published) -> None:
    """An edit holding the event's row while the push writes it commits first; the push holds the version it read."""

    published.publish()
    workshop = published.event(start=_berlin(5, 4, 10), end=_berlin(5, 4, 12))
    key = event_id(workshop.sqid)
    published.poll()
    published.edit(workshop, location="Hall")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            # A later edit holds the event's row: the push reads "Hall" committed, writes it, then waits to bind it.
            published.edit(workshop, title="Workshop (renamed)")
            contender, pid = submit(pool, published.push)
            wait_for_lock(pid, contender)
            assert (published.remote()[key]["summary"], published.remote()[key]["location"]) == ("Workshop", "Hall")
        assert contender.result(timeout=10) == 1

    # The edit committed after the push read the event: its version is not the one held, so the next push writes it.
    assert published.changed() == [key]
    published.poll()
    assert (published.remote()[key]["summary"], published.remote()[key]["location"]) == ("Workshop (renamed)", "Hall")
