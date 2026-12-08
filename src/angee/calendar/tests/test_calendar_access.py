"""Who may do what with a calendar: the decision table, then each enforcement point.

``calendar/calendar`` is the access root. Its owner and managers share it;
editors write it and viewers read it. Private events require write on the calendar.
The company arm is a consumer's and is proved on a host that composes it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import PermissionDenied, actor_context, system_context
from rebac.testing import assert_decisions

from angee.base.testing.permissions import seat_cells
from angee.calendar import schema as calendar_schema
from angee.calendar.models import OVERLAP_MESSAGE, EventTransparency, EventVisibility
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_platform_admin, create_user

Calendar = apps.get_model("calendar", "Calendar")
CalendarEvent = apps.get_model("calendar", "CalendarEvent")
EventAttendee = apps.get_model("calendar", "EventAttendee")
Handle = apps.get_model("parties", "Handle")
Organization = apps.get_model("parties", "Organization")
Person = apps.get_model("parties", "Person")

SEATS = ("holder", "reader", "editor", "stranger", "admin")


def _utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 7, day, hour, minute, tzinfo=UTC)


@pytest.fixture
def world(db: None) -> SimpleNamespace:
    """An owned calendar shared with a viewer and editor, with one event per visibility."""

    del db
    with system_context(reason="tests.calendar.access.setup"):
        actors = {seat: create_user(f"cal_{seat}") for seat in SEATS if seat != "admin"}
        person = Person.objects.for_user(actors["holder"])
        # A system-created calendar gives its holder an explicit editor share.
        held = Calendar.objects.create(party=person, name="Held")
    with actor_context(actors["holder"]):
        calendar = Calendar.objects.create(party=person, name="Holder")
    with system_context(reason="tests.calendar.access.setup"):
        events = {
            visibility.value: CalendarEvent.objects.create(
                calendar=calendar, title=f"{visibility.value} meeting", visibility=visibility,
                start=_utc(13, hour), end=_utc(13, hour, 30),
            )
            for visibility, hour in (
                (EventVisibility.DEFAULT, 9), (EventVisibility.PRIVATE, 11), (EventVisibility.PUBLIC, 14),
            )
        }
        free = CalendarEvent.objects.create(
            calendar=calendar, title="Lunch", transparency=EventTransparency.FREE, start=_utc(13, 12), end=_utc(13, 13),
        )
        attendee = EventAttendee.objects.create(
            event=events["default"], handle=Handle.objects.create(platform="email", value="guest@example.test"),
        )
    actors["admin"] = create_platform_admin("cal_admin")
    shared = _as(actors["holder"], calendar)
    for relation, seat in (("viewer", "reader"), ("editor", "editor")):
        shared.grant_record_access(relation, actors[seat])
    _as(actors["admin"], held).grant_record_access("editor", actors["holder"])
    return SimpleNamespace(calendar=calendar, held=held, free=free, attendee=attendee, **actors, **events)


def _as(actor: Any, calendar: Any) -> Any:
    """Load ``calendar`` as ``actor`` reads it, so its verbs check that actor."""

    with actor_context(actor):
        return Calendar.objects.with_actor(actor).get(pk=calendar.pk)


def test_the_calendar_decision_table(world: SimpleNamespace) -> None:
    w = world
    actor = lambda seat: getattr(w, seat)  # noqa: E731
    rows = [
        (w.calendar, "read", "holder reader editor admin", "stranger"),
        (w.calendar, "write", "holder editor admin", "reader stranger"),
        # The holder created this calendar, so it is also its owner.
        (w.calendar, "share", "holder admin", "reader editor stranger"),
        (w.calendar, "delete", "holder admin", "reader editor stranger"),
        (w.calendar, "manage", "holder admin", "reader editor stranger"),
        # The holder's editor share writes without management authority.
        (w.held, "write", "holder admin", "reader editor stranger"),
        (w.held, "share", "admin", "holder reader editor stranger"),
        (w.held, "manage", "admin", "holder reader editor stranger"),
        (w.default, "read", "holder reader editor admin", "stranger"),
        (w.private, "read", "holder editor admin", "reader stranger"),
        (w.public, "read", "holder reader editor admin", "stranger"),
        (w.default, "write", "holder editor admin", "reader stranger"),
        (w.attendee, "read", "holder reader editor admin", "stranger"),
        (w.attendee, "write", "holder editor admin", "reader stranger"),
        # An attendee does not lend access to its contact.
        (w.attendee.handle, "read", "admin", "holder reader editor stranger"),
    ]

    assert_decisions(
        checks=seat_cells(actor, *rows),
        accessible=[
            (w.reader, "read", CalendarEvent, {w.default, w.public, w.free}),
        ],
    )




def test_the_creator_owns_a_calendar_and_ownership_transfers(db: None) -> None:
    del db
    with system_context(reason="tests.calendar.access.setup"):
        founder, successor, outsider = (create_user(f"cal_{name}") for name in ("founder", "successor", "outsider"))
    with actor_context(founder):
        organization = Organization.objects.create(display_name="Studio")
        calendar = Calendar.objects.create(party=organization, name="Studio")

    assert calendar.owner_id == founder.pk
    assert list(Calendar.objects.with_actor(founder).filter(pk=calendar.pk)) == [calendar]
    assert list(Calendar.objects.with_actor(outsider).filter(pk=calendar.pk)) == []

    with actor_context(founder):
        Calendar.objects.with_actor(founder).get(pk=calendar.pk).transfer_ownership(successor)

    assert_decisions(
        checks=[
            (successor, "share", calendar, True),
            (successor, "manage", calendar, True),
            (founder, "read", calendar, False),
        ],
    )
    # Members may create a calendar; its party does not lend access to it.
    with actor_context(outsider):
        other = Calendar.objects.create(party=organization, name="Separate")
    assert not other.with_actor(founder).has_access("read")


_OCCURRENCES = """
query ($start: DateTime!, $end: DateTime!) {
  event_occurrences(window_start: $start, window_end: $end) {
    event_sqid calendar title redacted editable
  }
}
"""

_RESCHEDULE = """
mutation ($id: ID!, $start: DateTime!, $end: DateTime!) {
  reschedule_event(id: $id, start: $start, end: $end) { ok message }
}
"""


def _console() -> Any:
    return addon_schema(calendar_schema.schemas, "console")


def test_event_occurrences_are_read_scoped_and_draggable_only_for_writers(world: SimpleNamespace) -> None:
    w = world
    window = {"start": _utc(13, 0).isoformat(), "end": _utc(14, 0).isoformat()}

    def read(seat: str) -> list[dict[str, Any]]:
        return result_data(execute_schema(_console(), _OCCURRENCES, window, user=getattr(w, seat)))["event_occurrences"]

    assert read("stranger") == []
    assert {row["title"] for row in read("reader")} == {"default meeting", "public meeting", "Lunch"}
    assert not any(row["redacted"] for row in read("reader"))
    # Readers see the default, free and public events in full and drag none; writers drag them all.
    assert {row["editable"] for row in read("reader")} == {False}
    assert {row["editable"] for row in read("editor")} == {True}




_INSERT_OVERRIDE = """
mutation ($calendar: ID!, $series: ID!, $original: DateTime!, $start: DateTime!, $end: DateTime!, $key: String) {
  insert_calendar_events_one(object: {
    calendar: $calendar, series: $series, original_start: $original, title: "Moved", start: $start, end: $end
  }, idempotency_key: $key) { id visibility transparency }
}
"""


def _weekly_override(w: SimpleNamespace) -> tuple[CalendarEvent, dict[str, Any]]:
    """A private, free weekly master, and the variables moving its second occurrence without either value."""

    with system_context(reason="tests.calendar.access.setup"):
        master = CalendarEvent.objects.create(
            calendar=w.calendar, title="Weekly", recurrence="FREQ=WEEKLY", visibility=EventVisibility.PRIVATE,
            transparency=EventTransparency.FREE, start=_utc(20, 9), end=_utc(20, 10),
        )
    return master, {
        "calendar": w.calendar.sqid, "series": master.sqid, "original": _utc(27, 9).isoformat(),
        "start": _utc(27, 10).isoformat(), "end": _utc(27, 11).isoformat(),
    }


def test_an_override_inserted_without_visibility_or_transparency_takes_its_masters(world: SimpleNamespace) -> None:
    w = world
    _master, variables = _weekly_override(w)

    inserted = result_data(execute_schema(_console(), _INSERT_OVERRIDE, variables, user=w.holder))
    assert inserted["insert_calendar_events_one"]["visibility"] == "PRIVATE"
    assert inserted["insert_calendar_events_one"]["transparency"] == "FREE"


def test_a_keyed_override_retry_replays_though_its_masters_defaults_were_filled_in(world: SimpleNamespace) -> None:
    """A key holds the request as sent: the defaults the backend fills from the master do not make its retry differ."""

    w = world
    master, variables = _weekly_override(w)
    variables["key"] = "moved-occurrence"

    first = result_data(execute_schema(_console(), _INSERT_OVERRIDE, variables, user=w.holder))

    assert result_data(execute_schema(_console(), _INSERT_OVERRIDE, variables, user=w.holder)) == first
    with system_context(reason="tests.calendar.access.count"):
        assert CalendarEvent._base_manager.filter(series=master).count() == 1


_INSERT = """
mutation ($calendar: ID!, $start: DateTime!, $end: DateTime!) {
  insert_calendar_events_one(object: {calendar: $calendar, title: "Mine", start: $start, end: $end}) { id }
}
"""


def test_a_refused_insert_on_a_refuse_calendar_learns_nothing_of_its_events(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader may not insert; the refusal names no event and does not say the time is taken."""

    w = world
    # The overlap check judges from now: before this July's events.
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 7, 1, tzinfo=UTC))
    with system_context(reason="tests.calendar.access.setup"):
        w.calendar.overlap_policy = "refuse"
        w.calendar.save(update_fields=["overlap_policy", "updated_at"])
    variables = {
        "calendar": w.calendar.sqid, "start": _utc(13, 11, 10).isoformat(), "end": _utc(13, 11, 20).isoformat(),
    }

    refused = execute_schema(_console(), _INSERT, variables, user=w.reader)
    taken = execute_schema(_console(), _INSERT, variables, user=w.editor)

    told = repr(refused.errors) + repr(refused.data)
    assert refused.errors and "private meeting" not in told and OVERLAP_MESSAGE not in told
    # A writer is told the time is taken, still without the other event's title.
    assert taken.errors and OVERLAP_MESSAGE in repr(taken.errors) and "private meeting" not in repr(taken.errors)


@pytest.mark.parametrize(
    ("seat", "recurrence", "moved"),
    [
        pytest.param("editor", "", True, id="a-writer-drags-a-single-event"),
        pytest.param("reader", "", False, id="a-reader-may-not"),
        pytest.param("holder", "FREQ=WEEKLY", False, id="a-recurring-master-is-not-dragged"),
    ],
)
def test_reschedule_event_moves_only_what_the_actor_may_write(
    world: SimpleNamespace, seat: str, recurrence: str, moved: bool,
) -> None:
    w = world
    with system_context(reason="tests.calendar.access.setup"):
        event = CalendarEvent.objects.create(
            calendar=w.calendar, title="Sync", recurrence=recurrence, start=_utc(20, 9), end=_utc(20, 10),
        )
    variables = {"id": event.sqid, "start": _utc(21, 9).isoformat(), "end": _utc(21, 10).isoformat()}

    result = result_data(execute_schema(_console(), _RESCHEDULE, variables, user=getattr(w, seat)))["reschedule_event"]
    with system_context(reason="tests.calendar.access.read"):
        event.refresh_from_db()

    assert result["ok"] is moved
    assert event.start == (_utc(21, 9) if moved else _utc(20, 9))


def test_sharing_requires_management(world: SimpleNamespace) -> None:
    w = world

    with pytest.raises(PermissionDenied):
        _as(w.editor, w.calendar).grant_record_access("viewer", w.stranger)
    _as(w.holder, w.calendar).grant_record_access("viewer", w.stranger)
    with pytest.raises(PermissionDenied):
        _as(w.reader, w.calendar).grant_record_access("editor", w.reader)

    assert list(Calendar.objects.with_actor(w.stranger).filter(pk=w.calendar.pk)) == [w.calendar]


# --- starting an event: which calendar --------------------------------------------

_WRITABLE = """
query { calendars(where: {writable: {_eq: true}}, order_by: [{name: asc}]) { id } }
"""

_ENSURE_PERSONAL = "mutation { ensure_personal_calendar { ok message id } }"

_INSERT_WITHOUT_CALENDAR = """
mutation ($start: DateTime!, $end: DateTime!) {
  insert_calendar_events_one(object: {title: "Unplaced", start: $start, end: $end}) { id }
}
"""


def _writable(actor: Any) -> list[str]:
    rows = result_data(execute_schema(_console(), _WRITABLE, {}, user=actor))["calendars"]
    return [row["id"] for row in rows]


def _insert_without_calendar(actor: Any) -> Any:
    variables = {"start": _utc(22, 9).isoformat(), "end": _utc(22, 10).isoformat()}
    return execute_schema(_console(), _INSERT_WITHOUT_CALENDAR, variables, user=actor)


@pytest.mark.parametrize(
    ("seat", "offered"),
    [
        pytest.param("stranger", (), id="none"),
        pytest.param("reader", (), id="a-reader-is-offered-none"),
        pytest.param("editor", ("calendar",), id="one"),
        pytest.param("holder", ("held", "calendar"), id="two"),
    ],
)
def test_the_event_form_offers_the_calendars_the_actor_may_write(
    world: SimpleNamespace, seat: str, offered: tuple[str, ...],
) -> None:
    """The picker lists writable calendars; the form defaults only when there is exactly one.

    Whatever is offered, an insert without a calendar is refused naming its
    ``calendar`` input: the field is required (``ID!``), which is also what makes
    the form mark it required before it sends anything.
    """

    w = world
    actor = getattr(w, seat)

    assert _writable(actor) == [getattr(w, name).sqid for name in offered]
    refused = _insert_without_calendar(actor)
    assert refused.errors and "required field 'calendar'" in refused.errors[0].message


def test_a_user_without_a_calendar_starts_their_own_once(world: SimpleNamespace) -> None:
    """The verb creates one personal calendar, the user's person's and owned by the user, and then returns it."""

    w = world
    assert _writable(w.stranger) == []

    first = result_data(execute_schema(_console(), _ENSURE_PERSONAL, {}, user=w.stranger))["ensure_personal_calendar"]
    again = result_data(execute_schema(_console(), _ENSURE_PERSONAL, {}, user=w.stranger))["ensure_personal_calendar"]

    assert first["ok"] is True and again["id"] == first["id"]
    assert _writable(w.stranger) == [first["id"]]
    with system_context(reason="tests.calendar.access.read"):
        created = Calendar.objects.get(sqid=first["id"])
        assert Calendar.objects.filter(owner=w.stranger).count() == 1
        assert (created.owner_id, created.party_id) == (w.stranger.pk, Person.objects.get(user=w.stranger).pk)


# --- deleting: the generated delete previews the UI's Delete composes -------------

_DELETE_EVENT = """
mutation ($id: ID!, $confirm: Boolean! = false) {
  calendar_events_delete(id: $id, confirm: $confirm) { has_blockers refusals deleted { label count } }
}
"""

_DELETE_CALENDAR = """
mutation ($id: ID!, $confirm: Boolean! = false) {
  calendars_delete(id: $id, confirm: $confirm) { has_blockers refusals deleted { label count } }
}
"""


def test_calendars_and_events_declare_the_delete_preview_that_offers_delete() -> None:
    resources = {resource.model_label: resource for resource in _console().angee_resources}

    for label, root in (
        ("calendar.Calendar", "calendars_delete"),
        ("calendar.CalendarEvent", "calendar_events_delete"),
    ):
        assert "deletePreview" in resources[label].capabilities
        assert resources[label].as_wire(schema_name="console")["roots"]["deletePreview"] == root


def test_an_events_writer_previews_then_deletes_it_and_a_reader_may_not(world: SimpleNamespace) -> None:
    w = world
    event = {"id": w.default.sqid}

    refused = execute_schema(_console(), _DELETE_EVENT, {**event, "confirm": True}, user=w.reader)
    preview = result_data(execute_schema(_console(), _DELETE_EVENT, event, user=w.editor))["calendar_events_delete"]
    with system_context(reason="tests.calendar.access.read"):
        assert CalendarEvent.objects.filter(pk=w.default.pk).exists()
    confirmed = execute_schema(_console(), _DELETE_EVENT, {**event, "confirm": True}, user=w.editor)

    assert refused.errors
    # The event goes with its attendee.
    assert (preview["has_blockers"], preview["refusals"]) == (False, [])
    assert {group["label"]: group["count"] for group in preview["deleted"]} == {
        "calendar events": 1, "event attendees": 1,
    }
    assert result_data(confirmed)["calendar_events_delete"]["has_blockers"] is False
    with system_context(reason="tests.calendar.access.read"):
        assert not CalendarEvent.objects.filter(pk=w.default.pk).exists()


def test_a_calendars_holder_previews_its_events_going_with_it_and_an_editor_may_not_delete_it(
    world: SimpleNamespace,
) -> None:
    w = world
    calendar = {"id": w.calendar.sqid}

    preview = result_data(execute_schema(_console(), _DELETE_CALENDAR, calendar, user=w.holder))["calendars_delete"]
    refused = execute_schema(_console(), _DELETE_CALENDAR, {**calendar, "confirm": True}, user=w.editor)

    assert (preview["has_blockers"], preview["refusals"]) == (False, [])
    assert {group["label"]: group["count"] for group in preview["deleted"]} == {
        "calendars": 1, "calendar events": 4, "event attendees": 1,
    }
    assert refused.errors
    with system_context(reason="tests.calendar.access.read"):
        assert Calendar.objects.filter(pk=w.calendar.pk).exists()


_INSERT_ALL_DAY = """
mutation ($calendar: ID!, $start: DateTime!, $end: DateTime!) {
  insert_calendar_events_one(object: {calendar: $calendar, title: "Holiday", all_day: true, start: $start, end: $end}) {
    id start end all_day
  }
}
"""


@pytest.mark.parametrize(("zone", "midnight"), [
    # A blank zone is the project's (America/Chicago): the server places the day where the client cannot.
    ("", datetime(2026, 11, 20, 6, tzinfo=UTC)),
    ("Asia/Tokyo", datetime(2026, 11, 19, 15, tzinfo=UTC)),
])
def test_an_all_day_event_written_as_dates_lands_on_midnight_in_its_zone(
    world: SimpleNamespace, zone: str, midnight: datetime
) -> None:
    """A browser in any zone names the days; the event places them at midnight in its calendar's zone."""

    w = world
    with system_context(reason="tests.calendar.access.setup"):
        w.calendar.timezone = zone
        w.calendar.save(update_fields=["timezone", "updated_at"])
    variables = {"calendar": w.calendar.sqid, "start": "2026-11-20", "end": "2026-11-21"}

    inserted = result_data(execute_schema(_console(), _INSERT_ALL_DAY, variables, user=w.holder))

    with system_context(reason="tests.calendar.access.read"):
        event = CalendarEvent.objects.get(sqid=inserted["insert_calendar_events_one"]["id"])
    assert (event.all_day, event.start, event.end) == (True, midnight, midnight + timedelta(days=1))


def test_an_all_day_instant_off_its_zones_midnight_is_still_refused(world: SimpleNamespace) -> None:
    """An offset makes a bound an instant: Tokyo's midnight is not the project zone's, so it is refused, not moved."""

    w = world
    variables = {"calendar": w.calendar.sqid, "start": "2026-11-19T15:00:00Z", "end": "2026-11-20T15:00:00Z"}

    refused = execute_schema(_console(), _INSERT_ALL_DAY, variables, user=w.holder)

    assert refused.errors and "An all-day event starts at midnight in its time zone" in repr(refused.errors)


_EFFECTIVE_TIMEZONE = """
query ($id: String!, $start: DateTime!, $end: DateTime!) {
  calendar_events_by_pk(id: $id) { effective_timezone }
  event_occurrences(window_start: $start, window_end: $end) { event_sqid effective_timezone }
}
"""


@pytest.mark.parametrize(("event_zone", "calendar_zone", "expected"), [
    pytest.param("Asia/Tokyo", "Europe/Berlin", "Asia/Tokyo", id="its-own"),
    pytest.param("", "Europe/Berlin", "Europe/Berlin", id="its-calendars"),
    # The project zone (America/Chicago), which no client surface could otherwise read.
    pytest.param("", "", "America/Chicago", id="the-projects"),
])
def test_an_event_and_its_occurrences_read_its_effective_timezone(
    world: SimpleNamespace, event_zone: str, calendar_zone: str, expected: str,
) -> None:
    """A client reads an all-day event's days in this zone: the event's own, else its calendar's, else the project's."""

    w = world
    with system_context(reason="tests.calendar.access.setup"):
        w.calendar.timezone = calendar_zone
        w.calendar.save(update_fields=["timezone", "updated_at"])
        event = CalendarEvent.objects.create(
            calendar=w.calendar, title="Offsite", timezone=event_zone, start=_utc(22, 9), end=_utc(22, 10),
        )
    variables = {"id": event.sqid, "start": _utc(22, 0).isoformat(), "end": _utc(23, 0).isoformat()}

    read = result_data(execute_schema(_console(), _EFFECTIVE_TIMEZONE, variables, user=w.reader))

    assert read["calendar_events_by_pk"] == {"effective_timezone": expected}
    assert read["event_occurrences"] == [{"event_sqid": event.sqid, "effective_timezone": expected}]


def test_a_list_reads_each_events_effective_timezone_in_its_own_query(world: SimpleNamespace) -> None:
    """The field annotates the list's query: ten events on two calendars cost what four on one do, and no more."""

    w = world

    def read(fields: str) -> tuple[int, list[dict[str, Any]]]:
        with CaptureQueriesContext(connection) as captured:
            result = execute_schema(_console(), f"query {{ calendar_events {{ {fields} }} }}", {}, user=w.holder)
        return len(captured), result_data(result)["calendar_events"]

    plain, _rows = read("title")
    four, rows = read("title effective_timezone")
    assert {row["effective_timezone"] for row in rows} == {"America/Chicago"}
    with system_context(reason="tests.calendar.access.setup"):
        tokyo = Calendar.objects.create(party=w.calendar.party, owner=w.holder, name="Tokyo", timezone="Asia/Tokyo")
        for index in range(6):
            CalendarEvent.objects.create(
                calendar=tokyo if index % 2 else w.calendar, title=f"Extra {index}",
                timezone="Europe/Berlin" if index == 0 else "", start=_utc(20, 9 + index), end=_utc(20, 10 + index),
            )
    ten, rows = read("title effective_timezone")

    assert len(rows) == 10
    assert four == ten == plain
    assert sorted(row["effective_timezone"] for row in rows) == sorted(
        ["America/Chicago"] * 6 + ["Asia/Tokyo"] * 3 + ["Europe/Berlin"]
    )


_UPDATE_ZONE = """
mutation ($id: String!, $zone: String!) {
  update_calendar_events_by_pk(pk_columns: {id: $id}, _set: {timezone: $zone}) { start end effective_timezone }
}
"""


def test_the_event_form_changes_an_all_day_events_zone_alone_and_its_days_stay(world: SimpleNamespace) -> None:
    """The form sends the zone without the dates: the event keeps its days, re-placed at midnight in the new zone."""

    w = world
    inserted = execute_schema(
        _console(), _INSERT_ALL_DAY, {"calendar": w.calendar.sqid, "start": "2026-11-20", "end": "2026-11-21"},
        user=w.holder,
    )
    event_id = result_data(inserted)["insert_calendar_events_one"]["id"]

    updated = execute_schema(_console(), _UPDATE_ZONE, {"id": event_id, "zone": "Asia/Tokyo"}, user=w.holder)

    tokyo = ZoneInfo("Asia/Tokyo")
    with system_context(reason="tests.calendar.access.read"):
        event = CalendarEvent.objects.get(sqid=event_id)
    assert result_data(updated)["update_calendar_events_by_pk"]["effective_timezone"] == "Asia/Tokyo"
    assert (event.start, event.end) == (datetime(2026, 11, 20, tzinfo=tokyo), datetime(2026, 11, 21, tzinfo=tokyo))


@pytest.mark.parametrize(("zone", "midnight"), [
    ("", datetime(2026, 11, 22, 6, tzinfo=UTC)),
    ("Asia/Tokyo", datetime(2026, 11, 21, 15, tzinfo=UTC)),
])
def test_dragging_an_all_day_event_sends_days_the_event_places_in_its_zone(
    world: SimpleNamespace, zone: str, midnight: datetime
) -> None:
    """The drag sends the days it lands on, whatever the browser's zone; the event places them, guessing none."""

    w = world
    with system_context(reason="tests.calendar.access.setup"):
        w.calendar.timezone = zone
        w.calendar.save(update_fields=["timezone", "updated_at"])
    inserted = execute_schema(
        _console(), _INSERT_ALL_DAY, {"calendar": w.calendar.sqid, "start": "2026-11-20", "end": "2026-11-21"},
        user=w.holder,
    )
    event_id = result_data(inserted)["insert_calendar_events_one"]["id"]
    variables = {"id": event_id, "start": "2026-11-22", "end": "2026-11-23"}

    moved = result_data(execute_schema(_console(), _RESCHEDULE, variables, user=w.holder))["reschedule_event"]

    with system_context(reason="tests.calendar.access.read"):
        event = CalendarEvent.objects.get(sqid=event_id)
    assert moved["ok"] is True
    assert (event.start, event.end) == (midnight, midnight + timedelta(days=1))
