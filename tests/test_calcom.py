"""cal.com client: URLs, headers, bodies, parsing, errors and retries."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.calcom import (
    V_BOOKINGS,
    V_EVENT_TYPES,
    V_SLOTS,
    CalComClient,
    CalComError,
    parse_booking,
    parse_slots,
    to_utc_iso,
)
from tests.conftest import API_KEY, booking_json

NY = ZoneInfo("America/New_York")


def _auth_ok(request: httpx.Request, version: str | None) -> None:
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert request.headers.get("cal-api-version") == version


# ---------------------------------------------------------------- reads


async def test_me_has_no_version_header(cal: CalComClient, mock_api) -> None:
    route = mock_api.get("/me").respond(
        200,
        json={"status": "success", "data": {"id": 9, "username": "gokul", "email": "me@example.com",
                                           "name": "Gokul", "timeZone": "America/New_York",
                                           "timeFormat": 24, "weekStart": "Monday"}},
    )
    me = await cal.me()
    _auth_ok(route.calls.last.request, None)
    assert (me.username, me.time_zone, me.time_format) == ("gokul", "America/New_York", 24)


async def test_event_types_query_version_and_parsing(cal: CalComClient, mock_api) -> None:
    route = mock_api.get("/event-types").respond(
        200,
        json={"status": "success", "data": [
            {"id": 1, "title": "30 min meeting", "slug": "30min", "lengthInMinutes": 30,
             "bookingFields": [{"type": "textarea", "slug": "notes"}], "hidden": False},
            {"id": 2, "title": "Flexible", "slug": "flex", "lengthInMinutes": 30,
             "lengthInMinutesOptions": [15, 30, 60], "hidden": True},
        ]},
    )
    types = await cal.event_types("gokul")
    req = route.calls.last.request
    _auth_ok(req, V_EVENT_TYPES)
    assert req.url.params["username"] == "gokul"
    assert types[0].booking_field_slugs == frozenset({"notes"})
    assert types[1].hidden and types[1].length_options == (15, 30, 60)
    assert types[1].allows_length(60) and not types[0].allows_length(60)


async def test_slots_query_and_range_shape(cal: CalComClient, mock_api) -> None:
    route = mock_api.get("/slots").respond(
        200,
        json={"status": "success", "data": {
            "2026-12-17": [
                {"start": "2026-12-17T14:30:00.000-05:00", "end": "2026-12-17T15:00:00.000-05:00"},
                {"start": "2026-12-17T14:00:00.000-05:00", "end": "2026-12-17T14:30:00.000-05:00"},
            ]
        }},
    )
    start = datetime(2026, 12, 17, 12, 0, tzinfo=NY)
    slots = await cal.slots(123, start, date(2026, 12, 17), "America/New_York",
                            duration=30, reschedule_uid="bk1")
    req = route.calls.last.request
    _auth_ok(req, V_SLOTS)
    p = req.url.params
    assert p["eventTypeId"] == "123"
    assert p["start"] == "2026-12-17T17:00:00Z"  # noon in New York, winter
    assert p["end"] == "2026-12-17"
    assert p["timeZone"] == "America/New_York"
    assert p["format"] == "range"
    assert p["duration"] == "30"
    assert p["bookingUidToReschedule"] == "bk1"
    assert [s.start.hour for s in slots] == [14, 14] and slots[0].start.minute == 0  # sorted
    assert slots[0].end == datetime(2026, 12, 17, 14, 30, tzinfo=NY)


async def test_slots_omits_unset_optional_params(cal: CalComClient, mock_api) -> None:
    route = mock_api.get("/slots").respond(200, json={"status": "success", "data": {}})
    assert await cal.slots(1, date(2026, 12, 17), date(2026, 12, 17), "UTC") == []
    params = route.calls.last.request.url.params
    assert "duration" not in params and "bookingUidToReschedule" not in params


def test_parse_slots_accepts_plain_strings() -> None:
    slots = parse_slots({"2026-12-17": ["2026-12-17T14:30:00.000-05:00"]}, default_minutes=30)
    assert slots[0].start.hour == 14 and slots[0].end.minute == 0
    assert parse_slots({}) == [] and parse_slots(None) == []


def test_parse_slots_accepts_start_only_objects() -> None:
    # Live API without format=range returns {start} objects with no end.
    slots = parse_slots({"2026-12-14": [{"start": "2026-12-14T09:00:00.000-05:00"}]}, default_minutes=30)
    assert slots[0].start.hour == 9 and slots[0].end.minute == 30
    assert parse_slots({"2026-12-14": [{"start": "2026-12-14T09:00:00.000-05:00"}]})[0].end is None


def test_confirmation_policy_disabled_means_no_confirmation() -> None:
    # Live shape: "confirmationPolicy": {"disabled": true}
    from app.calcom import parse_event_type
    base = {"id": 1, "title": "30 min", "slug": "30min", "lengthInMinutes": 30}
    assert not parse_event_type({**base, "confirmationPolicy": {"disabled": True}}).requires_confirmation
    assert parse_event_type({**base, "confirmationPolicy": {"type": "always"}}).requires_confirmation
    assert not parse_event_type(base).requires_confirmation


async def test_bookings_follows_pagination(cal: CalComClient, mock_api) -> None:
    pages = [
        httpx.Response(200, json={"status": "success", "data": [booking_json("a")],
                                  "pagination": {"totalItems": 2, "hasNextPage": True}}),
        httpx.Response(200, json={"status": "success", "data": [booking_json("b")],
                                  "pagination": {"totalItems": 2, "hasNextPage": False}}),
    ]
    route = mock_api.get("/bookings").mock(side_effect=pages)
    after = datetime(2026, 12, 15, 0, 0, tzinfo=NY)
    result = await cal.bookings(after_start=after, before_end=after.replace(day=16), page_size=1)
    assert [b.uid for b in result] == ["a", "b"]
    first, second = (c.request for c in route.calls)
    _auth_ok(first, V_BOOKINGS)
    assert first.url.params["afterStart"] == "2026-12-15T05:00:00Z"
    assert first.url.params["beforeEnd"] == "2026-12-16T05:00:00Z"
    assert first.url.params["sortStart"] == "asc"
    assert "status" not in first.url.params
    assert (first.url.params["skip"], second.url.params["skip"]) == ("0", "1")


async def test_bookings_passes_filters(cal: CalComClient, mock_api) -> None:
    route = mock_api.get("/bookings").respond(200, json={"status": "success", "data": []})
    await cal.bookings(status="upcoming,unconfirmed", attendee_name="Priya")
    p = route.calls.last.request.url.params
    assert p["status"] == "upcoming,unconfirmed" and p["attendeeName"] == "Priya"


async def test_booking_by_uid(cal: CalComClient, mock_api) -> None:
    route = mock_api.get("/bookings/bk1").respond(200, json={"status": "success", "data": booking_json()})
    b = await cal.booking("bk1")
    _auth_ok(route.calls.last.request, V_BOOKINGS)
    assert b.uid == "bk1" and b.start == datetime(2026, 12, 17, 19, 30, tzinfo=timezone.utc)
    assert b.attendees[0].email == "priya@raman.dev" and b.event_type_id == 123


def test_parse_booking_tolerates_missing_fields() -> None:
    b = parse_booking({"uid": "x", "start": "2026-12-17T19:30:00Z", "duration": 15})
    assert b.end.minute == 45 and b.attendees == () and b.title == "" and b.location is None


# ---------------------------------------------------------------- writes


async def test_create_booking_sends_exact_body(cal: CalComClient, mock_api) -> None:
    route = mock_api.post("/bookings").respond(201, json={"status": "success", "data": booking_json()})
    payload = {"start": "2026-12-17T19:30:00Z", "eventTypeId": 123,
               "attendee": {"name": "Priya Raman", "email": "priya@raman.dev", "timeZone": "America/New_York"}}
    b = await cal.create_booking(payload)
    req = route.calls.last.request
    _auth_ok(req, V_BOOKINGS)
    assert json.loads(req.content) == payload
    assert b.uid == "bk1"


async def test_create_booking_recurring_list_uses_first(cal: CalComClient, mock_api) -> None:
    mock_api.post("/bookings").respond(201, json={"status": "success",
                                                  "data": [booking_json("r1"), booking_json("r2")]})
    assert (await cal.create_booking({})).uid == "r1"


async def test_reschedule_body(cal: CalComClient, mock_api) -> None:
    route = mock_api.post("/bookings/bk1/reschedule").respond(
        201, json={"status": "success", "data": booking_json("bk2", rescheduledFromUid="bk1")})
    new = await cal.reschedule("bk1", datetime(2026, 12, 17, 16, 30, tzinfo=NY), "Conflict", "me@example.com")
    req = route.calls.last.request
    _auth_ok(req, V_BOOKINGS)
    assert json.loads(req.content) == {"start": "2026-12-17T21:30:00Z", "reschedulingReason": "Conflict",
                                       "rescheduledBy": "me@example.com"}
    assert new.uid == "bk2" and new.rescheduled_from_uid == "bk1"


async def test_cancel_body(cal: CalComClient, mock_api) -> None:
    route = mock_api.post("/bookings/bk1/cancel").respond(
        200, json={"status": "success", "data": booking_json(status="cancelled",
                                                             cancellationReason="Pushed to January")})
    b = await cal.cancel("bk1", "Pushed to January")
    req = route.calls.last.request
    _auth_ok(req, V_BOOKINGS)
    assert json.loads(req.content) == {"cancellationReason": "Pushed to January"}
    assert b.status == "cancelled" and b.cancellation_reason == "Pushed to January"


# ---------------------------------------------------------------- errors and retries


async def test_400_becomes_calcom_error(cal: CalComClient, mock_api) -> None:
    mock_api.post("/bookings").respond(400, json={
        "status": "error",
        "error": {"code": "BadRequestException", "message": "User either already has booking at this time or is not available", "details": {}},
    })
    with pytest.raises(CalComError) as err:
        await cal.create_booking({})
    assert err.value.status == 400 and err.value.code == "BadRequestException"
    assert "already has booking" in err.value.message


async def test_non_json_error(cal: CalComClient, mock_api) -> None:
    mock_api.get("/me").respond(502, text="Bad gateway")
    with pytest.raises(CalComError) as err:
        await cal.me()
    assert err.value.status == 502


async def test_get_retries_once_on_429(cal: CalComClient, mock_api, sleeper) -> None:
    route = mock_api.get("/bookings/bk1").mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "3"}, json={"status": "error"}),
        httpx.Response(200, json={"status": "success", "data": booking_json()}),
    ])
    assert (await cal.booking("bk1")).uid == "bk1"
    assert route.call_count == 2 and sleeper.calls == [3.0]


async def test_get_gives_up_after_second_429(cal: CalComClient, mock_api, sleeper) -> None:
    route = mock_api.get("/bookings/bk1").respond(429, json={"status": "error"})
    with pytest.raises(CalComError) as err:
        await cal.booking("bk1")
    assert err.value.status == 429 and route.call_count == 2


async def test_post_never_retries(cal: CalComClient, mock_api, sleeper) -> None:
    route = mock_api.post("/bookings").respond(429, json={"status": "error"})
    with pytest.raises(CalComError):
        await cal.create_booking({})
    assert route.call_count == 1 and sleeper.calls == []


async def test_timeout_becomes_calcom_error(cal: CalComClient, mock_api) -> None:
    mock_api.get("/me").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(CalComError) as err:
        await cal.me()
    assert err.value.code == "Timeout"


def test_to_utc_iso() -> None:
    assert to_utc_iso(datetime(2026, 7, 1, 9, 0, tzinfo=NY)) == "2026-07-01T13:00:00Z"  # summer, EDT
    assert to_utc_iso(date(2026, 7, 1)) == "2026-07-01"
    with pytest.raises(ValueError):
        to_utc_iso(datetime(2026, 7, 1, 9, 0))
