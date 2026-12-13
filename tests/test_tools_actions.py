"""Tools and the confirmation gate, against a respx-mocked cal.com.

The clock is fixed at Mon 2026-12-14 10:02 AM in New York (15:02 UTC).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.actions import dismiss, execute
from app.calcom import CalComClient
from app.sessions import Session
from app.tools import ToolContext, run_tool, status_line, tool_schemas
from tests.conftest import booking_json

NOW = datetime(2026, 12, 14, 15, 2, tzinfo=timezone.utc)
ME = {"id": 9, "username": "gokul", "email": "me@example.com", "name": "Gokul",
      "timeZone": "America/New_York", "timeFormat": 12, "weekStart": "Monday"}
EVENT_TYPES = [
    {"id": 123, "title": "30 min meeting", "slug": "30min", "lengthInMinutes": 30,
     "bookingFields": [{"type": "textarea", "slug": "notes"}]},
    {"id": 456, "title": "Flexible chat", "slug": "flex", "lengthInMinutes": 30, "lengthInMinutesOptions": [15, 30, 60]},
    {"id": 789, "title": "15 min meeting", "slug": "15min", "lengthInMinutes": 15},
]
THU_AFTERNOON = ["12:00", "12:30", "13:00", "14:00", "14:30", "15:00", "16:30"]


def slots_json(day: str, times: list[str], minutes: int = 30) -> dict[str, Any]:
    out = []
    for t in times:
        start = datetime.fromisoformat(f"{day}T{t}:00-05:00")
        end = start + timedelta(minutes=minutes)
        out.append({"start": start.isoformat(timespec="milliseconds"), "end": end.isoformat(timespec="milliseconds")})
    return {"status": "success", "data": {day: out} if out else {}}


MARCO = booking_json("bk1", title="Sync with Marco", start="2026-12-14T20:00:00.000Z", end="2026-12-14T20:30:00.000Z",
                     attendees=[{"name": "Marco Silva", "email": "marco@northwind.io", "timeZone": "America/New_York"}])


@pytest.fixture
def api(mock_api):
    mock_api.get("/me").respond(200, json={"status": "success", "data": ME})
    mock_api.get("/event-types").respond(200, json={"status": "success", "data": EVENT_TYPES})
    mock_api.get("/bookings/bk1").respond(200, json={"status": "success", "data": MARCO})
    mock_api.slots = mock_api.get("/slots").respond(200, json=slots_json("2026-12-17", THU_AFTERNOON))
    mock_api.create = mock_api.post("/bookings").respond(
        201, json={"status": "success", "data": booking_json("new1", title="30 min meeting between Gokul and Priya Raman")})
    mock_api.move = mock_api.post("/bookings/bk1/reschedule").respond(
        201, json={"status": "success", "data": booking_json("bk2", title="Sync with Marco",
                                                             start="2026-12-14T21:30:00.000Z",
                                                             end="2026-12-14T22:00:00.000Z", rescheduledFromUid="bk1")})
    mock_api.cancel = mock_api.post("/bookings/bk1/cancel").respond(
        200, json={"status": "success", "data": {**MARCO, "status": "cancelled"}})
    return mock_api


@pytest.fixture
def session() -> Session:
    s = Session(id="test")
    s.turn = 1
    return s


@pytest.fixture
async def ctx(api, cal: CalComClient, session: Session) -> ToolContext:
    return await ToolContext.load(cal, session, now_fn=lambda: NOW)


def priya(**over: Any) -> dict[str, Any]:
    args = {"event_type_id": 123, "date": "2026-12-17", "time": "14:30", "attendee_name": "Priya Raman",
            "attendee_email": "priya@raman.dev", "notes": "Intro call with a candidate"}
    args.update(over)
    return args


def events(out, kind: str) -> list[dict[str, Any]]:
    return [e.data for e in out.events if e.type == kind]


# ---------------------------------------------------------------- schemas and plumbing


def test_schemas_are_provider_neutral() -> None:
    schemas = {s["name"]: s for s in tool_schemas()}
    assert set(schemas) == {"get_event_types", "find_available_slots", "list_bookings", "propose_booking",
                            "propose_reschedule", "propose_cancel", "confirm_action", "draft_times_email",
                            "propose_cancel_many", "propose_out_of_office"}
    for schema in schemas.values():
        assert "anyOf" not in json.dumps(schema["parameters"]), schema["name"]
    assert schemas["propose_out_of_office"]["parameters"]["properties"]["reason"]["enum"][0] == "unspecified"
    params = schemas["propose_booking"]["parameters"]
    assert params["type"] == "object" and "anyOf" not in json.dumps(params) and "title" not in params
    assert set(params["required"]) == {"event_type_id", "date", "time", "attendee_name", "attendee_email"}


async def test_unknown_tool_and_bad_args(ctx: ToolContext) -> None:
    assert "Unknown tool" in (await run_tool("hack", {}, ctx)).content["error"]
    out = await run_tool("propose_booking", {"date": "2026-12-17"}, ctx)
    assert not out.ok and "Invalid arguments" in out.content["error"]
    out = await run_tool("find_available_slots", {"event_type_id": 123, "date": "Thursday"}, ctx)
    assert "YYYY-MM-DD" in out.content["error"]


async def test_status_lines(ctx: ToolContext) -> None:
    args = {"event_type_id": 123, "date": "2026-12-17", "from_time": "12:00", "to_time": "17:00"}
    assert status_line("find_available_slots", args, ctx) == "Checking Thu, Dec 17, 12–5 PM"
    assert status_line("list_bookings", {"start_date": "2026-12-15"}, ctx) == "Checking Tue, Dec 15"
    assert status_line("propose_booking", priya(), ctx) == "Checking 2:30 PM Thu, Dec 17"


# ---------------------------------------------------------------- read tools


async def test_event_types_are_cached(ctx: ToolContext, api) -> None:
    await run_tool("get_event_types", {}, ctx)
    out = await run_tool("get_event_types", {}, ctx)
    assert api.routes[1].call_count == 1  # /event-types fetched once
    assert out.content["event_types"][1]["length_options"] == [15, 30, 60]


async def test_find_slots_shows_chips(ctx: ToolContext, api) -> None:
    out = await run_tool("find_available_slots", {"event_type_id": 123, "date": "2026-12-17",
                                                  "from_time": "12:00", "to_time": "17:00"}, ctx)
    assert out.content["count"] == 7
    chips = events(out, "slots")[0]
    assert chips["title"] == "Thu, Dec 17, 12–5 PM · 30 min"
    assert chips["slots"][3] == {"date": "2026-12-17", "time": "14:00", "label": "2:00 PM",
                                 "message": "Thu, Dec 17 at 2:00 PM"}
    params = api.slots.calls.last.request.url.params
    assert params["start"] == "2026-12-17T17:00:00Z" and params["end"] == "2026-12-17T22:00:00Z"
    assert "duration" not in params


async def test_find_slots_silent_lookup_has_no_card(ctx: ToolContext) -> None:
    out = await run_tool("find_available_slots", {"event_type_id": 123, "date": "2026-12-17", "show_to_user": False}, ctx)
    assert out.events == [] and out.content["count"] == 7


async def test_find_slots_today_skips_the_past(ctx: ToolContext, api) -> None:
    api.slots.return_value = httpx.Response(200, json=slots_json("2026-12-14", ["09:00", "09:30", "10:00", "10:30", "11:00"]))
    out = await run_tool("find_available_slots", {"event_type_id": 123, "date": "2026-12-14"}, ctx)
    assert [s["time"] for s in out.content["slots"]] == ["10:30", "11:00"]
    assert api.slots.calls.last.request.url.params["start"] == "2026-12-14T15:02:00Z"  # from now, not midnight


async def test_find_slots_window_in_the_past(ctx: ToolContext) -> None:
    out = await run_tool("find_available_slots", {"event_type_id": 123, "date": "2026-12-14", "to_time": "09:00"}, ctx)
    assert "past" in out.content["error"]


async def test_find_slots_for_reschedule(ctx: ToolContext, api) -> None:
    api.slots.return_value = httpx.Response(200, json=slots_json("2026-12-14", ["15:00", "15:30", "16:30"]))
    out = await run_tool("find_available_slots", {"event_type_id": 123, "date": "2026-12-14", "from_time": "15:30",
                                                  "reschedule_booking_uid": "bk1"}, ctx)
    assert api.slots.calls.last.request.url.params["bookingUidToReschedule"] == "bk1"
    assert [s["time"] for s in out.content["slots"]] == ["15:30", "16:30"]


async def test_disallowed_length(ctx: ToolContext) -> None:
    out = await run_tool("find_available_slots", {"event_type_id": 123, "date": "2026-12-17", "duration_minutes": 60}, ctx)
    assert "can't be 60 min" in out.content["error"]


async def test_list_bookings_drops_cancelled_and_groups(ctx: ToolContext, api) -> None:
    route = api.get("/bookings").respond(200, json={"status": "success", "data": [
        MARCO,
        booking_json("c1", title="Old call", status="cancelled", start="2026-12-14T21:00:00Z", end="2026-12-14T21:30:00Z"),
        booking_json("d1", title="Product demo", start="2026-12-15T21:00:00Z", end="2026-12-15T21:30:00Z"),
    ], "pagination": {"hasNextPage": False}})
    out = await run_tool("list_bookings", {"start_date": "2026-12-14", "end_date": "2026-12-15"}, ctx)
    assert [b["uid"] for b in out.content["bookings"]] == ["bk1", "d1"]
    params = route.calls.last.request.url.params
    assert "status" not in params  # cancelled ones are dropped locally
    assert params["afterStart"] == "2026-12-14T05:00:00Z" and params["beforeEnd"] == "2026-12-16T05:00:00Z"
    card = events(out, "bookings")[0]
    assert [g["label"] for g in card["groups"]] == ["Today · Mon, Dec 14", "Tomorrow · Tue, Dec 15"]
    item = card["groups"][0]["items"][0]
    assert item["time_label"] == "3:00 PM" and item["who"] == "Marco Silva"
    assert item["ref"] == "Sync with Marco on Dec 14 at 3:00 PM"


async def test_list_bookings_lookup_only(ctx: ToolContext, api) -> None:
    api.get("/bookings").respond(200, json={"status": "success", "data": [MARCO]})
    out = await run_tool("list_bookings", {"start_date": "2026-12-14", "attendee": "marco@northwind.io",
                                           "show_to_user": False}, ctx)
    assert out.events == [] and out.content["bookings"][0]["start"] == "15:00"


# ---------------------------------------------------------------- propose_booking


async def test_propose_booking_awaits_confirmation_and_posts_nothing(ctx: ToolContext, api) -> None:
    out = await run_tool("propose_booking", priya(), ctx)
    assert out.content["status"] == "awaiting_confirmation" and out.content["action_id"] == "a1"
    assert api.create.call_count == 0
    card = events(out, "confirm")[0]
    assert card["title"] == "Book this meeting?" and card["danger"] is False
    assert card["rows"][0] == ["When", "Thu, Dec 17 · 2:30–3:00 PM EST"]
    assert card["rows"][1] == ["With", "Priya Raman · priya@raman.dev"]
    action = ctx.session.actions.get("a1")
    assert action.payload == {
        "start": "2026-12-17T19:30:00Z", "eventTypeId": 123,
        "attendee": {"name": "Priya Raman", "email": "priya@raman.dev", "timeZone": "America/New_York"},
        "metadata": {"source": "cal-assistant"},
        "bookingFieldsResponses": {"notes": "Intro call with a candidate"},
    }


async def test_notes_go_to_metadata_without_a_notes_field(ctx: ToolContext, api) -> None:
    api.slots.return_value = httpx.Response(200, json=slots_json("2026-12-17", ["14:30"], minutes=15))
    await run_tool("propose_booking", priya(event_type_id=789), ctx)
    payload = ctx.session.actions.get("a1").payload
    assert "bookingFieldsResponses" not in payload
    assert payload["metadata"] == {"source": "cal-assistant", "notes": "Intro call with a candidate"}


async def test_length_options_send_length(ctx: ToolContext, api) -> None:
    await run_tool("propose_booking", priya(event_type_id=456, duration_minutes=60), ctx)
    assert api.slots.calls.last.request.url.params["duration"] == "60"
    assert ctx.session.actions.get("a1").payload["lengthInMinutes"] == 60


async def test_attendee_timezone_and_guests(ctx: ToolContext) -> None:
    out = await run_tool("propose_booking", priya(attendee_time_zone="Europe/London", guests=["cofounder@yourco.com"]), ctx)
    payload = ctx.session.actions.get("a1").payload
    assert payload["attendee"]["timeZone"] == "Europe/London" and payload["guests"] == ["cofounder@yourco.com"]
    rows = dict(r[:2] for r in events(out, "confirm")[0]["rows"])
    assert rows["Their time"] == "Thu, Dec 17 · 7:30 PM GMT"


async def test_taken_slot_offers_nearest(ctx: ToolContext, api) -> None:
    out = await run_tool("propose_booking", priya(time="13:30"), ctx)
    assert not out.ok and "isn't free" in out.content["error"]
    assert [a["time"] for a in out.content["alternatives"]] == ["12:30", "13:00", "14:00", "14:30"]
    assert events(out, "slots")[0]["title"] == "Closest openings"
    assert ctx.session.actions.pending() == [] and api.create.call_count == 0


@pytest.mark.parametrize("over, needle", [
    ({"date": "2026-12-14", "time": "09:00"}, "in the past"),
    ({"attendee_email": "priya at raman"}, "valid email"),
    ({"guests": ["nope"]}, "valid email"),
    ({"attendee_name": "  "}, "name"),
    ({"event_type_id": 999}, "no event type"),
    ({"attendee_time_zone": "Mars/Base"}, "timezone"),
    ({"date": "2026-03-08", "time": "02:30"}, "doesn't exist"),
])
async def test_propose_booking_validation(ctx: ToolContext, over: dict[str, Any], needle: str) -> None:
    out = await run_tool("propose_booking", priya(**over), ctx)
    assert not out.ok and needle in out.content["error"]


# ---------------------------------------------------------------- the gate


async def test_confirm_runs_exactly_once(ctx: ToolContext, api) -> None:
    await run_tool("propose_booking", priya(), ctx)
    action = ctx.session.actions.get("a1")
    results = await asyncio.gather(*[
        execute(action, cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=1) for _ in range(3)])
    assert api.create.call_count == 1
    assert sorted(r.ok for r in results) == [False, False, True]
    assert action.state == "done"
    update = action.update_event()
    assert update["badge"] == ["ok", "Booked"] and update["rows"][-1] == ["Invite", "Sent to priya@raman.dev"]
    sent = json.loads(api.create.calls.last.request.content)
    assert sent == action.payload  # exactly what the card showed


async def test_same_turn_model_confirm_is_refused(ctx: ToolContext, api) -> None:
    await run_tool("propose_booking", priya(), ctx)
    out = await run_tool("confirm_action", {"action_id": "a1"}, ctx)
    assert not out.ok and "hasn't confirmed" in out.content["message"]
    assert api.create.call_count == 0 and ctx.session.actions.get("a1").state == "pending"
    ctx.session.turn += 1  # the user says "yes" in their next message
    out = await run_tool("confirm_action", {"action_id": "a1"}, ctx)
    assert out.ok and api.create.call_count == 1
    assert [e.type for e in out.events] == ["action_update", "refresh_upcoming"]


async def test_expired_action_is_refused(ctx: ToolContext, api) -> None:
    await run_tool("propose_booking", priya(), ctx)
    action = ctx.session.actions.get("a1")
    later = NOW + timedelta(minutes=11)
    result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=later, via="button", current_turn=2)
    assert not result.ok and action.state == "expired" and api.create.call_count == 0
    assert action.update_event()["badge"] == ["mute", "Expired"]


async def test_new_proposal_replaces_old(ctx: ToolContext, api) -> None:
    await run_tool("propose_booking", priya(), ctx)
    out = await run_tool("propose_booking", priya(time="15:00"), ctx)
    replaced = events(out, "action_update")[0]
    assert replaced["action_id"] == "a1" and replaced["badge"] == ["mute", "Replaced by a newer request"]
    old = ctx.session.actions.get("a1")
    result = await execute(old, cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=2)
    assert not result.ok and api.create.call_count == 0
    assert [a.id for a in ctx.session.actions.pending()] == ["a2"]


async def test_dismissed_action_cannot_run(ctx: ToolContext, api) -> None:
    await run_tool("propose_booking", priya(), ctx)
    action = ctx.session.actions.get("a1")
    assert await dismiss(action) and not await dismiss(action)
    result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=2)
    assert not result.ok and api.create.call_count == 0
    assert action.update_event()["badge"] == ["mute", "Not booked"]


async def test_slot_gone_at_execution(ctx: ToolContext, api) -> None:
    await run_tool("propose_booking", priya(), ctx)
    api.slots.return_value = httpx.Response(200, json=slots_json("2026-12-17", ["12:00", "15:00", "16:30"]))
    action = ctx.session.actions.get("a1")
    result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=2)
    assert not result.ok and action.state == "failed" and api.create.call_count == 0
    assert "just taken" in result.message
    assert [a["time"] for a in result.alternatives] == ["12:00", "15:00", "16:30"]
    assert action.update_event()["badge"] == ["bad", "Not done"]


async def test_post_error_fails_cleanly(ctx: ToolContext, api) -> None:
    await run_tool("propose_booking", priya(), ctx)
    api.create.return_value = httpx.Response(400, json={"status": "error", "error": {
        "code": "BadRequestException", "message": "User either already has booking at this time or is not available"}})
    action = ctx.session.actions.get("a1")
    result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=2)
    assert not result.ok and action.state == "failed" and "just taken" in result.message
    assert api.create.call_count == 1  # never retried
    assert result.alternatives  # the time was the problem, so offer others


async def test_email_rejected_at_execution_offers_no_times(ctx: ToolContext, api) -> None:
    """Live cal.com refuses attendee emails that can't receive mail (example.com, for one)."""
    await run_tool("propose_booking", priya(attendee_email="priya@example.com"), ctx)
    api.create.return_value = httpx.Response(400, json={"status": "error", "error": {
        "code": "BadRequestException", "message": "Attendee email priya@example.com cannot receive mail"}})
    action = ctx.session.actions.get("a1")
    result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=2)
    assert not result.ok and action.state == "failed"
    assert "cannot receive mail" in result.message and result.alternatives == []


async def test_pending_booking_badge(ctx: ToolContext, api) -> None:
    api.create.return_value = httpx.Response(201, json={"status": "success", "data": booking_json("p1", status="pending")})
    await run_tool("propose_booking", priya(), ctx)
    result = await execute(ctx.session.actions.get("a1"), cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=2)
    assert result.ok and "waiting for approval" in result.message
    assert result.action.update_event()["badge"] == ["mute", "Waiting for approval"]


# ---------------------------------------------------------------- reschedule and cancel


async def test_reschedule_flow(ctx: ToolContext, api) -> None:
    api.slots.return_value = httpx.Response(200, json=slots_json("2026-12-14", ["15:00", "16:30"]))
    out = await run_tool("propose_reschedule", {"booking_uid": "bk1", "date": "2026-12-14", "time": "16:30"}, ctx)
    assert out.content["status"] == "awaiting_confirmation"
    assert api.slots.calls.last.request.url.params["bookingUidToReschedule"] == "bk1"
    rows = events(out, "confirm")[0]["rows"]
    assert rows[1] == ["From", "Mon, Dec 14 · 3:00–3:30 PM EST"] and rows[2] == ["To", "Mon, Dec 14 · 4:30–5:00 PM EST"]
    assert api.move.call_count == 0

    action = ctx.session.actions.get("a1")
    result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=2)
    assert result.ok and "uid bk2" in result.message
    assert api.slots.calls.last.request.url.params["bookingUidToReschedule"] == "bk1"
    assert json.loads(api.move.calls.last.request.content) == {"start": "2026-12-14T21:30:00Z",
                                                               "rescheduledBy": "me@example.com"}
    update = action.update_event()
    assert update["badge"] == ["ok", "Rescheduled"] and update["rows"][1][2] is True  # "From" struck through


async def test_reschedule_to_same_time_is_refused(ctx: ToolContext, api) -> None:
    out = await run_tool("propose_reschedule", {"booking_uid": "bk1", "date": "2026-12-14", "time": "15:00"}, ctx)
    assert "already at" in out.content["error"]


async def test_cancel_flow_sends_reason(ctx: ToolContext, api) -> None:
    out = await run_tool("propose_cancel", {"booking_uid": "bk1", "reason": "They asked to push to January"}, ctx)
    card = events(out, "confirm")[0]
    assert card["danger"] is True and card["rows"][-1] == ["Reason", "They asked to push to January"]
    assert api.cancel.call_count == 0
    action = ctx.session.actions.get("a1")
    result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=NOW, via="button", current_turn=2)
    assert result.ok
    assert json.loads(api.cancel.calls.last.request.content) == {"cancellationReason": "They asked to push to January"}
    assert action.update_event()["badge"] == ["bad", "Cancelled"]


async def test_cannot_cancel_a_cancelled_or_missing_booking(ctx: ToolContext, api) -> None:
    api.get("/bookings/gone").respond(200, json={"status": "success", "data": booking_json("gone", status="cancelled")})
    api.get("/bookings/nope").respond(404, json={"status": "error", "error": {"code": "NotFoundException", "message": "nope"}})
    assert "already cancelled" in (await run_tool("propose_cancel", {"booking_uid": "gone"}, ctx)).content["error"]
    assert "No booking with uid" in (await run_tool("propose_cancel", {"booking_uid": "nope"}, ctx)).content["error"]


# ---------------------------------------------------------------- card titles


def test_short_title_trims_cal_default_titles() -> None:
    from app.calcom import parse_booking
    from app.tools import short_title

    default = "30 min meeting between gokul Sathish and Marco Silva"
    with_note = parse_booking(booking_json("x", title=default, bookingFieldsResponses={"notes": "Weekly sync with Marco"}))
    no_note = parse_booking(booking_json("y", title=default, bookingFieldsResponses={}))
    long_note = parse_booking(booking_json("z", title=default, bookingFieldsResponses={"notes": "a" * 60}))
    custom = parse_booking(booking_json("w", title="Board meeting"))
    assert short_title(with_note) == "Weekly sync with Marco"
    assert short_title(no_note) == "30 min meeting"
    assert short_title(long_note) == "30 min meeting"
    assert short_title(custom) == "Board meeting"
